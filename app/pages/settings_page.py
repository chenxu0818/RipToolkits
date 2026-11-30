"""Settings page: language, theme, output directory and update checker."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..i18n import LANGUAGES, i18n, tr
from ..runtime_log import log_runtime
from ..settings import cleanup_old_logs
from ..theme import ICONS, palette, svg_icon
from ..version import (
    APP_VERSION,
    APP_VERSION_TAG,
    BUNDLED_FFMPEG_VERSION,
    BUNDLED_X264_VERSION,
    BUNDLED_X265_VERSION,
)


class UpdateChecker(QThread):
    result = Signal(str, str)  # kind -> text

    def __init__(self, repo_url: str, parent=None):
        super().__init__(parent)
        self.repo_url = repo_url

    def run(self) -> None:
        try:
            match = re.search(r"github\.com/([\w.-]+)/([\w.-]+)", self.repo_url or "")
            if not match:
                raise ValueError("invalid repository URL")
            owner, repo = match.group(1), match.group(2)
            url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
            request = urllib.request.Request(url, headers={"User-Agent": "RipToolkits"})
            with urllib.request.urlopen(request, timeout=12) as response:
                data = json.loads(response.read().decode("utf-8"))
            latest = str(data.get("tag_name") or "").strip()
            if not latest:
                raise ValueError("no release found")
            if _version_tuple(latest) > _version_tuple(APP_VERSION_TAG):
                self.result.emit("warning", tr("settings.updateAvailable", version=latest))
            else:
                self.result.emit("success", tr("settings.upToDate"))
        except Exception as exc:  # network / API errors must never crash the UI
            self.result.emit("error", tr("settings.updateFailed", error=str(exc)))


def _version_tuple(text: str) -> tuple:
    parts = re.findall(r"\d+", text)
    return tuple(int(part) for part in parts[:3]) if parts else (0,)


class SettingsPage(QWidget):
    languageChanged = Signal(str)
    themeChanged = Signal(str)

    def __init__(self, settings, theme: str, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.colors = palette(theme)
        self._label_keys: list[tuple[QLabel, str]] = []
        self._checker: UpdateChecker | None = None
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

    def _field(self, key: str, widget: QWidget) -> QWidget:
        wrapper = QWidget()
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)
        label = QLabel(tr(key))
        label.setObjectName("fieldLabel")
        self._label_keys.append((label, key))
        layout.addWidget(label)
        layout.addWidget(widget)
        return wrapper

    def _row(self, *widgets) -> QHBoxLayout:
        layout = QHBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        for widget in widgets:
            layout.addWidget(widget)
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
        self.language_combo = QComboBox()
        for code, name in LANGUAGES:
            self.language_combo.addItem(name, code)
        self.language_combo.currentIndexChanged.connect(self._on_language_changed)
        self.theme_combo = QComboBox()
        self.theme_combo.addItem(tr("header.theme.light"), "light")
        self.theme_combo.addItem(tr("header.theme.dark"), "dark")
        self.theme_combo.currentIndexChanged.connect(self._on_theme_changed)
        general_layout.addLayout(self._row(
            self._field("settings.language", self.language_combo),
            self._field("settings.theme", self.theme_combo),
        ))
        hint = QLabel(tr("settings.languageHint"))
        hint.setObjectName("hint")
        self._label_keys.append((hint, "settings.languageHint"))
        general_layout.addWidget(hint)
        layout.addWidget(self._section("settings.general", general))

        # Output ------------------------------------------------------------
        output = QWidget()
        output_layout = QVBoxLayout(output)
        output_layout.setContentsMargins(0, 0, 0, 0)
        output_layout.setSpacing(8)
        self.output_edit = QLineEdit()
        self.output_btn = self._small(tr("common.browse"))
        self.output_btn.clicked.connect(self._browse_output)
        wrapper = QWidget()
        wrapper.setLayout(QVBoxLayout())
        wrapper.layout().setContentsMargins(0, 0, 0, 0)
        wrapper.layout().setSpacing(5)
        lbl = QLabel(tr("settings.output"))
        lbl.setObjectName("fieldLabel")
        self._label_keys.append((lbl, "settings.output"))
        wrapper.layout().addWidget(lbl)
        wrapper.layout().addLayout(self._row(self.output_edit, self.output_btn))
        output_layout.addWidget(wrapper)
        layout.addWidget(self._section("settings.output", output))

        # Log retention -----------------------------------------------------
        logs = QWidget()
        logs_layout = QVBoxLayout(logs)
        logs_layout.setContentsMargins(0, 0, 0, 0)
        logs_layout.setSpacing(8)
        self.retention_spin = QSpinBox()
        self.retention_spin.setRange(0, 3650)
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
        self.repo_edit.setPlaceholderText("https://github.com/owner/repo")
        wrapper = QWidget()
        wrapper.setLayout(QVBoxLayout())
        wrapper.layout().setContentsMargins(0, 0, 0, 0)
        wrapper.layout().setSpacing(5)
        lbl = QLabel(tr("settings.repo"))
        lbl.setObjectName("fieldLabel")
        self._label_keys.append((lbl, "settings.repo"))
        wrapper.layout().addWidget(lbl)
        wrapper.layout().addWidget(self.repo_edit)
        updates_layout.addWidget(wrapper)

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

    def _check_updates(self) -> None:
        if self._checker is not None and self._checker.isRunning():
            return
        self.settings.repo_url = self.repo_edit.text().strip()
        self.settings.sync()
        self.check_btn.setEnabled(False)
        self.update_status.setText(tr("settings.checking"))
        self._checker = UpdateChecker(self.settings.repo_url, self)
        self._checker.result.connect(self._on_update_result)
        log_runtime("settings.update.check", repo=self.settings.repo_url)
        self._checker.start()

    def _on_update_result(self, kind: str, text: str) -> None:
        log_runtime(
            "settings.update.result",
            level="ERROR" if kind == "error" else "INFO",
            result=kind,
            detail=text,
        )
        self.check_btn.setEnabled(True)
        self.update_status.setText(text)
        self.update_status.setStyleSheet(f"color: {self.colors.get(kind, self.colors['text_dim'])};")

    # ---- i18n / theme ----------------------------------------------------
    def retranslate(self) -> None:
        for label, key in self._label_keys:
            label.setText(tr(key))
        current = self.theme_combo.currentData()
        self.theme_combo.blockSignals(True)
        self.theme_combo.setItemText(0, tr("header.theme.light"))
        self.theme_combo.setItemText(1, tr("header.theme.dark"))
        self.theme_combo.setCurrentIndex(self.theme_combo.findData(current))
        self.theme_combo.blockSignals(False)
        self.output_btn.setText(tr("common.browse"))
        self.check_btn.setText(tr("settings.checkUpdates"))
        self.about_text.setText(tr("settings.aboutText"))
        self.ffmpeg_version_label.setText(
            tr(
                "settings.ffmpegVersion",
                ffmpeg=BUNDLED_FFMPEG_VERSION,
                x264=BUNDLED_X264_VERSION,
                x265=BUNDLED_X265_VERSION,
            )
        )
        self._about_title.setText(f"{tr('app.name')} {APP_VERSION_TAG}")

    def apply_theme(self, theme: str) -> None:
        self.colors = palette(theme)
        self.about_text.setStyleSheet(f"color: {self.colors['text_dim']}; line-height: 150%;")
        self.check_btn.setIcon(svg_icon(ICONS["refresh"], self.colors["accent"], 15))
