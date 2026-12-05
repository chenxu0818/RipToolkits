"""Sequential stream-copy job runner for the demux page.

Each selected track is copied by one FFmpeg process. Progress is read from
the ``-progress pipe:1`` report, and one UTF-8 log file per job is written
below ``log/demux``.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QTimer, Signal

from .demux import (
    Chapter,
    DemuxJob,
    Track,
    build_step_args,
    format_command,
    output_path_for,
    write_chapters,
)
from ..runtime_log import log_runtime
from ..settings import log_dir

_TIME_RE = re.compile(r"^out_time=(?:(\d+):)?(\d+):(\d+)\.(\d+)")


def _format_seconds(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    parts = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


def _parse_out_time(line: str) -> float:
    match = _TIME_RE.match(line.strip())
    if not match:
        return 0.0
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    micros = int((match.group(4) or "0").ljust(6, "0")[:6])
    return hours * 3600 + minutes * 60 + seconds + micros / 1_000_000


class DemuxRunner(QObject):
    jobChanged = Signal(object)
    queueChanged = Signal()
    allFinished = Signal()
    messageChanged = Signal(str, str)

    def __init__(self, ffmpeg: str, parent=None):
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self.jobs: list[DemuxJob] = []
        self.current: DemuxJob | None = None
        self._process: QProcess | None = None
        self._chapters: list[Chapter] = []
        self._duration = 0.0
        self._steps: list[tuple[Track, str, str]] = []  # (track, output, kind)
        self._step_index = 0
        self._step_start = 0.0
        self._step_time = 0.0
        self._buffer = ""
        self._failure = ""
        self._finalized = True
        self._paused_at = 0.0
        self._log_has_content = False
        self._watchdog = QTimer(self)
        self._watchdog.setInterval(2000)
        self._watchdog.timeout.connect(self._check_stalled)

    # ---- tool / log helpers ----------------------------------------------
    def tool_ready(self) -> str:
        if not self.ffmpeg:
            return "FFmpeg executable not found"
        if not os.path.isfile(self.ffmpeg) and not shutil.which(self.ffmpeg):
            return "FFmpeg executable not found"
        return ""

    def _prepare_log(self, job: DemuxJob) -> None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(job.input).stem)[:48] or "demux"
        path = log_dir("demux") / f"{stamp}-{job.id:03d}-{stem}.log"
        job.log_file = str(path)
        self._log_has_content = False
        started = datetime.fromtimestamp(job.started_at).isoformat(timespec="seconds")
        self._write_log(job, [
            "RipToolkits demux job",
            f"Job: #{job.id}",
            f"Started: {started}",
            f"Source: {job.input}",
            f"Output directory: {job.output_dir}",
            f"Tracks: {len(job.tracks)}",
            f"Chapters: {'yes' if job.export_chapters else 'no'}",
            f"Forced subtitles only: {'yes' if job.forced_only else 'no'}",
            f"Split TrueHD core: {'yes' if job.split_truehd else 'no'}",
        ])

    def _write_log(self, job: DemuxJob, lines, *, new_section: bool = False) -> None:
        if not job.log_file:
            return
        cleaned = [str(line).rstrip() for line in lines]
        cleaned = [line for line in cleaned if line.strip()]
        if not cleaned:
            return
        prefix = "\n" if new_section and self._log_has_content else ""
        try:
            with open(job.log_file, "a", encoding="utf-8") as handle:
                handle.write(prefix + "\n".join(cleaned) + "\n")
        except OSError:
            return
        self._log_has_content = True

    def _append_log(self, job: DemuxJob, lines: list[str]) -> None:
        if not lines:
            return
        self._write_log(job, lines)
        for text in lines:
            if not job.log or job.log[-1] != text:
                job.log.append(text)

    # ---- queue management -------------------------------------------------
    def enqueue(self, job: DemuxJob, start: bool = False) -> None:
        self.jobs.append(job)
        self.queueChanged.emit()
        if start:
            self.start(job)

    def start(self, job: DemuxJob) -> bool:
        if job.status in ("running", "paused"):
            return False
        if self.current is not None and self.current.status == "running":
            return False
        error = self.tool_ready()
        if error:
            job.status = "failed"
            job.error = error
            job.log.append(error)
            self.jobChanged.emit(job)
            self.messageChanged.emit(error, "error")
            return False
        from .demux import selected_tracks
        tracks = selected_tracks(job.tracks, job.forced_only)
        if not tracks:
            job.status = "failed"
            job.error = "No tracks selected"
            self.jobChanged.emit(job)
            return False

        self.current = job
        job.status = "running"
        job.error = ""
        job.progress = 0.0
        job.elapsed = 0.0
        job.paused_seconds = 0.0
        job.paused_at = 0.0
        job.started_at = time.time()
        job.finished_at = 0.0
        job.log = []
        self._failure = ""
        self._finalized = False
        self._step_index = 0
        self._steps = []
        try:
            Path(job.output_dir).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            job.status = "failed"
            job.error = str(exc)
            self.jobChanged.emit(job)
            self.current = None
            return False

        self._prepare_log(job)
        for track in tracks:
            output = output_path_for(job, track)
            self._steps.append((track, output, "stream"))
            if job.split_truehd and track.codec == "truehd":
                core_output = output_path_for(job, track, "_ac3core")
                self._steps.append((track, core_output, "core"))
        job.command = "\n".join(
            format_command(build_step_args(job, track, self.ffmpeg, output, core == "core"))
            for track, output, core in self._steps
        )
        self._write_log(job, ["Commands:", job.command], new_section=True)
        self._start_step()
        self._watchdog.start()
        self.jobChanged.emit(job)
        return True

    def _start_step(self) -> None:
        job = self.current
        if job is None or self._step_index >= len(self._steps):
            self._finalize()
            return
        track, output, kind = self._steps[self._step_index]
        args = build_step_args(job, track, self.ffmpeg, output, core=(kind == "core"))
        label = "AC-3 core" if kind == "core" else f"{track.kind} #{track.index}"
        self._append_log(job, [f"Step {self._step_index + 1}/{len(self._steps)}: {label}", f"Output: {output}"])
        self._step_start = time.monotonic()
        self._step_time = 0.0
        self._buffer = ""
        self._finalized = False

        process = QProcess(self)
        process.setProcessChannelMode(QProcess.SeparateChannels)
        process.readyReadStandardOutput.connect(self._on_stdout)
        process.readyReadStandardError.connect(self._on_stderr)
        process.errorOccurred.connect(self._on_process_error)
        process.finished.connect(self._on_process_finished)
        # Same process conventions as the re-encode runner: run inside the
        # destination directory and fail fast if FFmpeg cannot start.
        output_dir = Path(output).parent
        if output_dir.is_dir():
            process.setWorkingDirectory(str(output_dir))
        process.start(args[0], args[1:])
        self._process = process
        if not process.waitForStarted(10000):
            self._failure = process.errorString() or f"Failed to start {args[0]}"
            self._finish_step(-1)

    def _on_stdout(self) -> None:
        process = self._process
        job = self.current
        if process is None or job is None:
            return
        text = bytes(process.readAllStandardOutput()).decode("utf-8", "replace")
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            line = line.strip()
            if not line:
                continue
            if line.startswith("out_time="):
                self._step_time = _parse_out_time(line)
                self._update_progress()
            elif line in ("progress=end",):
                self._step_time = max(self._step_time, self._duration)
            elif line.startswith(("speed=", "total_size=")):
                if line.startswith("speed="):
                    job.speed = line.split("=", 1)[1]

    def _on_stderr(self) -> None:
        process = self._process
        job = self.current
        if process is None or job is None:
            return
        text = bytes(process.readAllStandardError()).decode("utf-8", "replace")
        lines = [line for line in text.splitlines() if line.strip()]
        if lines:
            self._append_log(job, lines[-20:])

    def _on_process_error(self, error) -> None:
        if error in (QProcess.FailedToStart, QProcess.Crashed):
            self._failure = str(error)
            self._finish_step(-1)

    def _on_process_finished(self, exit_code: int, exit_status) -> None:
        self._finish_step(exit_code)

    def _finish_step(self, exit_code: int) -> None:
        job = self.current
        if job is None or self._finalized:
            return
        self._finalized = True
        process = self._process
        self._process = None
        if process is not None:
            try:
                process.deleteLater()
            except RuntimeError:
                pass
        elapsed = max(0.0, time.monotonic() - self._step_start)
        if exit_code != 0 or self._failure:
            detail = self._failure or f"exit code {exit_code}"
            self._failure = detail
            self._end_job("failed")
            return
        self._append_log(job, [f"Step elapsed: {_format_seconds(elapsed)}"])
        self._step_index += 1
        self._start_step()

    def _check_stalled(self) -> None:
        job = self.current
        process = self._process
        if job is None or job.status != "running" or process is None:
            return
        if process.state() == QProcess.NotRunning and self._finalized is False:
            # A finished signal may have been lost.
            self._finish_step(process.exitCode())

    def _update_progress(self) -> None:
        job = self.current
        if job is None:
            return
        total = max(1, len(self._steps))
        if self._duration > 0:
            fraction = min(1.0, max(0.0, self._step_time / self._duration))
        else:
            fraction = 1.0 if self._step_time > 0 else 0.0
        job.progress = min(100.0, (self._step_index + fraction) / total * 100.0)
        self.jobChanged.emit(job)

    # ---- lifecycle --------------------------------------------------------
    def _end_job(self, status: str) -> None:
        job = self.current
        if job is None:
            return
        self._watchdog.stop()
        if self._process is not None:
            process = self._process
            self._process = None
            try:
                if process.state() != QProcess.NotRunning:
                    process.kill()
                process.deleteLater()
            except RuntimeError:
                pass
        # A job aborted while paused still accrues that last pause span.
        if self._paused_at:
            job.paused_seconds += time.monotonic() - self._paused_at
            self._paused_at = 0.0
            job.paused_at = 0.0
        job.status = status
        job.finished_at = time.time()
        job.elapsed = max(0.0, job.finished_at - job.started_at - job.paused_seconds)
        summary = [
            f"Job ended: {datetime.fromtimestamp(job.finished_at).isoformat(timespec='seconds')}",
            f"Total elapsed: {_format_seconds(job.elapsed)}",
        ]
        if status == "failed":
            job.error = self._failure or job.error
            self._append_log(job, [f"Job failed: {job.error}"] + summary)
        elif status == "aborted":
            # Keep the progress reached so far - abort is not a completed job.
            self._append_log(job, ["Job aborted by user"] + summary)
        else:
            if job.export_chapters and self._chapters:
                path = write_chapters(job, self._chapters)
                if path:
                    self._append_log(job, [f"Chapters exported: {path}"])
            self._append_log(job, ["All tracks extracted successfully"] + summary)
            job.progress = 100.0
        self.current = None
        self._finalized = True
        self.jobChanged.emit(job)
        self.start_next()

    def _finalize(self) -> None:
        self._end_job("finished")

    def pause(self, job: DemuxJob) -> None:
        if self.current is job and job.status == "running":
            process = self._process
            if process is not None and process.state() == QProcess.Running:
                process.kill()
                self._finalized = True
            job.status = "paused"
            self._paused_at = time.monotonic()
            job.paused_at = time.time()
            self.jobChanged.emit(job)

    def resume(self, job: DemuxJob) -> None:
        if self.current is job and job.status == "paused":
            if self._paused_at:
                job.paused_seconds += time.monotonic() - self._paused_at
                self._paused_at = 0.0
            job.paused_at = 0.0
            job.status = "running"
            self._step_index = self._step_index  # resume at the interrupted step
            self._start_step()
            self._watchdog.start()
            self.jobChanged.emit(job)

    def abort(self, job: DemuxJob) -> None:
        if self.current is job and job.status in ("running", "paused"):
            self._failure = "Aborted by user"
            self._end_job("aborted")

    def remove(self, job: DemuxJob) -> None:
        if job is self.current:
            return
        if job in self.jobs:
            self.jobs.remove(job)
            self.queueChanged.emit()

    def clear_finished(self) -> None:
        self.jobs = [job for job in self.jobs if job.status in ("queued", "running", "paused")]
        self.queueChanged.emit()

    def start_next(self) -> None:
        if self.current is not None:
            return
        for job in self.jobs:
            if job.status == "queued":
                self.start(job)
                return
        self.allFinished.emit()

    def start_all(self) -> None:
        for job in self.jobs:
            if job.status in ("failed", "aborted"):
                job.status = "queued"
                job.error = ""
        self.queueChanged.emit()
        if self.current is None:
            self.start_next()

    def set_chapters(self, chapters: list[Chapter]) -> None:
        self._chapters = list(chapters)

    def set_duration(self, duration: float) -> None:
        self._duration = max(0.0, duration)
