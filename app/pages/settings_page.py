"""Settings page: language, theme, output directory and update checker."""

from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtGui import QFontMetricsF
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..i18n import LANGUAGES, i18n, tr
from ..runtime_log import log_runtime
from ..settings import (
    MAX_LOG_RETENTION_DAYS,
    MIN_LOG_RETENTION_DAYS,
    app_dir,
    cleanup_old_logs,
    resource_dir,
)
from ..theme import ICONS, palette, svg_icon
from ..widgets import NoWheelComboBox, NoWheelSpinBox, ask_yes_no, show_warning
from ..version import (
    APP_VERSION,
    APP_VERSION_TAG,
    BUNDLED_FFMPEG_VERSION,
    BUNDLED_MKVTOOLNIX_VERSION,
    BUNDLED_X264_VERSION,
    BUNDLED_X265_VERSION,
)

_CA_BUNDLE = resource_dir() / "resources" / "cacert.pem"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _ca_context() -> ssl.SSLContext | None:
    """Use the bundled public CA list instead of relying on the OS trust store."""
    if not _CA_BUNDLE.is_file():
        return None
    try:
        return ssl.create_default_context(cafile=str(_CA_BUNDLE))
    except (OSError, ssl.SSLError):
        return None


def _is_cert_error(exc: BaseException) -> bool:
    """Recognize TLS verification failures nested in urllib errors."""
    current = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        if "CERTIFICATE_VERIFY_FAILED" in str(current):
            return True
        current = current.__cause__ or current.__context__
    return False


def _build_opener(context, use_proxy: bool):
    """Shared HTTP opener: bundled CA, proxy on/off (never disables TLS)."""
    handlers = []
    if not use_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    return urllib.request.build_opener(*handlers)


def _request(url: str):
    return urllib.request.Request(url, headers={"User-Agent": "RipToolkits"})


def _windows_asset(data: dict) -> tuple[str, str, str]:
    """Pick the Windows x64 EXE asset and its SHA256 digest from a release.

    GitHub publishes ``digest: sha256:<hex>`` for release assets.  We prefer
    that authoritative value; a release body may also carry a bare SHA256.
    """
    for asset in data.get("assets") or []:
        name = str(asset.get("name") or "")
        lowered = name.lower()
        if lowered.endswith(".exe") and ("win-x64" in lowered or "win64" in lowered or "windows" in lowered):
            url = str(asset.get("browser_download_url") or "")
            digest = str(asset.get("digest") or "")
            if digest.lower().startswith("sha256:"):
                digest = digest.split(":", 1)[1].strip()
            if not digest:
                body = str(data.get("body") or "")
                match = re.search(r"\b([0-9a-fA-F]{64})\b", body)
                digest = match.group(1) if match else ""
            return url, name, digest.lower()
    return "", "", ""


class UpdateChecker(QThread):
    result = Signal(str, str)  # kind -> text
    found = Signal(str, str, str, str)  # version tag, download URL, asset name, sha256

    def __init__(self, repo_url: str, parent=None):
        super().__init__(parent)
        self.repo_url = repo_url

    @staticmethod
    def _fetch(url: str, context, use_proxy: bool):
        opener = _build_opener(context, use_proxy)
        with opener.open(_request(url), timeout=12) as response:
            return json.loads(response.read().decode("utf-8"))

    def run(self) -> None:
        try:
            match = re.search(r"github\.com/([\w.-]+)/([\w.-]+)", self.repo_url or "")
            if not match:
                raise ValueError("invalid repository URL")
            owner, repo = match.group(1), match.group(2)
            url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
            context = _ca_context()
            try:
                data = self._fetch(url, context, use_proxy=True)
            except Exception as exc:
                if not _is_cert_error(exc):
                    raise
                log_runtime("settings.update.retry", mode="no-proxy", detail=str(exc))
                try:
                    data = self._fetch(url, context, use_proxy=False)
                except Exception:
                    # Keep the TLS guidance even if the retry fails differently
                    # (e.g. no direct route while a proxy is required).
                    self.result.emit("cert", tr("settings.updateCertFailed"))
                    return
            latest = str(data.get("tag_name") or "").strip()
            if not latest:
                raise ValueError("no release found")
            if _version_tuple(latest) > _version_tuple(APP_VERSION_TAG):
                self.result.emit("warning", tr("settings.updateAvailable", version=latest))
                url, asset_name, sha256 = _windows_asset(data)
                self.found.emit(latest, url, asset_name, sha256)
            else:
                self.result.emit("success", tr("settings.upToDate"))
        except Exception as exc:  # network / API errors must never crash the UI
            if _is_cert_error(exc):
                self.result.emit("cert", tr("settings.updateCertFailed"))
            else:
                self.result.emit("error", tr("settings.updateFailed", error=str(exc)))


