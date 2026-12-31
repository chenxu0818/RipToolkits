"""Shared foundation for the three sequential job runners.

Re-encode, demux and remux used to duplicate the same queue bookkeeping,
per-job logging, watchdog and pause-timing code.  Everything that is genuinely
common lives here; each subclass keeps only its process launch, progress
parsing and completion details.

All three runners pause by suspending the live process(es) at OS level with
psutil and resume in place, so a half-finished pass/step/remux keeps its
progress.  ``suspend_current`` / ``resume_current`` are the shared helpers;
JobRunner overrides pause/resume itself because it suspends a whole pipeline
of processes rather than the single FFmpeg process the other two use.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from PySide6.QtCore import QObject, QProcess, QTimer, Signal

from ..runtime_log import log_runtime

# FFmpeg -progress pipe:1 reports "out_time=HH:MM:SS.microseconds".
_TIME_RE = re.compile(r"^out_time=(?:(\d+):)?(\d+):(\d+)\.(\d+)")


def format_seconds(seconds: float) -> str:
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


def parse_out_time(line: str) -> float:
    match = _TIME_RE.match(line.strip())
    if not match:
        return 0.0
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    micros = int((match.group(4) or "0").ljust(6, "0")[:6])
    return hours * 3600 + minutes * 60 + seconds + micros / 1_000_000


class BaseRunner(QObject):
    """Common job-queue engine shared by all three runners.

    Signals are declared here so every runner exposes the same interface;
    ``messageChanged`` is unused by re-encode but harmless to inherit.
    """

    jobChanged = Signal(object)
    queueChanged = Signal()
    allFinished = Signal()
    messageChanged = Signal(str, str)

    def __init__(self, ffmpeg: str, parent=None):
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self.jobs = []
        self.current = None
        self._process: QProcess | None = None
        self._failure = ""
        self._finalized = True
        self._paused_at = 0.0
        self._log_has_content = False
        self._shutting_down = False
        self._watchdog = QTimer(self)
        self._watchdog.setInterval(2000)
        self._watchdog.timeout.connect(self._check_stalled)

    # ---- tool / log -------------------------------------------------------
    def tool_ready(self) -> str:
        if not self.ffmpeg:
            return "FFmpeg executable not found"
        if not os.path.isfile(self.ffmpeg) and not shutil.which(self.ffmpeg):
            return "FFmpeg executable not found"
        return ""

    def _write_log(self, job, lines, *, new_section: bool = False) -> None:
        """Write non-empty lines; a blank line is added only between sections."""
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

    def _append_log(self, job, lines: list[str], *, limit: int = 0) -> None:
        """Write lines to the log and keep the in-memory tail (``limit`` rows)."""
        if not lines:
            return
        self._write_log(job, lines)
        for text in lines:
            if not job.log or job.log[-1] != text:
                job.log.append(text)
        if limit and len(job.log) > limit:
            job.log = job.log[-limit:]

    # ---- watchdog ---------------------------------------------------------
    def _stop_watchdog(self) -> None:
        try:
            self._watchdog.stop()
        except RuntimeError:
            pass  # Qt objects may be gone during shutdown.

    def _check_stalled(self) -> None:
        """Subclasses implement their own lost-signal detection."""

    # ---- pause timing -----------------------------------------------------
    def _mark_paused(self, job) -> None:
        if not self._paused_at:
            self._paused_at = time.monotonic()
            job.paused_at = time.time()

    def _clear_paused(self, job) -> None:
        if self._paused_at:
            job.paused_seconds += time.monotonic() - self._paused_at
            self._paused_at = 0.0
            job.paused_at = 0.0

    def _finish_timing(self, job, status: str) -> None:
        """Common end-of-job status/timing update; subclasses write log details."""
        self._stop_watchdog()
        self._clear_paused(job)
        job.status = status
        job.finished_at = time.time()
        job.elapsed = max(0.0, job.finished_at - job.started_at - job.paused_seconds)

    # ---- unified pause / resume ------------------------------------------
    # Pausing suspends the live process at OS level and resuming wakes it in
    # place, so a half-finished step/remux keeps all its progress.  The watchdog
    # is intentionally left running: every subclass's _check_stalled bails out
    # while status != "running", so a suspended process is never mistaken for a
    # dead one.
    def _pause_targets(self, job) -> list:
        """Live QProcesses to suspend for this job (one FFmpeg process here)."""
        proc = self._process
        return [proc] if proc is not None else []

    @staticmethod
    def _suspend_processes(processes) -> None:
        import psutil

        for proc in processes:
            if proc is not None and proc.processId():
                psutil.Process(proc.processId()).suspend()

    @staticmethod
    def _resume_processes(processes) -> None:
        import psutil

        for proc in processes:
            if proc is not None and proc.processId():
                psutil.Process(proc.processId()).resume()

    def pause(self, job) -> None:
        if self.current is not job or job.status != "running":
            return
        try:
            self._suspend_processes(self._pause_targets(job))
            self._mark_paused(job)
            job.status = "paused"
            log_runtime("job.paused", id=job.id)
        except Exception as exc:
            job.error = "Pause is not supported on this platform"
            log_runtime("job.pause.failed", level="ERROR", id=job.id, reason=exc)
        self.jobChanged.emit(job)

    def resume(self, job) -> None:
        if self.current is not job or job.status != "paused":
            return
        try:
            self._resume_processes(self._pause_targets(job))
            self._clear_paused(job)
            job.status = "running"
            job.error = ""
            log_runtime("job.resumed", id=job.id)
        except Exception as exc:
            job.error = "Failed to resume process"
            log_runtime("job.resume.failed", level="ERROR", id=job.id, reason=exc)
        self.jobChanged.emit(job)

    # ---- queue ------------------------------------------------------------
    def enqueue(self, job, start: bool = False) -> None:
        self.jobs.append(job)
        self.queueChanged.emit()
        if start:
            self.start(job)

    def remove(self, job) -> None:
        if job is self.current:
            return
        if job in self.jobs:
            self.jobs.remove(job)
            self.queueChanged.emit()

    def clear_finished(self) -> None:
        self.jobs = [job for job in self.jobs if job.status in {"queued", "running", "paused"}]
        self.queueChanged.emit()

    def start_next(self) -> None:
        if self._shutting_down or self.current is not None:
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

    # ---- shutdown ---------------------------------------------------------
    def has_active(self) -> bool:
        """Whether a job is currently running or suspended in this runner."""
        return self.current is not None and self.current.status in ("running", "paused")

    def shutdown(self) -> None:
        """Terminate all live work synchronously before the application exits.

        Qt destroys child QProcess objects on window close; letting that happen
        without aborting first kills ffmpeg/mkvmerge mid-write and leaks
        half-finished outputs, 2-pass stats and multi-GB temp directories.
        """
        self._shutting_down = True
        current = self.current
        if current is not None and current.status == "paused":
            try:
                self._resume_processes(self._pause_targets(current))
            except Exception:
                pass
        if self.has_active():
            self.abort(current)
        for job in self.jobs:
            if job.status == "queued":
                job.status = "aborted"
                job.error = "Application closed"
        proc = self._process
        if proc is not None:
            try:
                if proc.state() != QProcess.NotRunning:
                    proc.waitForFinished(5000)
                    if proc.state() != QProcess.NotRunning:
                        proc.kill()
                        proc.waitForFinished(2000)
            except RuntimeError:
                pass
        self._stop_watchdog()
