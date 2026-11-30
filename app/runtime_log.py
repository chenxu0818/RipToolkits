"""Application runtime log: one lightweight log file for program events."""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path

from .settings import app_dir

LOG_PREFIX = "app"
ARCHIVE_SUFFIX = ".archive.log"
MAX_LOG_BYTES = 1024 * 1024  # rotate after 1 MiB
MAX_ARCHIVES = 5
_LOCK = threading.Lock()

_FIELD_MAX = 500


def runtime_log_path() -> Path:
    """Return ``log/app-YYYY-MM-DD.log`` next to the EXE (or project root)."""
    directory = app_dir() / "log"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{LOG_PREFIX}-{datetime.now():%Y-%m-%d}.log"


def _rotate_if_needed(path: Path) -> None:
    try:
        if not path.is_file() or path.stat().st_size < MAX_LOG_BYTES:
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        path.rename(path.with_name(f"{path.stem}-{stamp}{ARCHIVE_SUFFIX}"))
    except OSError:
        return
    try:
        archives = sorted(
            path.parent.glob(f"*{ARCHIVE_SUFFIX}"),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        for old in archives[MAX_ARCHIVES:]:
            old.unlink()
    except OSError:
        pass


def log_runtime(event: str, level: str = "INFO", **fields) -> None:
    """Append one runtime event. Logging must never break the UI."""
    try:
        path = runtime_log_path()
        timestamp = datetime.now().isoformat(timespec="seconds")
        parts = [timestamp, level.upper(), event]
        for key, value in fields.items():
            if value is None:
                continue
            text = str(value).replace("\r", " ").replace("\n", " ")
            if len(text) > _FIELD_MAX:
                text = text[: _FIELD_MAX - 3] + "..."
            parts.append(f"{key}={text}")
        line = " | ".join(parts) + "\n"
        with _LOCK:
            _rotate_if_needed(path)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line)
    except (OSError, ValueError, TypeError):
        pass