def _version_tuple(text: str) -> tuple:
    parts = re.findall(r"\d+", text)
    return tuple(int(part) for part in parts[:3]) if parts else (0,)


class UpdateDownloader(QThread):
    """Stream a release asset to the EXE directory without blocking the UI."""

    progress = Signal(int)  # 0-100
    finished_ok = Signal(str)  # saved path
    failed = Signal(str)

    def __init__(self, url: str, target: str, expected_sha: str = "", parent=None):
        super().__init__(parent)
        self.url = url
        self.target = target  # full local path, EXE directory
        self.expected_sha = (expected_sha or "").strip().lower()
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    @staticmethod
    def _sha256_file(path: str) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def run(self) -> None:
        temp = self.target + ".part"
        # An update may never replace the running EXE without a published
        # SHA256 digest: a missing/blank value from the API must fail closed.
        if not _SHA256_RE.match(self.expected_sha):
            log_runtime(
                "settings.update.hashMissing", level="ERROR",
                digest=self.expected_sha,
            )
            self.failed.emit(tr("settings.updateHashUnavailable"))
            return
        try:
            context = _ca_context()
            try:
                response = _build_opener(context, True).open(_request(self.url), timeout=60)
            except Exception as exc:
                if not _is_cert_error(exc):
                    raise
                log_runtime("settings.update.downloadRetry", mode="no-proxy", detail=str(exc))
                response = _build_opener(context, False).open(_request(self.url), timeout=60)
            with response:
                total = int(response.headers.get("Content-Length") or 0)
                received = 0
                with open(temp, "wb") as handle:
                    while not self._cancelled:
                        chunk = response.read(256 * 1024)
                        if not chunk:
                            break
                        handle.write(chunk)
                        received += len(chunk)
                        if total > 0:
                            self.progress.emit(min(100, int(received * 100 / total)))
            if self._cancelled:
                try:
                    os.remove(temp)
                except OSError:
                    pass
                return
            # Verify integrity against GitHub's published digest BEFORE the
            # download can replace the running EXE.  A mismatch (or a partial
            # body delivered by a proxy) deletes the file and reports failure.
            actual = self._sha256_file(temp)
            if actual != self.expected_sha:
                try:
                    os.remove(temp)
                except OSError:
                    pass
                log_runtime(
                    "settings.update.hashMismatch", level="ERROR",
                    expected=self.expected_sha, actual=actual,
                )
                self.failed.emit(tr("settings.updateHashMismatch"))
                return
            os.replace(temp, self.target)
            self.finished_ok.emit(self.target)
        except Exception as exc:
            try:
                if os.path.exists(temp):
                    os.remove(temp)
            except OSError:
                pass
            if _is_cert_error(exc):
                self.failed.emit(tr("settings.updateCertFailed"))
            else:
                self.failed.emit(tr("settings.downloadFailed", error=str(exc)))


class _NoWheelSpinBox(NoWheelSpinBox):
    """Retention box: wheel disabled by the base class, typing replaces value."""

    def __init__(self, parent=None):
        super().__init__(parent)
        # Commit on focus-out only; intermediate keystrokes must not trigger
        # log cleanup (e.g. typing 300 would briefly produce 3).
        self.setKeyboardTracking(False)

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        # Select everything so typing replaces the value instead of inserting
        # digits into it (which produced values such as 3030 from 30).
        self.selectAll()


