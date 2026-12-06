"""PT-GEN page: paste a Douban/IMDb link and generate a PT-style BBCode post.

Layout mirrors the other pages' visual language: an input card on top (link,
source selector, generate button) and a result card below with metadata on the
top-left and copy/clear controls on the top-right.
"""
from __future__ import annotations

import re
from pathlib import Path

from PySide6.QtCore import QThread, Signal, Qt
from PySide6.QtGui import QClipboard
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.ptgen import GenResult, PtsError, detect_source, generate
from ..i18n import i18n, tr
from ..runtime_log import log_runtime
from ..theme import ICONS, palette, svg_icon
from ..widgets import NoWheelComboBox


class _GenerateWorker(QThread):
    """Run the network fetch off the GUI thread."""

    done = Signal(object)
    failed = Signal(str)

    def __init__(self, link: str, source: str, parent=None):
        super().__init__(parent)
        self.link = link
        self.source = source

    def run(self) -> None:
        try:
            self.done.emit(generate(self.link, self.source))
        except PtsError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # never crash the UI on network errors
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class PtgenPage(QWidget):
    messageChanged = Signal(str, str)

    SOURCES = ["auto", "douban", "imdb"]

    def __init__(self, settings, theme: str, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.colors = palette(theme)
        self._theme = theme
        self._worker: _GenerateWorker | None = None
        self._result: GenResult | None = None
        self._label_keys: list[tuple[QLabel, str, dict]] = []
        self._button_keys: list[tuple[QPushButton, str]] = []
        self._build_ui()
        self.retranslate()

    # ---- helpers ----------------------------------------------------------
    def _section(self, title_key: str, content: QWidget) -> QFrame:
        frame = QFrame()
        frame.setObjectName("formSection")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(10)
        title = QLabel(tr(title_key))
        title.setObjectName("sectionTitle")
        self._label_keys.append((title, title_key, {}))
        layout.addWidget(title)
        layout.addWidget(content)
        return frame

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(26, 20, 26, 20)
        outer.setSpacing(14)

        # --- input card ----------------------------------------------------
        input_body = QWidget()
        form = QHBoxLayout(input_body)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(12)

        link_col = QVBoxLayout()
        link_col.setSpacing(4)
        link_label = QLabel(tr("ptgen.link"))
        link_label.setObjectName("fieldLabel")
        self._label_keys.append((link_label, "ptgen.link", {}))
        self.link_edit = QLineEdit()
        self.link_edit.setObjectName("formInput")
        self.link_edit.setPlaceholderText(tr("ptgen.linkPlaceholder"))
        self._label_keys.append((self.link_edit, "ptgen.linkPlaceholder", {"placeholder": True}))
        self.link_edit.returnPressed.connect(self._on_generate)
        self.link_edit.textChanged.connect(self._on_link_changed)
        link_col.addWidget(link_label)
        link_col.addWidget(self.link_edit)
        form.addLayout(link_col, 1)

        source_col = QVBoxLayout()
        source_col.setSpacing(4)
        source_label = QLabel(tr("ptgen.source"))
        source_label.setObjectName("fieldLabel")
        self._label_keys.append((source_label, "ptgen.source", {}))
        self.source_combo = NoWheelComboBox()
        self.source_combo.setObjectName("formInput")
        self.source_combo.setFixedWidth(150)
        for key in self.SOURCES:
            self.source_combo.addItem(tr(f"ptgen.source.{key}"), key)
        source_col.addWidget(source_label)
        source_col.addWidget(self.source_combo)
        form.addLayout(source_col)

        self.generate_btn = QPushButton()
        self.generate_btn.setObjectName("primary")
        self.generate_btn.setFixedWidth(128)
        self.generate_btn.setIcon(svg_icon(ICONS["spark"], self.colors["accent_text"], 16))
        self.generate_btn.clicked.connect(self._on_generate)
        self._button_keys.append((self.generate_btn, "ptgen.generate"))
        form.addWidget(self.generate_btn)

        outer.addWidget(self._section("ptgen.inputTitle", input_body))

        # --- result card ---------------------------------------------------
        result_body = QWidget()
        result_layout = QVBoxLayout(result_body)
        result_layout.setContentsMargins(0, 0, 0, 0)
        result_layout.setSpacing(8)

        header = QHBoxLayout()
        header.setSpacing(10)
        self.meta_label = QLabel(tr("ptgen.metaEmpty"))
        self.meta_label.setObjectName("logoSub")
        header.addWidget(self.meta_label, 1)

        self.copy_btn = QPushButton()
        self.copy_btn.setObjectName("small")
        self.copy_btn.setFixedWidth(88)
        self.copy_btn.setIcon(svg_icon(ICONS["file"], self.colors["text"], 14))
        self.copy_btn.clicked.connect(self._on_copy)
        self._button_keys.append((self.copy_btn, "ptgen.copy"))
        header.addWidget(self.copy_btn)

        self.clear_btn = QPushButton()
        self.clear_btn.setObjectName("small")
        self.clear_btn.setFixedWidth(88)
        self.clear_btn.setIcon(svg_icon(ICONS["trash"], self.colors["text"], 14))
        self.clear_btn.clicked.connect(self._on_clear)
        self._button_keys.append((self.clear_btn, "ptgen.clear"))
        header.addWidget(self.clear_btn)
        result_layout.addLayout(header)

        self.result_edit = QPlainTextEdit()
        self.result_edit.setObjectName("formInput")
        self.result_edit.setReadOnly(True)
        # Wrap long lines instead of showing a horizontal scrollbar; the
        # vertical scrollbar stays so long posts remain readable.
        self.result_edit.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.result_edit.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        result_layout.addWidget(self.result_edit, 1)

        outer.addWidget(self._section("ptgen.resultTitle", result_body), 1)

    # ---- behaviour --------------------------------------------------------
    def _on_link_changed(self, text: str) -> None:
        """Auto-detect the source type and mirror it in the dropdown."""
        source = detect_source(text)
        # Detection success selects the detected source; failure falls back to
        # the Auto option. Keep the dropdown in sync with the pasted link.
        target = source.kind or "auto"
        index = self.source_combo.findData(target)
        if index >= 0 and self.source_combo.currentIndex() != index:
            self.source_combo.blockSignals(True)
            self.source_combo.setCurrentIndex(index)
            self.source_combo.blockSignals(False)
        if source.kind:
            self._update_meta_hint(source)
        elif self._result is None:
            self.meta_label.setText(tr("ptgen.metaEmpty"))

    def _update_meta_hint(self, source) -> None:
        if not source.kind:
            return
        name = tr(f"ptgen.source.{source.kind}")
        self.meta_label.setText(tr("ptgen.metaDetected", source=name, id=source.media_id))

    def _on_generate(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        link = self.link_edit.text().strip()
        if not link:
            self.messageChanged.emit(tr("ptgen.needLink"), "warning")
            return
        forced = self.source_combo.currentData()
        # Auto mode: let the core detect, don't force a wrong type.
        if forced == "auto":
            forced = ""
        # Clear the previous result as soon as a new generation starts so a
        # failed fetch can never leave stale text that looks current.
        self._result = None
        self.result_edit.clear()
        self.generate_btn.setEnabled(False)
        self.meta_label.setText(tr("ptgen.generating"))
        self.messageChanged.emit(tr("ptgen.generating"), "info")
        log_runtime("ptgen.generate", source=self.source_combo.currentData() or "auto")
        self._worker = _GenerateWorker(link, forced, self)
        self._worker.done.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()

    def _on_done(self, result: GenResult) -> None:
        self._result = result
        self.result_edit.setPlainText(result.text)
        self._refresh_meta()
        self.generate_btn.setEnabled(True)
        self.messageChanged.emit(tr("ptgen.done"), "success")
        log_runtime("ptgen.done", source=result.source, media_id=result.media_id,
                    chars=len(result.text), lines=len(result.text.splitlines()))

    def _on_failed(self, message: str) -> None:
        self.generate_btn.setEnabled(True)
        self.meta_label.setText(tr("ptgen.metaEmpty"))
        self.messageChanged.emit(tr("ptgen.failed", error=message), "error")
        log_runtime("ptgen.failed", level="ERROR", detail=message)

    def _refresh_meta(self) -> None:
        if self._result is None:
            self.meta_label.setText(tr("ptgen.metaEmpty"))
            return
        r = self._result
        self.meta_label.setText(tr(
            "ptgen.meta",
            source=tr(f"ptgen.source.{r.source}"),
            id=r.media_id,
            chars=len(r.text),
            lines=len(r.text.splitlines()),
        ))

    def _on_copy(self) -> None:
        text = self.result_edit.toPlainText()
        if not text:
            self.messageChanged.emit(tr("ptgen.nothingToCopy"), "warning")
            return
        clipboard = QApplication.clipboard()
        clipboard.setText(text, QClipboard.Clipboard)
        self.messageChanged.emit(tr("ptgen.copied"), "success")

    def _on_clear(self) -> None:
        self.result_edit.clear()
        self._result = None
        self.meta_label.setText(tr("ptgen.metaEmpty"))
        self.link_edit.clear()
        self.source_combo.blockSignals(True)
        self.source_combo.setCurrentIndex(0)
        self.source_combo.setItemText(0, tr("ptgen.source.auto"))
        self.source_combo.blockSignals(False)

    # ---- theme / i18n -----------------------------------------------------
    def apply_theme(self, theme: str) -> None:
        self.colors = palette(theme)
        self._theme = theme
        self.generate_btn.setIcon(svg_icon(ICONS["spark"], self.colors["accent_text"], 16))
        self.copy_btn.setIcon(svg_icon(ICONS["file"], self.colors["text"], 14))
        self.clear_btn.setIcon(svg_icon(ICONS["trash"], self.colors["text"], 14))

    def retranslate(self) -> None:
        for label, key, opts in self._label_keys:
            if opts.get("placeholder"):
                label.setPlaceholderText(tr(key))
            else:
                label.setText(tr(key))
        for button, key in self._button_keys:
            button.setText(tr(key))
        # Rebuild source dropdown labels while preserving selection.
        current = self.source_combo.currentData()
        self.source_combo.blockSignals(True)
        self.source_combo.clear()
        for key in self.SOURCES:
            self.source_combo.addItem(tr(f"ptgen.source.{key}"), key)
        if current:
            index = self.source_combo.findData(current)
            if index >= 0:
                self.source_combo.setCurrentIndex(index)
        self.source_combo.blockSignals(False)
        self._refresh_meta()
