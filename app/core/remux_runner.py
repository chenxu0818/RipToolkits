"""Sequential stream-copy job runner for the remux page.

Each job runs in a single FFmpeg process that repackages the selected streams
into one destination container. Progress is read from ``-progress pipe:1`` and
one UTF-8 log file per job is written below ``log/remux``.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QThread, QTimer, Signal

from .demux import format_command
from .remux import (
    RemuxJob,
    build_args,
    incompatibilities,
    needs_timestamp_rebuild,
    output_path_for,
    prepare_timestamps,
)
from ..runtime_log import log_runtime
from ..settings import log_dir

_TIME_RE = re.compile(r"^out_time=(?:(\d+):)?(\d+):(\d+)\.(\d+)")


class _PrepareWorker(QThread):
    """Rebuild raw-video timestamps off the GUI thread.

    mkvmerge has to read and rewrite the whole elementary stream; for a
    multi-gigabyte .264 that takes well over ten seconds.  Running it inside
    ``RemuxRunner.start`` froze the window until it finished.  The result is
    delivered back on the GUI thread via ``prepared`` and picked up by
    :meth:`RemuxRunner._on_prepared`.
    """

    prepared = Signal(object, object, str, list, str)  # original job, prepared job, temp dir, log lines, error

    def __init__(self, job: RemuxJob, mkvmerge: str, parent=None):
        super().__init__(parent)
        self._job = job
        self._mkvmerge = mkvmerge
        self._result: tuple[RemuxJob, str, list[str], str] | None = None

    def run(self) -> None:
        try:
            self._result = prepare_timestamps(self._job, self._mkvmerge, "")
        except Exception as exc:  # never let a worker crash take down the app
            self._result = self._job, "", [], f"Timestamp rebuild failed: {exc}"
        if self._result:
            prepared, temp_dir, lines, error = self._result
            self.prepared.emit(self._job, prepared, temp_dir, list(lines), error)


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


class RemuxRunner(QObject):
    jobChanged = Signal(object)
    queueChanged = Signal()
    allFinished = Signal()
    messageChanged = Signal(str, str)

    def __init__(self, ffmpeg: str, mkvmerge: str = "", parent=None):
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self.mkvmerge = mkvmerge
        self.jobs: list[RemuxJob] = []
        self.current: RemuxJob | None = None
        self._process: QProcess | None = None
        self._buffer = ""
        self._failure = ""
        self._finalized = True
        self._paused_at = 0.0
        self._log_has_content = False
        self._step_start = 0.0
        self._step_time = 0.0
        self._chapter_meta_path = ""
        self._prepared_job: RemuxJob | None = None
        self._temp_dir = ""
        self._prepare_worker: _PrepareWorker | None = None
        self._preparing = False
        self._pending_action = ""  # "pause" requested while preparing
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

    def _prepare_log(self, job: RemuxJob) -> None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        first = job.inputs[0].path if job.inputs else "remux"
        stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(first).stem)[:48] or "remux"
        path = log_dir("remux") / f"{stamp}-{job.id:03d}-{stem}.log"
        job.log_file = str(path)
        self._log_has_content = False
        started = datetime.fromtimestamp(job.started_at).isoformat(timespec="seconds")
        sources = [item.input_path for item in job.inputs]
        self._write_log(job, [
            "RipToolkits remux job",
            f"Job: #{job.id}",
            f"Started: {started}",
            *[f"Source {i + 1}: {path}" for i, path in enumerate(sources)],
            f"Destination: {output_path_for(job)}",
            f"Container: {job.container}",
            f"Streams: {len(job.selected_tracks)}",
            f"Chapters: {job.chapter_source}"
            + (f" #{job.chapter_input + 1}" if job.chapter_source == "input" else "")
            + (f" ({job.chapter_file})" if job.chapter_source == "file" and job.chapter_file else ""),
            f"Chapter name format: {job.chapter_format}",
        ])
        warnings = incompatibilities(job)
        if warnings:
            self._write_log(job, [
                "WARNING: the selected container may not stream-copy these codecs:",
                *warnings,
                "Use MKV to keep every codec losslessly.",
            ], new_section=True)

    def _write_log(self, job: RemuxJob, lines, *, new_section: bool = False) -> None:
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

    def _append_log(self, job: RemuxJob, lines: list[str]) -> None:
        if not lines:
            return
        self._write_log(job, lines)
        for text in lines:
            if not job.log or job.log[-1] != text:
                job.log.append(text)

    # ---- queue management -------------------------------------------------
    def enqueue(self, job: RemuxJob, start: bool = False,
                chapter_meta_path: str = "") -> None:
        self.jobs.append(job)
        self._chapter_meta_path = chapter_meta_path
        self.queueChanged.emit()
        if start:
            self.start(job)

    def start(self, job: RemuxJob) -> bool:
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
        if not job.selected_tracks:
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
        try:
            Path(job.output_dir).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            job.status = "failed"
            job.error = str(exc)
            self.jobChanged.emit(job)
            self.current = None
            return False

        job.output = output_path_for(job)
        self._prepare_log(job)
        if needs_timestamp_rebuild(job):
            # mkvmerge must rewrite the whole elementary stream.  Run it in a
            # worker so the GUI stays responsive; _on_prepared resumes the
            # start sequence on the GUI thread once it finishes.
            self._preparing = True
            self._pending_action = ""
            worker = _PrepareWorker(job, self.mkvmerge, self)
            worker.prepared.connect(self._on_prepared)
            worker.finished.connect(worker.deleteLater)
            worker.finished.connect(self._on_prepare_worker_done)
            self._prepare_worker = worker
            self._write_log(job, ["Preparing timestamps in background..."],
                            new_section=True)
            self.jobChanged.emit(job)
            worker.start()
            return True
        self._launch(job, job, "")
        return True

    # ---- background timestamp preparation -------------------------------
    def _on_prepare_worker_done(self) -> None:
        self._prepare_worker = None

    def _on_prepared(self, job: RemuxJob, prepared: RemuxJob, temp_dir: str,
                     lines: list[str], error: str) -> None:
        """Continue the start sequence after the background rebuild finishes."""
        if job is not self.current:
            # Job was aborted or replaced while preparing: discard the temp copy.
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)
            return
        self._preparing = False
        if lines:
            self._write_log(job, lines, new_section=True)
        if error:
            self._write_log(job, [f"WARNING: {error}; falling back to synthesized "
                                  "timestamps (B-frame order may be incorrect)"],
                            new_section=True)
        if self._pending_action == "pause":
            self._pending_action = ""
            self._prepared_job = prepared
            self._temp_dir = temp_dir
            job.status = "paused"
            job.paused_at = time.time()
            self.jobChanged.emit(job)
            return
        self._pending_action = ""
        self._launch(job, prepared, temp_dir)

    def _launch(self, job: RemuxJob, prepared: RemuxJob, temp_dir: str) -> None:
        """Build the command and start FFmpeg (GUI-thread path)."""
        self._prepared_job = prepared
        self._temp_dir = temp_dir
        args = build_args(prepared, self.ffmpeg, job.output, self._chapter_meta_path)
        job.command = format_command(args)
        self._write_log(job, ["Command:", job.command], new_section=True)
        self._start_process(args)
        self._watchdog.start()
        self.jobChanged.emit(job)

    def _start_process(self, args: list[str]) -> None:
        job = self.current
        if job is None:
            return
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
        output_dir = Path(job.output).parent
        if output_dir.is_dir():
            process.setWorkingDirectory(str(output_dir))
        process.start(args[0], args[1:])
        self._process = process
        if not process.waitForStarted(10000):
            self._failure = process.errorString() or f"Failed to start {args[0]}"
            self._finish(-1)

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
            elif line == "progress=end":
                self._step_time = max(self._step_time, job.duration)
            elif line.startswith("speed="):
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
            self._finish(-1)

    def _on_process_finished(self, exit_code: int, exit_status) -> None:
        self._finish(exit_code)

    def _finish(self, exit_code: int) -> None:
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
        self._append_log(job, [f"Remux elapsed: {_format_seconds(elapsed)}"])
        self._end_job("finished")

    def _check_stalled(self) -> None:
        job = self.current
        process = self._process
        if job is None or job.status != "running" or process is None:
            return
        if process.state() == QProcess.NotRunning and not self._finalized:
            self._finish(process.exitCode())

    def _update_progress(self) -> None:
        job = self.current
        if job is None:
            return
        duration = job.duration
        if duration > 0:
            fraction = min(1.0, max(0.0, self._step_time / duration))
        else:
            fraction = 1.0 if self._step_time > 0 else 0.0
        job.progress = min(100.0, fraction * 100.0)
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
            self._append_log(job, ["Job aborted by user"] + summary)
        else:
            self._append_log(job, [f"Remux finished: {job.output}"] + summary)
            job.progress = 100.0
        if self._temp_dir:
            shutil.rmtree(self._temp_dir, ignore_errors=True)
            self._temp_dir = ""
        self._prepared_job = None
        self.current = None
        self._finalized = True
        self.jobChanged.emit(job)
        self.start_next()

    def pause(self, job: RemuxJob) -> None:
        if self.current is job and job.status == "running":
            if self._preparing:
                # No FFmpeg process yet -- defer until the worker delivers the
                # prepared job, then park it in the paused state.
                self._pending_action = "pause"
                job.status = "paused"
                job.paused_at = time.time()
                self.jobChanged.emit(job)
                return
            process = self._process
            if process is not None and process.state() == QProcess.Running:
                process.kill()
                self._finalized = True
            job.status = "paused"
            self._paused_at = time.monotonic()
            job.paused_at = time.time()
            self.jobChanged.emit(job)

    def resume(self, job: RemuxJob) -> None:
        if self.current is job and job.status == "paused":
            if self._paused_at:
                job.paused_seconds += time.monotonic() - self._paused_at
                self._paused_at = 0.0
            job.paused_at = 0.0
            job.status = "running"
            source = self._prepared_job if self._prepared_job is not None else job
            args = build_args(source, self.ffmpeg, job.output, self._chapter_meta_path)
            job.command = format_command(args)
            self._write_log(job, ["Command:", job.command], new_section=True)
            self._start_process(args)
            self._watchdog.start()
            self.jobChanged.emit(job)

    def abort(self, job: RemuxJob) -> None:
        if self.current is job and job.status in ("running", "paused"):
            self._failure = "Aborted by user"
            if self._preparing:
                # Let the worker finish and clean up its own temp directory.
                # Detach current first so _on_prepared discards the result.
                self._preparing = False
                self._pending_action = ""
                self.current = None
                job.status = "aborted"
                job.finished_at = time.time()
                self._append_log(job, ["Job aborted by user"])
                self.jobChanged.emit(job)
                self.start_next()
                return
            self._end_job("aborted")

    def remove(self, job: RemuxJob) -> None:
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
