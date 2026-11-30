"""RipToolkits entry point."""

from __future__ import annotations

import platform
import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from app.i18n import init_i18n
from app.main_window import MainWindow
from app.runtime_log import log_runtime, runtime_log_path
from app.settings import AppSettings, cleanup_old_logs, ensure_log_dirs, resource_dir
from app.version import APP_VERSION_TAG


def _install_exception_hook() -> None:
    previous_hook = sys.excepthook

    def hook(exc_type, exc_value, exc_tb) -> None:
        log_runtime(
            "app.exception",
            level="ERROR",
            type=getattr(exc_type, "__name__", str(exc_type)),
            message=exc_value,
        )
        previous_hook(exc_type, exc_value, exc_tb)

    sys.excepthook = hook


def main() -> None:
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    icon_path = resource_dir() / "resources" / "app_icon.ico"
    if icon_path.is_file():
        app.setWindowIcon(QIcon(str(icon_path)))
    app.setApplicationName("RipToolkits")
    app.setOrganizationName("RipToolkits")

    settings = AppSettings()
    ensure_log_dirs()
    init_i18n(settings.language)
    _install_exception_hook()
    removed_logs = cleanup_old_logs(settings.log_retention_days)
    log_runtime(
        "app.start",
        version=APP_VERSION_TAG,
        frozen=bool(getattr(sys, "frozen", False)),
        python=platform.python_version(),
        platform=platform.platform(),
        language=settings.language,
        theme=settings.theme,
        log_retention_days=settings.log_retention_days,
        logs_removed=removed_logs,
        ffmpeg=settings.ffmpeg or "not-found",
        x264=settings.x264 or "not-found",
        x265=settings.x265 or "not-found",
        output_dir=settings.output_dir,
        log_file=runtime_log_path(),
    )
    app.aboutToQuit.connect(lambda: log_runtime("app.exit", version=APP_VERSION_TAG))

    window = MainWindow(settings)
    window.show()
    app.processEvents()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
