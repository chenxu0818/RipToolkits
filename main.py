"""RipToolkits entry point."""

from __future__ import annotations

import platform
import sys
import traceback

from PySide6.QtCore import QProcess, Qt
from PySide6.QtGui import QIcon
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

from app.i18n import init_i18n
from app.main_window import MainWindow
from app.runtime_log import log_runtime, runtime_log_path
from app.settings import AppSettings, cleanup_old_logs, ensure_log_dirs, resource_dir
from app.version import APP_VERSION_TAG

SINGLE_INSTANCE_KEY = "RipToolkits-SingleInstance"


class SingleInstanceGuard:
    """Named-pipe guard: keep one instance and activate it on a second launch."""

    def __init__(self, key: str):
        self._key = key
        self._server = QLocalServer()
        self._on_activate = None

    def already_running(self) -> bool:
        probe = QLocalSocket()
        probe.connectToServer(self._key)
        if probe.waitForConnected(300):
            probe.write(b"activate")
            probe.flush()
            probe.waitForBytesWritten(300)
            probe.disconnectFromServer()
            probe.deleteLater()
            return True
        probe.deleteLater()
        return False

    def listen(self, on_activate) -> bool:
        self._on_activate = on_activate
        if not self._server.listen(self._key):
            # A crashed process can leave a stale endpoint; remove only after
            # already_running() confirmed nothing else is listening.
            QLocalServer.removeServer(self._key)
            if not self._server.listen(self._key):
                return False
        self._server.newConnection.connect(self._on_new_connection)
        return True

    def _on_new_connection(self) -> None:
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            socket.readyRead.connect(lambda s=socket: self._on_ready(s))

    def _on_ready(self, socket) -> None:
        socket.readAll()
        if self._on_activate is not None:
            self._on_activate()

    def close(self) -> None:
        self._server.close()
        QLocalServer.removeServer(self._key)


def _install_exception_hook() -> None:
    previous_hook = sys.excepthook

    def hook(exc_type, exc_value, exc_tb) -> None:
        # Record the stack so windowed builds (which have no console) still
        # leave enough context to locate an unhandled exception later.
        stack = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        log_runtime(
            "app.exception",
            level="ERROR",
            type=getattr(exc_type, "__name__", str(exc_type)),
            message=exc_value,
            traceback=stack,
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

    guard = SingleInstanceGuard(SINGLE_INSTANCE_KEY)
    if guard.already_running():
        log_runtime("app.duplicate", detail="another instance is running")
        return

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
    app.aboutToQuit.connect(guard.close)

    window = MainWindow(settings)
    guard.listen(window.activate_window)
    window.show()
    app.processEvents()
    exit_code = app.exec()
    # An update may have requested a relaunch; by now aboutToQuit has closed
    # the single-instance guard, so the new EXE can start without being blocked.
    pending = app.property("launch_after_quit")
    if pending:
        QProcess.startDetached(str(pending))
        log_runtime("app.relaunch", path=str(pending))
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
