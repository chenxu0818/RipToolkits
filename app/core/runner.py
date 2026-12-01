"""Sequential native x264/x265 job runner with FFmpeg decode pipes.

Each pass is a small pipeline: FFmpeg decodes into a Y4M pipe and the native
encoder consumes it, writing a bare elementary stream.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QTimer, Signal

from .encoder import (
    EncodeJob,
    EncodeStep,
    avisynth_available,
    build_commands,
    cleanup_2pass_files,
    display_pipeline,
    is_avisynth_script,
    is_vapoursynth_script,
)
from ..runtime_log import log_runtime
from ..settings import log_dir


# Progress line emitted by native x264: "[ 12.3%] 123/456 frames, 12.3 fps, ..."
_X264_PROGRESS_RE = re.compile(
    r"\[\s*([\d.]+)%\]\s+(\d+)/(\d+)\s+frames?,\s*([\d.]+)\s*fps", re.IGNORECASE
)
# x265 progress: "123 frames: 1.5 fps, 1234 kb/s, 5 KB"
_X265_PROGRESS_RE = re.compile(
    r"(\d+)\s+frames?:\s*([\d.]+)\s*fps", re.IGNORECASE
)
# Final summary emitted once encoding ends. Used to show the average speed of
# a finished job instead of "-".
# x264: "encoded 156576 frames, 6.82 fps, 8124.72 kb/s"
_X264_FINAL_RE = re.compile(
    r"encoded\s+\d+\s+frames?,\s*([\d.]+)\s*fps", re.IGNORECASE
)
# x265: "encoded 24 frames in 0.39s (62.34 fps), 5878.15 kb/s, Avg QP:24.46"
_X265_FINAL_RE = re.compile(
    r"encoded\s+\d+\s+frames?\s+in\s+[\d.]+s\s*\(\s*([\d.]+)\s*fps", re.IGNORECASE
)
# Fatal encoder diagnostics. x264/x265 print these on stderr and may keep the
# process alive for a while (or exit with a crash) after emitting them; the job
# must fail as soon as they appear instead of staying "running" forever.
_FATAL_ENCODER_RE = re.compile(
    r"unrecognized option|unrecognised option|unknown option|invalid option|"
    r"\b(?:x264|x265)\s*\[error\]|"
    r"\b(?:error|fatal)\s*:|"
    r"doesn't support a bit depth|unable to open input file|"
    r"invalid argument|no compatible input",
    re.IGNORECASE,
)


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


class JobRunner(QObject):
    jobChanged = Signal(object)
    queueChanged = Signal()
    allFinished = Signal()

    def __init__(
        self, ffmpeg: str, x264: str = "", x265: str = "", vspipe: str = "", parent=None
    ):
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self.x264 = x264
        self.x265 = x265
        self.vspipe = vspipe
        self.jobs: list[EncodeJob] = []
        self.current: EncodeJob | None = None
        self._log_has_content = False
        self._passes: list[list[EncodeStep]] = []
        self._pass_index = 0
        self._total_passes = 1
        self._pass_started_at = time.time()
        self._processes: list[QProcess] = []
        self._encoder_process: QProcess | None = None
        self._encoder_buffer = ""
        self._finished_count = 0
        self._pass_failed = False
        self._pass_process_count = 0
        self._pass_finalized = True
        self._pass_error = ""
        self._stall_ticks = 0
        # Safety net: if QProcess loses a finished signal or a pipeline member
        # dies silently, finalise the job instead of leaving it "running".
        self._watchdog = QTimer(self)
        self._watchdog.setInterval(1500)
        self._watchdog.timeout.connect(self._check_stalled_pass)

    # ---- paths ----------------------------------------------------------
    def _tool_ready(self) -> str:
        """Return an error message if a required tool is missing, else ''."""
        if not self.ffmpeg or (not shutil.which(self.ffmpeg) and not os.path.isfile(self.ffmpeg)):
            return "FFmpeg executable not found"
        if not self.x264 or (not shutil.which(self.x264) and not os.path.isfile(self.x264)):
            return "x264 executable not found"
        if not self.x265 or (not shutil.which(self.x265) and not os.path.isfile(self.x265)):
            return "x265 executable not found"
        return ""

    # ---- logging --------------------------------------------------------
    def _prepare_log(self, job: EncodeJob) -> None:
        stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(job.output).stem)[:48] or "job"
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = log_dir("reencode") / f"{stamp}-{job.id:03d}-{stem}.log"
        job.log_file = str(path)
        started = datetime.fromtimestamp(job.started_at).isoformat(timespec="seconds")
        self._log_has_content = False
        self._write_log_lines(job, [
            f"RipToolkits encode job #{job.id}",
            f"Started: {started}",
            f"Source: {job.input}",
            f"Output: {job.output}",
            f"Mode: {job.options.get('mode')} | Encoder: {job.options.get('encoder')}",
        ])
        self._write_log_lines(
            job, ["Command:", job.command], new_section=True
        )

    def _write_log_lines(self, job: EncodeJob, lines, *, new_section: bool = False) -> None:
        """Write non-empty lines; add a blank line only between log sections."""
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

    def _write_pass_end(self, job: EncodeJob, exit_code: int, exit_status) -> tuple[str, str, float]:
        started = datetime.fromtimestamp(self._pass_started_at).isoformat(timespec="seconds")
        ended = datetime.now().isoformat(timespec="seconds")
        elapsed = max(0.0, time.time() - self._pass_started_at)
        self._write_log_lines(job, [
            f"Pass ended: {ended}",
            f"Pass elapsed: {_format_seconds(elapsed)}",
            f"Exit code: {exit_code} ({exit_status})",
        ])
        return started, ended, elapsed

    def _write_job_end(self, job: EncodeJob) -> None:
        job.finish()
        ended = datetime.fromtimestamp(job.finished_at).isoformat(timespec="seconds")
        self._write_log_lines(job, [
            f"Job ended: {ended}",
            f"Total elapsed: {_format_seconds(job.wall_elapsed)}",
        ], new_section=True)

    def _append_job_log(self, job: EncodeJob, lines: list[str]) -> None:
        if not lines:
            return
        self._write_log_lines(job, lines)
        for text in lines:
            if not job.log or job.log[-1] != text:
                job.log.append(text)
        if len(job.log) > 500:
            job.log = job.log[-500:]

    def _stop_watchdog(self) -> None:
        try:
            self._watchdog.stop()
        except RuntimeError:
            pass  # Qt objects may already be gone during app shutdown.

    def _stop_pass(self) -> None:
        """Stop the watchdog; pass is now in a terminal state."""
        self._stop_watchdog()
        self._pass_finalized = True

    def _all_processes_stopped(self) -> bool:
        if not self._processes:
            return False
        try:
            return all(proc.state() == QProcess.NotRunning for proc in self._processes)
        except RuntimeError:
            return False

    def _finalize_failed_pass(
        self, job: EncodeJob, exit_code: int = -1, exit_status: str = "Error"
    ) -> None:
        """Fail the current job exactly once, whatever triggered the failure."""
        if self._pass_finalized or self.current is not job:
            return
        self._stop_pass()
        self._terminate_all()
        self._write_pass_end(job, exit_code, exit_status)
        job.status = "failed"
        job.error = (
            self._pass_error
            or (job.log[-1] if job.log else "")
            or f"Encoder exited with code {exit_code} ({exit_status})"
        )
        self._write_job_end(job)
        self._write_log_lines(job, ["[result] failed"])
        log_runtime(
            "job.failed",
            level="ERROR",
            id=job.id,
            output=job.output,
            reason=job.error,
            ended=datetime.fromtimestamp(job.finished_at).isoformat(timespec="seconds"),
            total_elapsed=_format_seconds(job.wall_elapsed),
        )
        self.current = None
        self.jobChanged.emit(job)
        self.queueChanged.emit()
        self.start_next()

    def _check_stalled_pass(self) -> None:
        """Catch passes whose processes all died without a final completion."""
        job = self.current
        if job is None or self._pass_finalized or not self._processes:
            self._stall_ticks = 0
            return
        if self._finished_count >= self._pass_process_count or not self._all_processes_stopped():
            self._stall_ticks = 0
            return
        # Two consecutive quiet ticks avoid racing with queued finished signals.
        self._stall_ticks += 1
        if self._stall_ticks < 2:
            return
        self._stall_ticks = 0
        self._pass_error = self._pass_error or "Encoder process ended without completion signal"
        self._append_job_log(job, [self._pass_error])
        self._finalize_failed_pass(job, -1, "NoFinishSignal")

    # ---- queue operations ------------------------------------------------
    def enqueue(self, job: EncodeJob, start: bool = False) -> None:
        self.jobs.append(job)
        log_runtime(
            "job.queued",
            id=job.id,
            source=job.input,
            output=job.output,
            encoder=job.options.get("encoder"),
            mode=job.options.get("mode"),
            start_now=start,
        )
        self.queueChanged.emit()
        self.jobChanged.emit(job)
        if start:
            self.start(job)

    def start(self, job: EncodeJob) -> bool:
        if self.current is not None:
            return False
        self._watchdog.stop()
        error = self._tool_ready()
        if not error and is_vapoursynth_script(job.input):
            if not self.vspipe or (
                not shutil.which(self.vspipe) and not os.path.isfile(self.vspipe)
            ):
                error = "VapourSynth vspipe not found"
        if not error and is_avisynth_script(job.input) and not avisynth_available():
            error = "AviSynth runtime not found"
        if error:
            job.status = "failed"
            job.error = error
            log_runtime("job.start.failed", level="ERROR", id=job.id, reason=error)
            self.jobChanged.emit(job)
            return False

        self._passes = build_commands(
            job, self.ffmpeg, self.x264, self.x265, self.vspipe
        )
        self._pass_index = 0
        self._total_passes = len(self._passes)
        job.command = display_pipeline(self._passes)
        job.begin()
        self._prepare_log(job)
        log_runtime(
            "job.start",
            id=job.id,
            mode=job.options.get("mode"),
            passes=self._total_passes,
            output=job.output,
            log_file=job.log_file,
            started=datetime.fromtimestamp(job.started_at).isoformat(timespec="seconds"),
        )
        job.status = "running"
        job.progress = 0.0
        job.elapsed = 0.0
        job.speed = "-"
        job.final_speed = "-"
        job.error = ""
        self.current = job
        output_dir = Path(job.output).parent
        if output_dir.is_dir():
            for proc in self._processes:
                proc.setWorkingDirectory(str(output_dir))
        return self._start_pass()

    def _spawn_step(self, step: EncodeStep, next_step: EncodeStep | None) -> QProcess:
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.SeparateChannels)
        if step.pipe_stdout and next_step is not None:
            # Defer actual linking until the next process exists.
            pass
        proc.start(step.args[0], step.args[1:])
        return proc

    def _start_pass(self) -> bool:
        job = self.current
        if job is None:
            return False
        steps = self._passes[self._pass_index]
        self._encoder_buffer = ""
        self._pass_started_at = time.time()
        self._finished_count = 0
        self._pass_failed = False
        self._pass_finalized = False
        self._pass_error = ""
        self._stall_ticks = 0
        started = datetime.fromtimestamp(self._pass_started_at).isoformat(timespec="seconds")
        self._write_log_lines(job, [
            f"--- Pass {self._pass_index + 1}/{self._total_passes} ---",
            f"Pass started: {started}",
            f"Pass command: {display_pipeline([steps])}",
        ], new_section=True)
        log_runtime(
            "job.pass.start",
            id=job.id,
            pass_index=self._pass_index + 1,
            total=self._total_passes,
            started=started,
        )

        # Create all processes first so Qt can wire stdout -> stdin pipes.
        self._processes = []
        for step in steps:
            proc = QProcess(self)
            proc.setProcessChannelMode(QProcess.SeparateChannels)
            self._processes.append(proc)
        # Wire pipes: each step with pipe_stdout feeds the next step's stdin.
        for index, step in enumerate(steps):
            if step.pipe_stdout and index + 1 < len(self._processes):
                self._processes[index].setStandardOutputProcess(self._processes[index + 1])

        self._pass_process_count = len(self._processes)
        # Connect callbacks.
        for index, proc in enumerate(self._processes):
            proc.finished.connect(
                lambda code, status, i=index: self._on_process_finished(i, code, status)
            )
            proc.errorOccurred.connect(
                lambda error, i=index: self._on_process_error(i, error)
            )
            step = steps[index]
            if step.kind == "encode":
                self._encoder_process = proc
                proc.readyReadStandardError.connect(self._on_encoder_stderr)
                proc.readyReadStandardOutput.connect(self._on_discard_stdout)
            else:
                proc.readyReadStandardError.connect(self._on_helper_stderr)
                proc.readyReadStandardOutput.connect(self._on_discard_stdout)

        # Start all; the encoder may receive EOF before decode starts, which
        # QProcess buffers correctly through the pipe.
        output_dir = Path(job.output).parent
        for proc in self._processes:
            if output_dir.is_dir():
                proc.setWorkingDirectory(str(output_dir))
        for step, proc in zip(steps, self._processes):
            proc.start(step.args[0], step.args[1:])
            if not proc.waitForStarted(10000):
                job.status = "failed"
                job.error = proc.errorString() or f"Failed to start {step.args[0]}"
                self._terminate_all()
                self._write_pass_end(job, -1, "StartFailed")
                self._write_job_end(job)
                self._write_log_lines(job, ["[result] failed"])
                log_runtime(
                    "job.pass.start.failed",
                    level="ERROR",
                    id=job.id,
                    pass_index=self._pass_index + 1,
                    reason=job.error,
                )
                log_runtime("job.failed", level="ERROR", id=job.id, reason=job.error, ended=job.finished_at)
                self._stop_pass()
                self.current = None
                self.jobChanged.emit(job)
                return False
        self._watchdog.start()
        self.jobChanged.emit(job)
        return True

    def _terminate_all(self) -> None:
        for proc in self._processes:
            if proc.state() != QProcess.NotRunning:
                proc.kill()
                proc.waitForFinished(2000)
        self._processes = []
        self._encoder_process = None

    def start_next(self) -> None:
        if self.current is not None:
            return
        for job in self.jobs:
            if job.status == "queued":
                self.start(job)
                return

    def pause(self, job: EncodeJob) -> None:
        if self.current is not job or job.status != "running":
            return
        try:
            import psutil

            for proc in self._processes:
                if proc.processId():
                    psutil.Process(proc.processId()).suspend()
            job.pause()
            job.status = "paused"
            log_runtime("job.paused", id=job.id)
        except Exception as exc:
            job.error = "Pause is not supported on this platform"
            log_runtime("job.pause.failed", level="ERROR", id=job.id, reason=exc)
        self.jobChanged.emit(job)

    def resume(self, job: EncodeJob) -> None:
        if self.current is not job or job.status != "paused":
            return
        try:
            import psutil

            for proc in self._processes:
                if proc.processId():
                    psutil.Process(proc.processId()).resume()
            job.resume()
            job.status = "running"
            job.error = ""
            log_runtime("job.resumed", id=job.id)
        except Exception as exc:
            job.error = "Failed to resume process"
            log_runtime("job.resume.failed", level="ERROR", id=job.id, reason=exc)
        self.jobChanged.emit(job)

    def abort(self, job: EncodeJob) -> None:
        if job.status in {"finished", "failed", "aborted"}:
            return
        if self.current is job:
            self._stop_pass()
            self._terminate_all()
            job.status = "aborted"
            self._write_pass_end(job, -1, "Killed")
            self._write_job_end(job)
            self._write_log_lines(job, ["[result] aborted"])
            cleanup_2pass_files(job)
            log_runtime("job.aborted", id=job.id, output=job.output, total_elapsed=job.wall_elapsed)
            self.current = None
        else:
            job.status = "aborted"
            log_runtime("job.aborted", id=job.id, output=job.output)
        job.speed = "-"
        self.jobChanged.emit(job)
        self.start_next()

    def remove(self, job: EncodeJob) -> None:
        if job is self.current:
            self.abort(job)
        if job in self.jobs:
            self.jobs.remove(job)
        self.queueChanged.emit()

    def clear_finished(self) -> None:
        self.jobs = [job for job in self.jobs if job.status in {"queued", "running", "paused"}]
        self.queueChanged.emit()

    def start_all(self) -> None:
        for job in self.jobs:
            if job.status == "queued":
                self.start(job)
                break

    # ---- process callbacks ----------------------------------------------
    def _on_discard_stdout(self) -> None:
        # decoder stdout is consumed by the encoder pipe; encoder stdout is unused.
        sender = self.sender()
        if isinstance(sender, QProcess):
            sender.readAllStandardOutput()

    def _on_helper_stderr(self) -> None:
        """FFmpeg helper errors (usually empty with -loglevel error)."""
        proc = self.sender()
        if not isinstance(proc, QProcess) or self.current is None:
            return
        data = proc.readAllStandardError().data().decode("utf-8", "replace")
        lines = [line.rstrip() for line in data.splitlines() if line.strip()]
        if lines:
            self._append_job_log(self.current, lines)

    def _on_process_error(self, index: int, error) -> None:
        """QProcess-level failures (crash, broken pipe, read/write error)."""
        job = self.current
        if job is None or self._pass_finalized:
            return
        message = f"Process error: {error.name if hasattr(error, 'name') else error}"
        if not self._pass_error:
            self._pass_error = message
        self._append_job_log(job, [message])
        log_runtime(
            "job.process.error",
            level="ERROR",
            id=job.id,
            pass_index=self._pass_index + 1,
            step=index + 1,
            error=message,
        )

    def _on_encoder_stderr(self) -> None:
        """Parse native x264/x265 progress and keep the full info summary."""
        proc = self.sender()
        if not isinstance(proc, QProcess) or self.current is None:
            return
        job = self.current
        data = proc.readAllStandardError().data().decode("utf-8", "replace")
        self._encoder_buffer += data
        # Encoders use carriage returns for live progress; split on both.
        chunks = re.split(r"[\r\n]", self._encoder_buffer)
        self._encoder_buffer = chunks.pop() if chunks else ""
        kept: list[str] = []
        fatal = ""
        for raw in chunks:
            line = raw.strip()
            if not line:
                continue
            if not self._pass_failed and _FATAL_ENCODER_RE.search(line):
                self._pass_failed = True
                fatal = line
            # Capture the final average fps from the encoder summary line.
            self._parse_final_speed(job, line)
            # Live progress lines are discarded from the saved log but parsed.
            if self._parse_progress(job, line):
                continue
            kept.append(line.rstrip("\r"))
        if kept:
            self._append_job_log(job, kept)
        if fatal:
            self._pass_error = fatal
            log_runtime("job.encoder.error", level="ERROR", id=job.id, reason=fatal)
            # Defer so Qt can finish delivering the current stderr batch.
            QTimer.singleShot(0, lambda j=job: self._finalize_failed_pass(j, -1, "EncoderError"))
        self.jobChanged.emit(job)

    @staticmethod
    def _parse_final_speed(job: EncodeJob, line: str) -> None:
        """Remember the encoder's final average fps for a finished job."""
        match = _X264_FINAL_RE.search(line)
        if not match:
            match = _X265_FINAL_RE.search(line)
        if match:
            job.final_speed = f"{match.group(1)} fps"

    def _parse_progress(self, job: EncodeJob, line: str) -> bool:
        """Return True when the line was a transient progress update."""
        match = _X264_PROGRESS_RE.search(line)
        if match:
            # x264 gives a direct percentage.
            job.progress = min(
                99.9,
                (self._pass_index + float(match.group(1)) / 100.0)
                * 100.0 / self._total_passes,
            )
            job.speed = f"{match.group(4)} fps"
            return True
        match = _X265_PROGRESS_RE.search(line)
        if match:
            frames = int(match.group(1))
            job.speed = f"{match.group(2)} fps"
            if job.total_frames > 0:
                fraction = min(0.999, frames / job.total_frames)
                job.progress = (self._pass_index + fraction) * 100.0 / self._total_passes
            return True
        return False

    def _on_process_finished(self, index: int, exit_code: int, exit_status) -> None:
        job = self.current
        if job is None or self._pass_finalized:
            return
        if exit_status != QProcess.NormalExit or exit_code != 0:
            self._pass_failed = True
            if not self._pass_error:
                self._pass_error = f"Process exited with code {exit_code} ({exit_status})"
        # Flush any trailing encoder buffer.
        if self._encoder_buffer.strip():
            self._append_job_log(job, [self._encoder_buffer.strip()])
            self._encoder_buffer = ""
        self._finished_count += 1
        expected = self._pass_process_count or len(self._processes)
        # Finalise early if a pipeline member failed and nothing is running;
        # a lost finished signal must not leave the job marked "running".
        if self._finished_count < expected and not (
            self._pass_failed and self._all_processes_stopped()
        ):
            return
        self._stop_watchdog()
        # All processes in this pass finished.
        log_runtime(
            "job.pass.finished",
            id=job.id,
            pass_index=self._pass_index + 1,
            total=self._total_passes,
            exit_code=exit_code,
            exit_status=exit_status,
            pass_elapsed=_format_seconds(max(0.0, time.time() - self._pass_started_at)),
        )
        failed = self._pass_failed
        self._processes = []
        self._encoder_process = None
        if job.status == "aborted":
            self._stop_pass()
            return
        if failed:
            cleanup_2pass_files(job)
            self._finalize_failed_pass(job, exit_code, exit_status)
            return

        self._pass_finalized = True
        started, ended, pass_elapsed = self._write_pass_end(job, exit_code, exit_status)
        job.progress = (self._pass_index + 1) * 100.0 / self._total_passes
        if self._pass_index + 1 < self._total_passes:
            self._pass_index += 1
            job.speed = "-"
            self.jobChanged.emit(job)
            self._start_pass()
            return

        # Job complete. Show the encoder's final average fps instead of "-".
        job.status = "finished"
        job.progress = 100.0
        job.speed = job.final_speed if job.final_speed != "-" else "-"
        cleanup_2pass_files(job)
        self._write_job_end(job)
        self._write_log_lines(job, ["[result] finished"])
        log_runtime(
            "job.finished",
            id=job.id,
            output=job.output,
            elapsed=job.elapsed,
            ended=datetime.fromtimestamp(job.finished_at).isoformat(timespec="seconds"),
            total_elapsed=_format_seconds(job.wall_elapsed),
        )
        self.current = None
        self.jobChanged.emit(job)
        self.queueChanged.emit()
        self.start_next()
        if not any(j.status in {"queued", "running", "paused"} for j in self.jobs):
            self.allFinished.emit()
