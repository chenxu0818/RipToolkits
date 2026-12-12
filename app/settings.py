"""Persistent application settings backed by QSettings."""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

from PySide6.QtCore import QSettings

from .version import APP_REPO


def app_dir() -> Path:
    """Directory containing the running EXE, or the project root in source mode."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resource_dir() -> Path:
    base = getattr(sys, "_MEIPASS", None)
    return Path(base) if base else app_dir()


# PATH CONVENTION (project-wide): every path shown in the UI, stored in a job
# or queue, written to a log, or passed to a tool MUST be normalised through
# ``normalise_path``. QUrl.toLocalFile() yields forward slashes while
# QFileDialog / pathlib yield backslashes on Windows; this single function
# makes both forms identical. All future features must follow this rule.
def normalise_path(path: str) -> str:
    """Return the canonical local path form (native separators, no '..')."""
    if not path:
        return ""
    return os.path.normpath(str(path))


LOG_CATEGORIES = ("reencode", "remux", "demux")
DEFAULT_LOG_RETENTION_DAYS = 30
MIN_LOG_RETENTION_DAYS = 1
MAX_LOG_RETENTION_DAYS = 365
QUEUE_FILE_NAME = "queue.json"
DEMUX_QUEUE_FILE_NAME = "demux_queue.json"
REMUX_QUEUE_FILE_NAME = "remux_queue.json"


def log_retention_days(value) -> int:
    """Normalize a retention value to the allowed 1-365 day range."""
    try:
        days = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LOG_RETENTION_DAYS
    return max(MIN_LOG_RETENTION_DAYS, min(MAX_LOG_RETENTION_DAYS, days))


def cleanup_old_logs(days) -> int:
    """Delete ``*.log`` files under log/ older than ``days``; return removed count."""
    retention = log_retention_days(days)
    root = app_dir() / "log"
    if not root.is_dir():
        return 0
    cutoff = time.time() - retention * 86400
    removed = 0
    for path in root.rglob("*.log"):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            pass
    return removed


def log_dir(category: str = "reencode") -> Path:
    """Directory for per-job logs: log/<category> next to the EXE."""
    directory = app_dir() / "log" / category
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def ensure_log_dirs() -> None:
    """Create the two-level log structure up front."""
    for category in LOG_CATEGORIES:
        log_dir(category)


def queue_file() -> Path:
    """Task queue file next to the EXE (or project root in source mode)."""
    return app_dir() / QUEUE_FILE_NAME


def demux_queue_file() -> Path:
    """Demux task queue file next to the EXE (or project root in source mode)."""
    return app_dir() / DEMUX_QUEUE_FILE_NAME


def remux_queue_file() -> Path:
    """Remux task queue file next to the EXE (or project root in source mode)."""
    return app_dir() / REMUX_QUEUE_FILE_NAME


def load_queue() -> list[dict]:
    """Read persisted jobs; malformed files are ignored without crashing."""
    path = queue_file()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
    except (OSError, ValueError, TypeError):
        pass
    return []


def save_queue(jobs: list[dict]) -> None:
    """Persist job snapshots; failures must never affect the UI."""
    try:
        queue_file().write_text(
            json.dumps(jobs, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        pass


def default_output_dir() -> Path:
    """Default output directory, next to the EXE/source root."""
    directory = app_dir() / "output"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def bundled_tool(name: str, group: str = "ffmpeg") -> str:
    suffix = ".exe" if os.name == "nt" else ""
    candidate = resource_dir() / "resources" / group / (name + suffix)
    return str(candidate) if candidate.is_file() else ""

BUILTIN_TEMPLATE_PRESETS = {"1080p High Quality": "veryslow"}

DEFAULT_TEMPLATES = [
    {
        "name": "1080p High Quality",
        "encoder": "x264 (AVC)",
        "architecture": "64-bit (x64)",
        "variant": "8-bit",
        "mode": "CRF",
        "crf": 18.0,
        "bitrate": 8000,
        "preset": "veryslow",
        "tune": "<None>",
        "profile": "High",
        "custom_params": "",
        "avs2yuv": "",
        "keep_tracks": False,
    },
    {
        "name": "1080p Fast",
        "encoder": "x264 (AVC)",
        "architecture": "64-bit (x64)",
        "variant": "8-bit",
        "mode": "CRF",
        "crf": 22.0,
        "bitrate": 8000,
        "preset": "veryfast",
        "tune": "<None>",
        "profile": "High",
        "custom_params": "",
        "avs2yuv": "",
        "keep_tracks": False,
    },
]


def _migrate_builtin_presets(items: list[dict]) -> bool:
    """Update legacy templates: new preset defaults, restore bit depth."""
    changed = False
    for item in items:
        expected = BUILTIN_TEMPLATE_PRESETS.get(str(item.get("name", "")))
        if expected and item.get("preset") == "slow":
            item["preset"] = expected
            changed = True
        # Templates saved while bit depth was fixed have no variant key.
        if item.get("variant") not in ("8-bit", "10-bit"):
            encoder = str(item.get("encoder") or "")
            item["variant"] = "10-bit" if "265" in encoder else "8-bit"
            changed = True
    return changed


def find_in_path(name: str) -> str:
    found = shutil.which(name)
    return found or ""


class AppSettings:
    def __init__(self):
        self._qs = QSettings("RipToolkits", "RipToolkits")

    # ---- generic helpers -------------------------------------------------
    def value(self, key: str, default=None):
        val = self._qs.value(key, default)
        return default if val is None else val

    def set_value(self, key: str, value) -> None:
        self._qs.setValue(key, value)

    def sync(self) -> None:
        self._qs.sync()

    # ---- typed accessors -------------------------------------------------
    @property
    def language(self) -> str:
        return str(self.value("language", "zh_CN"))

    @language.setter
    def language(self, value: str) -> None:
        self.set_value("language", value)

    @property
    def theme(self) -> str:
        return str(self.value("theme", "light"))

    @theme.setter
    def theme(self, value: str) -> None:
        self.set_value("theme", value)

    def _tool_path(self, name: str, group: str = "ffmpeg") -> str:
        return bundled_tool(name, group) or find_in_path(name)

    @property
    def ffmpeg(self) -> str:
        return self._tool_path("ffmpeg")

    @property
    def ffprobe(self) -> str:
        return self._tool_path("ffprobe")

    @property
    def mkvmerge(self) -> str:
        return self._tool_path("mkvmerge", "mkvtoolnix")

    @property
    def x264(self) -> str:
        return self._tool_path("x264", "encoder")

    @property
    def x265(self) -> str:
        return self._tool_path("x265", "encoder")

    @property
    def vspipe(self) -> str:
        """VapourSynth pipe tool, used only for .vpy script inputs."""
        return find_in_path("vspipe")

    @property
    def output_dir(self) -> str:
        stored = str(self.value("output_dir", ""))
        return stored or str(default_output_dir())

    @output_dir.setter
    def output_dir(self, value: str) -> None:
        self.set_value("output_dir", value)

    @property
    def log_retention_days(self) -> int:
        return log_retention_days(self.value("log_retention_days", DEFAULT_LOG_RETENTION_DAYS))

    @log_retention_days.setter
    def log_retention_days(self, value) -> None:
        self.set_value("log_retention_days", log_retention_days(value))

    @property
    def last_input_dir(self) -> str:
        return str(self.value("last_input_dir", ""))

    @last_input_dir.setter
    def last_input_dir(self, value: str) -> None:
        self.set_value("last_input_dir", value)

    @property
    def last_output_dir(self) -> str:
        return str(self.value("last_output_dir", ""))

    @last_output_dir.setter
    def last_output_dir(self, value: str) -> None:
        self.set_value("last_output_dir", value)

    @property
    def repo_url(self) -> str:
        return str(self.value("repo_url", APP_REPO))

    @repo_url.setter
    def repo_url(self, value: str) -> None:
        self.set_value("repo_url", value)

    # ---- templates -------------------------------------------------------
    def template_dir(self) -> Path:
        directory = app_dir() / "template"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def template_file(self) -> Path:
        return self.template_dir() / "templates.json"

    def templates(self) -> list[dict]:
        file_path = self.template_file()
        if file_path.is_file():
            try:
                data = json.loads(file_path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    items = [item for item in data if isinstance(item, dict)]
                    if _migrate_builtin_presets(items):
                        self.save_templates(items)
                    return items
            except (OSError, ValueError, TypeError):
                pass
        raw = self.value("templates", "")
        if raw:
            try:
                data = json.loads(str(raw))
                if isinstance(data, list):
                    migrated = [item for item in data if isinstance(item, dict)]
                    _migrate_builtin_presets(migrated)
                    self.save_templates(migrated)
                    self._qs.remove("templates")
                    return migrated
            except (ValueError, TypeError):
                pass
        defaults = [dict(item) for item in DEFAULT_TEMPLATES]
        self.save_templates(defaults)
        return defaults

    def save_templates(self, templates: list[dict]) -> None:
        self.template_file().write_text(
            json.dumps(templates, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # ---- helpers ---------------------------------------------------------
    def executable_exists(self, path: str) -> bool:
        if not path:
            return False
        candidate = Path(path)
        if candidate.is_file():
            return os.access(candidate, os.X_OK) or os.name == "nt"
        return bool(find_in_path(path))