class SettingsPage(QWidget):
    languageChanged = Signal(str)
    themeChanged = Signal(str)
    updateFound = Signal(str)  # version tag discovered by the silent startup check

    def __init__(self, settings, theme: str, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.colors = palette(theme)
        self._label_keys: list[tuple[QLabel, str]] = []
        self._field_labels: list[QLabel] = []
        self._checker: UpdateChecker | None = None
        self._bg_checker: UpdateChecker | None = None
        self._downloader: UpdateDownloader | None = None
        self._update_version: str = ""
        self._build_ui()
        self._load_values()
        self.retranslate()

    def _section(self, key: str, content: QWidget) -> QFrame:
        frame = QFrame()
        frame.setObjectName("section")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(18, 16, 18, 18)
        layout.setSpacing(12)
        label = QLabel(tr(key))
        label.setObjectName("sectionTitle")
        self._label_keys.append((label, key))
        layout.addWidget(label)
        layout.addWidget(content)
        return frame

    # Setting labels share a width so controls stay vertically aligned. The
    # width is measured from the current language's longest label (see
    # retranslate) instead of a hard-coded 150px, which left a large empty gap
    # between short labels and their controls in Chinese.
    FIELD_LABEL_PADDING = 8

    def _field(self, key: str, widget: QWidget) -> QWidget:
        wrapper = QWidget()
        layout = QHBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        label = QLabel(tr(key))
        label.setObjectName("fieldLabel")
        self._label_keys.append((label, key))
        self._field_labels.append(label)
        layout.addWidget(label)
        layout.addWidget(widget, 1)
        return wrapper

    def _row(self, *widgets) -> QHBoxLayout:
        layout = QHBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        for widget in widgets:
            layout.addWidget(widget, 1)
        return layout

    @staticmethod
    def _small(text: str = "") -> QPushButton:
        button = QPushButton(text)
        button.setObjectName("small")
        return button

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 20)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(22, 22, 22, 22)
        layout.setSpacing(14)

        # General -----------------------------------------------------------
        general = QWidget()
        general_layout = QVBoxLayout(general)
        general_layout.setContentsMargins(0, 0, 0, 0)
        general_layout.setSpacing(12)
        self.language_combo = NoWheelComboBox()
        for code, name in LANGUAGES:
            self.language_combo.addItem(name, code)
        self.language_combo.currentIndexChanged.connect(self._on_language_changed)
        self.theme_combo = NoWheelComboBox()
        self.theme_combo.addItem(tr("header.theme.light"), "light")
        self.theme_combo.addItem(tr("header.theme.dark"), "dark")
        self.theme_combo.currentIndexChanged.connect(self._on_theme_changed)
        general_layout.addLayout(self._row(
            self._field("settings.language", self.language_combo),
            self._field("settings.theme", self.theme_combo),
        ))
        layout.addWidget(self._section("settings.general", general))

        # Output ------------------------------------------------------------
        output = QWidget()
        output_layout = QVBoxLayout(output)
        output_layout.setContentsMargins(0, 0, 0, 0)
        output_layout.setSpacing(8)
        self.output_edit = QLineEdit()
        self.output_btn = self._small(tr("common.browse"))
        self.output_btn.clicked.connect(self._browse_output)
        out_field = QWidget()
        out_row = QHBoxLayout(out_field)
        out_row.setContentsMargins(0, 0, 0, 0)
        out_row.setSpacing(8)
        lbl = QLabel(tr("settings.output"))
        lbl.setObjectName("fieldLabel")
        self._label_keys.append((lbl, "settings.output"))
        self._field_labels.append(lbl)
        out_row.addWidget(lbl)
        out_row.addWidget(self.output_edit, 1)
        out_row.addWidget(self.output_btn)
        output_layout.addWidget(out_field)
        layout.addWidget(self._section("settings.output", output))

        # Log retention -----------------------------------------------------
        logs = QWidget()
        logs_layout = QVBoxLayout(logs)
        logs_layout.setContentsMargins(0, 0, 0, 0)
        logs_layout.setSpacing(8)
        self.retention_spin = _NoWheelSpinBox()
        self.retention_spin.setRange(MIN_LOG_RETENTION_DAYS, MAX_LOG_RETENTION_DAYS)
        self.retention_spin.setSingleStep(1)
        logs_layout.addWidget(self._field("settings.logRetention", self.retention_spin))
        retention_hint = QLabel(tr("settings.logRetentionHint"))
        retention_hint.setObjectName("hint")
        retention_hint.setWordWrap(True)
        self._label_keys.append((retention_hint, "settings.logRetentionHint"))
        logs_layout.addWidget(retention_hint)
        layout.addWidget(self._section("settings.logs", logs))

        # Updates -----------------------------------------------------------
        updates = QWidget()
        updates_layout = QVBoxLayout(updates)
        updates_layout.setContentsMargins(0, 0, 0, 0)
        updates_layout.setSpacing(10)
        self.repo_edit = QLineEdit()
        self.repo_edit.setReadOnly(True)
        self.repo_edit.setPlaceholderText("https://github.com/owner/repo")
        repo_field = QWidget()
        repo_row = QHBoxLayout(repo_field)
        repo_row.setContentsMargins(0, 0, 0, 0)
        repo_row.setSpacing(8)
        lbl = QLabel(tr("settings.repo"))
        lbl.setObjectName("fieldLabel")
        self._label_keys.append((lbl, "settings.repo"))
        self._field_labels.append(lbl)
        repo_row.addWidget(lbl)
        repo_row.addWidget(self.repo_edit, 1)
        updates_layout.addWidget(repo_field)

        self.check_btn = QPushButton(tr("settings.checkUpdates"))
        self.check_btn.setIcon(svg_icon(ICONS["refresh"], self.colors["accent"], 15))
        self.check_btn.setObjectName("small")
        self.check_btn.clicked.connect(self._check_updates)
        self.update_status = QLabel("")
        self.update_status.setObjectName("hint")
        repo_hint = QLabel(tr("settings.repoHint"))
        repo_hint.setObjectName("hint")
        self._label_keys.append((repo_hint, "settings.repoHint"))
        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(10)
        action_row.addWidget(self.check_btn)
        action_row.addWidget(repo_hint)
        action_row.addWidget(self.update_status)
        action_row.addStretch(1)
        updates_layout.addLayout(action_row)
        layout.addWidget(self._section("settings.updates", updates))

        # About -------------------------------------------------------------
        about = QWidget()
        about_layout = QVBoxLayout(about)
        about_layout.setContentsMargins(0, 0, 0, 0)
        about_layout.setSpacing(10)
        title = QLabel(f"{tr('app.name')} {APP_VERSION_TAG}")
        title.setObjectName("sectionTitle")
        about_layout.addWidget(title)
        self.about_text = QLabel(tr("settings.aboutText"))
        self.about_text.setWordWrap(True)
        self.about_text.setStyleSheet(f"color: {self.colors['text_dim']}; line-height: 150%;")
        about_layout.addWidget(self.about_text)
        self.ffmpeg_version_label = QLabel(
            tr(
                "settings.ffmpegVersion",
                ffmpeg=BUNDLED_FFMPEG_VERSION,
                mkvmerge=BUNDLED_MKVTOOLNIX_VERSION,
                x264=BUNDLED_X264_VERSION,
                x265=BUNDLED_X265_VERSION,
            )
        )
        self.ffmpeg_version_label.setObjectName("hint")
        about_layout.addWidget(self.ffmpeg_version_label)
        self._about_title = title
        layout.addWidget(self._section("settings.about", about))

        layout.addStretch(1)
        scroll.setWidget(card)
        root.addWidget(scroll)

    # ---- values & events -------------------------------------------------
    def _load_values(self) -> None:
        self.language_combo.blockSignals(True)
        self.theme_combo.blockSignals(True)
        index = self.language_combo.findData(self.settings.language)
        self.language_combo.setCurrentIndex(max(0, index))
        index = self.theme_combo.findData(self.settings.theme)
        self.theme_combo.setCurrentIndex(max(0, index))
        self.language_combo.blockSignals(False)
        self.theme_combo.blockSignals(False)
        self.output_edit.setText(self.settings.output_dir)
        self.repo_edit.setText(self.settings.repo_url)
        self.retention_spin.blockSignals(True)
        self.retention_spin.setValue(self.settings.log_retention_days)
        self.retention_spin.blockSignals(False)
        self.output_edit.editingFinished.connect(self._save_output)
        self.repo_edit.editingFinished.connect(self._save_repo)
        self.retention_spin.valueChanged.connect(self._save_retention)

    def _on_language_changed(self) -> None:
        code = self.language_combo.currentData()
        if not code:
            return
        self.settings.language = code
        self.settings.sync()
        i18n().set_language(code)
        log_runtime("settings.language.changed", language=code)
        self.languageChanged.emit(code)

    def _on_theme_changed(self) -> None:
        theme = self.theme_combo.currentData()
        if not theme:
            return
        self.settings.theme = theme
        self.settings.sync()
        log_runtime("settings.theme.changed", theme=theme)
        self.themeChanged.emit(theme)

    def _browse_output(self) -> None:
        path = QFileDialog.getExistingDirectory(self, tr("settings.output"), self.output_edit.text())
        if path:
            self.output_edit.setText(path)
            self.settings.output_dir = path
            self.settings.sync()
            log_runtime("settings.output.changed", output_dir=path)

    def _save_output(self) -> None:
        value = self.output_edit.text().strip()
        self.settings.output_dir = value
        self.settings.sync()
        log_runtime("settings.output.changed", output_dir=value)

    def _save_repo(self) -> None:
        value = self.repo_edit.text().strip()
        self.settings.repo_url = value
        self.settings.sync()
        log_runtime("settings.repo.changed", repo=value)

    def _save_retention(self, days: int) -> None:
        self.settings.log_retention_days = days
        self.settings.sync()
        removed = cleanup_old_logs(days)
        log_runtime("settings.logRetention.changed", days=days, logs_removed=removed)

    def check_background(self) -> None:
        """Silently check for a newer release at startup.

        Only the ``found`` signal is handled: an up-to-date result, a network
        failure or a TLS problem produces no UI feedback at all. When a newer
        release exists the Updates section is annotated and ``updateFound`` is
        emitted so the main window can badge the Settings menu entry. The
        check never opens a dialog or interrupts what the user is doing.
        """
        if self._update_version:
            return
        if (self._checker is not None and self._checker.isRunning()) or \
           (self._bg_checker is not None and self._bg_checker.isRunning()):
            return
        self._bg_checker = UpdateChecker(self.settings.repo_url, self)
        self._bg_checker.found.connect(self._on_background_found)
        log_runtime("settings.update.background", repo=self.settings.repo_url)
        self._bg_checker.start()

    def _on_background_found(self, version: str, url: str, asset_name: str, sha256: str) -> None:
        self._update_version = version
        self.update_status.setText(tr("settings.updateAvailable", version=version))
        self.update_status.setStyleSheet(
            f"color: {self.colors.get('warning', '#d99a2b')};")
        self.updateFound.emit(version)
        log_runtime("settings.update.backgroundFound", version=version)

    def _check_updates(self) -> None:
        if self._checker is not None and self._checker.isRunning():
            return
        self.settings.repo_url = self.repo_edit.text().strip()
        self.settings.sync()
        self.check_btn.setEnabled(False)
        self.update_status.setText(tr("settings.checking"))
        self._checker = UpdateChecker(self.settings.repo_url, self)
        self._checker.result.connect(self._on_update_result)
        self._checker.found.connect(self._on_update_found)
        log_runtime("settings.update.check", repo=self.settings.repo_url)
        self._checker.start()

    def _on_update_found(self, version: str, url: str, asset_name: str, sha256: str) -> None:
        """Ask whether to download the discovered version (Cancel just closes)."""
        message = tr("settings.newVersionAsk", version=version)
        if not ask_yes_no(self, tr("settings.newVersionTitle"), message):
            return
        if not url or not asset_name:
            show_warning(self, tr("common.error"), tr("settings.downloadNoAsset"))
            return
        if not _SHA256_RE.match((sha256 or "").strip().lower()):
            log_runtime("settings.update.hashMissing", level="ERROR", digest=sha256)
            show_warning(self, tr("common.error"), tr("settings.updateHashUnavailable"))
            self.update_status.setText(tr("settings.updateHashUnavailable"))
            return
        target = os.path.join(str(app_dir()), asset_name)
        self.update_status.setText(tr("settings.downloading"))
        self.check_btn.setEnabled(False)
        self._downloader = UpdateDownloader(url, target, sha256, self)
        self._downloader.progress.connect(self._on_download_progress)
        self._downloader.finished_ok.connect(self._on_download_finished)
        self._downloader.failed.connect(self._on_download_failed)
        log_runtime("settings.update.download", version=version, asset=asset_name)
        self._downloader.start()

    def _on_download_progress(self, percent: int) -> None:
        self.update_status.setText(tr("settings.downloadingPercent", percent=percent))

    def _on_download_finished(self, path: str) -> None:
        self.check_btn.setEnabled(True)
        self.update_status.setText(tr("settings.downloadDone", path=path))
        log_runtime("settings.update.downloaded", path=path)
        if not ask_yes_no(self, tr("settings.launchTitle"), tr("settings.launchAsk")):
            return
        self._launch_new_version(path)

    def _on_download_failed(self, message: str) -> None:
        self.check_btn.setEnabled(True)
        self.update_status.setText(message)
        self.update_status.setStyleSheet(f"color: {self.colors.get('danger', '#e05561')};")
        show_warning(self, tr("common.error"), message)

    def _launch_new_version(self, path: str) -> None:
        """Stop live jobs, then flag the new EXE for main() to start after exit."""
        window = self.window()
        if window is not None and hasattr(window, "shutdown_tasks"):
            window.shutdown_tasks()
        app = QApplication.instance()
        if app is not None:
            # main() reads this after the event loop stops and the single-instance
            # guard has been released, so the new build starts cleanly.
            app.setProperty("launch_after_quit", path)
            app.quit()
        log_runtime("settings.update.launch", path=path)

    def _on_update_result(self, kind: str, text: str) -> None:
        log_runtime(
            "settings.update.result",
            level="ERROR" if kind == "error" else "INFO",
            result=kind,
            detail=text,
        )
        self.check_btn.setEnabled(True)
        self.update_status.setText(text)
        color_key = {"error": "danger", "cert": "warning", "warning": "warning", "success": "success"}.get(
            kind, "text_dim"
        )
        self.update_status.setStyleSheet(f"color: {self.colors.get(color_key, self.colors['text_dim'])};")

    # ---- i18n / theme ----------------------------------------------------
    def retranslate(self) -> None:
        for label, key in self._label_keys:
            label.setText(tr(key))
        # Fit field labels to the current language's longest text so the gap
        # between label and control stays small while controls stay aligned.
        if self._field_labels:
            metrics = QFontMetricsF(self.font())
            longest = max(metrics.horizontalAdvance(label.text()) for label in self._field_labels)
            label_width = int(longest) + self.FIELD_LABEL_PADDING
            for label in self._field_labels:
                label.setFixedWidth(label_width)
        current = self.theme_combo.currentData()
        self.theme_combo.blockSignals(True)
        self.theme_combo.setItemText(0, tr("header.theme.light"))
        self.theme_combo.setItemText(1, tr("header.theme.dark"))
        self.theme_combo.setCurrentIndex(self.theme_combo.findData(current))
        self.theme_combo.blockSignals(False)
        self.output_btn.setText(tr("common.browse"))
        self.check_btn.setText(tr("settings.checkUpdates"))
        if self._update_version:
            self.update_status.setText(
                tr("settings.updateAvailable", version=self._update_version))
        self.about_text.setText(tr("settings.aboutText"))
        self.ffmpeg_version_label.setText(
            tr(
                "settings.ffmpegVersion",
                ffmpeg=BUNDLED_FFMPEG_VERSION,
                mkvmerge=BUNDLED_MKVTOOLNIX_VERSION,
                x264=BUNDLED_X264_VERSION,
                x265=BUNDLED_X265_VERSION,
            )
        )
        self._about_title.setText(f"{tr('app.name')} {APP_VERSION_TAG}")

    def apply_theme(self, theme: str) -> None:
        self.colors = palette(theme)
        self.about_text.setStyleSheet(f"color: {self.colors['text_dim']}; line-height: 150%;")
        self.check_btn.setIcon(svg_icon(ICONS["refresh"], self.colors["accent"], 15))
