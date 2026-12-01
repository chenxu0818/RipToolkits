"""Video re-encode page: job form, queue and live FFmpeg output."""

from __future__ import annotations

import os
import time
from pathlib import Path

from PySide6.QtCore import QItemSelectionModel, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPalette, QPainter, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QStyle,
    QStyleOptionViewItem,
    QStyledItemDelegate,
    QTabWidget,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ..core.encoder import (
    ARCHITECTURES,
    DEFAULT_OPTIONS,
    ENCODERS,
    MODES,
    PRESETS,
    TUNINGS,
    VARIANTS,
    EncodeJob,
    default_profile,
    avisynth_available,
    is_avisynth_script,
    is_vapoursynth_script,
    job_from_dict,
    probe_duration,
    probe_frames,
    probe_vspipe,
    profiles_for,
    suggested_output,
)
from ..i18n import i18n, tr
from ..runtime_log import log_runtime
from ..settings import load_queue as load_queue_data
from ..settings import save_queue as save_queue_data
from ..theme import ICONS, build_stylesheet, palette, svg_icon


class ProgressDelegate(QStyledItemDelegate):
    def __init__(self, colors: dict, parent=None):
        super().__init__(parent)
        self.colors = colors

    def paint(self, painter: QPainter, option, index) -> None:
        value = float(index.data(Qt.UserRole + 1) or 0.0)
        rect = option.rect.adjusted(10, (option.rect.height() - 18) // 2, -10, -(option.rect.height() - 18) // 2)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(self.colors["surface_alt"]))
        painter.drawRoundedRect(rect, 7, 7)
        if value > 0:
            fill = rect.adjusted(0, 0, -int(rect.width() * (100 - value) / 100), 0)
            painter.setBrush(QColor(self.colors["success"] if value >= 100 else self.colors["accent"]))
            painter.drawRoundedRect(fill, 7, 7)
        painter.setPen(QColor(self.colors["text"]))
        font = painter.font()
        font.setPointSizeF(font.pointSizeF() * 0.9)
        painter.setFont(font)
        painter.drawText(rect, Qt.AlignCenter, f"{value:.0f}%")
        painter.restore()


class PathDelegate(QStyledItemDelegate):
    """Elide long paths on the right so the drive/root stays visible."""

    def paint(self, painter: QPainter, option, index) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text
        opt.text = ""
        widget = opt.widget
        style = widget.style() if widget else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, widget)
        rect = opt.rect.adjusted(6, 0, -6, 0)
        role = QPalette.HighlightedText if opt.state & QStyle.State_Selected else QPalette.Text
        painter.save()
        painter.setPen(opt.palette.color(role))
        painter.drawText(
            rect,
            int(opt.displayAlignment),
            opt.fontMetrics.elidedText(text, Qt.ElideRight, max(1, rect.width())),
        )
        painter.restore()


class FileDropLineEdit(QLineEdit):
    """Input field that accepts a file dragged in from Explorer."""

    fileDropped = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event) -> None:
        urls = event.mimeData().urls()
        if urls and urls[0].isLocalFile():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        urls = event.mimeData().urls()
        if urls and urls[0].isLocalFile():
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:
        urls = event.mimeData().urls()
        if urls and urls[0].isLocalFile():
            path = urls[0].toLocalFile()
            if path:
                self.setText(path)
                self.fileDropped.emit(path)
                event.acceptProposedAction()
                return
        super().dropEvent(event)


class ReencodePage(QWidget):
    messageChanged = Signal(str, str)

    # ETA is sampled on its own timer (not per progress line) to keep the
    # estimate stable and avoid flooding the log with calculation noise.
    ETA_RECALC_SECONDS = 5
    COLUMNS = ["no", "source", "output", "status", "progress", "speed", "elapsed", "eta"]

    def __init__(self, settings, runner, theme: str, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.runner = runner
        self.colors = palette(theme)
        self._theme = theme
        self._label_keys: list[tuple[QLabel, str]] = []
        self._status_key: str | None = None
        self._status_kind = "info"
        self._next_id = 1
        self._selected_id: int | None = None
        self._job_rows: dict[int, int] = {}
        self._output_auto_generated = True
        self._saved_status: dict[int, str] = {}
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(400)
        self._save_timer.timeout.connect(self.persist_queue)
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._tick_elapsed)
        self._elapsed_timer.start()
        # ETA: sample progress every N seconds, smooth the rate with EMA.
        self._eta_samples: dict[int, tuple[float, float]] = {}
        self._eta_values: dict[int, float] = {}
        self._eta_timer = QTimer(self)
        self._eta_timer.setInterval(self.ETA_RECALC_SECONDS * 1000)
        self._eta_timer.timeout.connect(self._tick_eta)
        self._eta_timer.start()
        self.setAcceptDrops(True)
        self._build_ui()
        self._apply_templates()
        self._restore_queue()
        self._refresh_table()
        self._update_buttons()
        self.retranslate()

    # ---- UI construction -------------------------------------------------
    def _field(self, key: str, widget: QWidget) -> QWidget:
        wrapper = QWidget()
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        widget.setObjectName("formInput")
        widget.setMinimumWidth(0)
        widget.setSizePolicy(QSizePolicy.Ignored, widget.sizePolicy().verticalPolicy())
        label = QLabel(tr(key))
        label.setObjectName("fieldLabel")
        label.setMinimumWidth(0)
        layout.addWidget(label)
        layout.addWidget(widget)
        self._label_keys.append((label, key))
        return wrapper

    def _section(self, key: str, content: QWidget) -> QFrame:
        frame = QFrame()
        frame.setObjectName("formSection")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(6)
        label = QLabel(tr(key))
        label.setObjectName("sectionTitle")
        self._label_keys.append((label, key))
        layout.addWidget(label)
        layout.addWidget(content)
        return frame

    def _combo(self, key: str, values: list, current=None) -> QComboBox:
        combo = QComboBox()
        combo.setProperty("valuesKey", key)
        self._fill_combo(combo, values, current)
        return combo

    def _fill_combo(self, combo: QComboBox, values: list, current=None) -> None:
        previous = current if current is not None else combo.currentData()
        was_blocked = combo.blockSignals(True)
        combo.clear()
        for value in values:
            text = tr("common.none") if value == "<None>" else str(value)
            combo.addItem(text, value)
        if previous is not None:
            index = combo.findData(previous)
            if index >= 0:
                combo.setCurrentIndex(index)
        combo.blockSignals(was_blocked)

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(14, 4, 14, 14)
        root.setSpacing(12)
        root.addWidget(self._build_queue_panel())

        # The new-task form now lives in a dialog with the same layout as
        # the former inline panel; it is opened from the queue header.
        self.form_dialog = QDialog(self)
        self.form_dialog.setWindowTitle(tr("reencode.newTask"))
        self.form_dialog.setFixedSize(500, 720)
        dialog_layout = QHBoxLayout(self.form_dialog)
        dialog_layout.setContentsMargins(0, 0, 0, 0)
        dialog_layout.addWidget(self._build_form_panel())
        self.form_dialog.setStyleSheet(build_stylesheet(self._theme))

        self.runner.jobChanged.connect(self._on_job_changed)
        self.runner.jobChanged.connect(self._schedule_status_save)
        self.runner.queueChanged.connect(self._refresh_table)
        self.runner.queueChanged.connect(self._schedule_queue_save)
        self.runner.allFinished.connect(lambda: self.messageChanged.emit(tr("common.success"), "info"))

    def _build_form_panel(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(500)

        card = QFrame()
        card.setObjectName("formCard")
        card.setMaximumWidth(500)
        form = QVBoxLayout(card)
        form.setContentsMargins(12, 6, 12, 12)
        form.setSpacing(8)

        header = QLabel(tr("reencode.newTask"))
        header.setObjectName("sectionTitle")
        self._label_keys.append((header, "reencode.newTask"))
        form.addWidget(header)
        # Input / output ----------------------------------------------------
        io_widget = QWidget()
        io = QVBoxLayout(io_widget)
        io.setContentsMargins(0, 0, 0, 0)
        io.setSpacing(6)

        self.input_edit = FileDropLineEdit()
        self.input_edit.setObjectName("formInput")
        self.input_edit.setMinimumWidth(0)
        self.input_edit.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.input_edit.setPlaceholderText(tr("reencode.inputPlaceholder"))
        self.input_edit.fileDropped.connect(self._on_input_dropped)
        self.input_btn = QPushButton(tr("common.browse"))
        self.input_btn.setObjectName("formButton")
        self.input_btn.setFixedWidth(68)
        self.input_btn.clicked.connect(self._browse_input)
        io.addLayout(self._row(self.input_edit, self.input_btn))

        self.output_edit = QLineEdit()
        self.output_edit.setObjectName("formInput")
        self.output_edit.setMinimumWidth(0)
        self.output_edit.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.output_edit.setPlaceholderText(tr("reencode.outputPlaceholder"))
        self.output_edit.textEdited.connect(self._on_output_edited)
        self.output_btn = QPushButton(tr("common.browse"))
        self.output_btn.setObjectName("formButton")
        self.output_btn.setFixedWidth(68)
        self.output_btn.clicked.connect(self._browse_output)
        io.addLayout(self._row(self.output_edit, self.output_btn))
        form.addWidget(self._section("reencode.input", io_widget))

        # Template ----------------------------------------------------------
        template_widget = QWidget()
        template_layout = QVBoxLayout(template_widget)
        template_layout.setContentsMargins(0, 0, 0, 0)
        template_layout.setSpacing(6)
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(6)
        self.template_combo = QComboBox()
        self.template_combo.setObjectName("formInput")
        self.template_combo.currentIndexChanged.connect(lambda *_: self._apply_selected_template())
        actions.addWidget(self.template_combo, 1)
        self.save_as_template_btn = QPushButton(tr("common.saveAs"))
        self.save_as_template_btn.setObjectName("formButton")
        self.save_as_template_btn.clicked.connect(self._save_as_template)
        self.save_template_btn = QPushButton(tr("common.save"))
        self.save_template_btn.setObjectName("formButton")
        self.save_template_btn.clicked.connect(self._save_template)
        self.rename_template_btn = QPushButton(tr("common.rename"))
        self.rename_template_btn.setObjectName("formButton")
        self.rename_template_btn.clicked.connect(self._rename_template)
        self.delete_template_btn = QPushButton(tr("common.delete"))
        self.delete_template_btn.setObjectName("formButton")
        self.delete_template_btn.clicked.connect(self._delete_template)
        actions.addWidget(self.save_as_template_btn)
        actions.addWidget(self.save_template_btn)
        actions.addWidget(self.rename_template_btn)
        actions.addWidget(self.delete_template_btn)
        template_layout.addLayout(actions)
        form.addWidget(self._section("reencode.template", template_widget))

        # Encoder selection -------------------------------------------------
        encoder_widget = QWidget()
        encoder_grid = QGridLayout(encoder_widget)
        encoder_grid.setContentsMargins(0, 0, 0, 0)
        encoder_grid.setHorizontalSpacing(6)
        encoder_grid.setVerticalSpacing(6)
        self.encoder_combo = self._combo("encoder", list(ENCODERS), DEFAULT_OPTIONS["encoder"])
        self.encoder_combo.currentIndexChanged.connect(lambda *_: self._on_encoder_changed())
        self.arch_combo = self._combo("architecture", ARCHITECTURES, DEFAULT_OPTIONS["architecture"])
        self.variant_combo = self._combo("variant", VARIANTS, DEFAULT_OPTIONS["variant"])
        self.variant_combo.currentIndexChanged.connect(lambda *_: self._on_variant_changed())
        encoder_grid.addWidget(self._field("reencode.encoder", self.encoder_combo), 0, 0)
        encoder_grid.addWidget(self._field("reencode.architecture", self.arch_combo), 0, 1)
        encoder_grid.addWidget(self._field("reencode.variant", self.variant_combo), 0, 2)
        form.addWidget(self._section("reencode.encoder", encoder_widget))

        # Rate control ------------------------------------------------------
        rate_widget = QWidget()
        rate_grid = QGridLayout(rate_widget)
        rate_grid.setContentsMargins(0, 0, 0, 0)
        rate_grid.setHorizontalSpacing(6)
        rate_grid.setVerticalSpacing(6)
        self.mode_combo = self._combo("mode", MODES, DEFAULT_OPTIONS["mode"])
        self.crf_spin = QDoubleSpinBox()
        self.crf_spin.setRange(0.0, 51.0)
        self.crf_spin.setSingleStep(0.1)
        self.crf_spin.setDecimals(1)
        self.crf_spin.setValue(18.0)
        self.bitrate_spin = QSpinBox()
        self.bitrate_spin.setRange(1, 100000)
        self.bitrate_spin.setValue(DEFAULT_OPTIONS["bitrate"])
        self.rate_stack = QStackedWidget()
        self.rate_stack.addWidget(self._field("reencode.crf", self.crf_spin))
        self.rate_stack.addWidget(self._field("reencode.bitrate", self.bitrate_spin))
        self.mode_combo.currentIndexChanged.connect(lambda *_: self._update_rate_control())
        rate_grid.addWidget(self._field("reencode.mode", self.mode_combo), 0, 0)
        rate_grid.addWidget(self.rate_stack, 0, 1, 1, 2)
        rate_grid.setColumnStretch(0, 1)
        rate_grid.setColumnStretch(1, 1)
        rate_grid.setColumnStretch(2, 1)
        form.addWidget(self._section("reencode.rateControl", rate_widget))

        # Basic options -----------------------------------------------------
        basic_widget = QWidget()
        basic_grid = QGridLayout(basic_widget)
        basic_grid.setContentsMargins(0, 0, 0, 0)
        basic_grid.setHorizontalSpacing(6)
        basic_grid.setVerticalSpacing(6)
        self.preset_combo = self._combo("preset", PRESETS, DEFAULT_OPTIONS["preset"])
        self.tune_combo = self._combo("tune", TUNINGS, DEFAULT_OPTIONS["tune"])
        self.profile_combo = self._combo(
            "profile",
            profiles_for(DEFAULT_OPTIONS["encoder"], DEFAULT_OPTIONS["variant"]),
            DEFAULT_OPTIONS["profile"],
        )
        basic_grid.addWidget(self._field("reencode.preset", self.preset_combo), 0, 0)
        basic_grid.addWidget(self._field("reencode.tuning", self.tune_combo), 0, 1)
        basic_grid.addWidget(self._field("reencode.profile", self.profile_combo), 0, 2)
        form.addWidget(self._section("reencode.basic", basic_widget))

        # Advanced options --------------------------------------------------
        advanced_widget = QWidget()
        advanced_layout = QVBoxLayout(advanced_widget)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setSpacing(6)
        self.custom_edit = QLineEdit()
        self.custom_edit.setObjectName("formInput")
        self.custom_edit.setMinimumWidth(0)
        self.custom_edit.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.custom_edit.setPlaceholderText(tr("reencode.customParamsPlaceholder"))
        self.avs_edit = QLineEdit()
        self.avs_edit.setObjectName("formInput")
        self.avs_edit.setMinimumWidth(0)
        self.avs_edit.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.avs_edit.setPlaceholderText(tr("reencode.avs2yuvPlaceholder"))
        advanced_layout.addWidget(self._field("reencode.customParams", self.custom_edit))
        advanced_layout.addWidget(self._field("reencode.avs2yuv", self.avs_edit))
        form.addWidget(self._section("reencode.advanced", advanced_widget))

        # Actions -----------------------------------------------------------
        actions = QGridLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setHorizontalSpacing(8)
        self.immediate_check = QCheckBox(tr("reencode.startImmediately"))
        self.immediate_check.setChecked(True)
        self._label_keys.append((self.immediate_check, "reencode.startImmediately"))
        self.add_btn = QPushButton(tr("common.add"))
        self.add_btn.setObjectName("primary")
        self.add_btn.setIcon(svg_icon(ICONS["plus"], self.colors["accent_text"], 16))
        self.add_btn.clicked.connect(self._add_job)
        self.clear_btn = QPushButton(tr("common.clear"))
        self.clear_btn.setObjectName("formButton")
        self.clear_btn.clicked.connect(self._clear_form)
        self.add_btn.setFixedWidth(112)
        self.clear_btn.setFixedWidth(72)
        actions.setColumnStretch(0, 1)
        actions.setColumnStretch(1, 0)
        actions.setColumnStretch(2, 1)
        actions.addWidget(self.immediate_check, 0, 0, Qt.AlignLeft)
        actions.addWidget(self.add_btn, 0, 1, Qt.AlignHCenter)
        actions.addWidget(self.clear_btn, 0, 2, Qt.AlignRight)
        form.addLayout(actions)
        form.addStretch(1)

        scroll.setWidget(card)
        return scroll

    def _build_queue_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        top = QFrame()
        top.setObjectName("card")
        top_layout = QVBoxLayout(top)
        top_layout.setContentsMargins(16, 14, 16, 16)
        top_layout.setSpacing(10)

        header = QHBoxLayout()
        self.queue_title = QLabel(tr("reencode.queue"))
        self.queue_title.setObjectName("sectionTitle")
        self._label_keys.append((self.queue_title, "reencode.queue"))
        self.queue_hint = QLabel(tr("reencode.queueHint"))
        self.queue_hint.setObjectName("hint")
        self._label_keys.append((self.queue_hint, "reencode.queueHint"))
        self.new_task_btn = QPushButton(tr("reencode.newTask"))
        self.new_task_btn.setObjectName("primary")
        self.new_task_btn.setIcon(svg_icon(ICONS["plus"], self.colors["accent_text"], 16))
        self.new_task_btn.clicked.connect(self._open_new_task)
        header.addWidget(self.queue_title)
        header.addWidget(self.queue_hint)
        header.addStretch(1)
        header.addWidget(self.new_task_btn)
        header.addStretch(1)
        self._add_toolbar(header)
        top_layout.addLayout(header)

        self.table = QTableView()
        self.table.setModel(QStandardItemModel(0, len(self.COLUMNS)))
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(True)
        self.table.verticalHeader().hide()
        self.table.setColumnWidth(0, 36)
        self.table.setColumnWidth(3, 70)
        self.table.setColumnWidth(4, 100)
        self.table.setColumnWidth(5, 100)
        self.table.setColumnWidth(6, 100)
        self.table.setColumnWidth(7, 100)
        table_header = self.table.horizontalHeader()
        for column in (0, 3, 4, 5, 6, 7):
            table_header.setSectionResizeMode(column, QHeaderView.Fixed)
        table_header.setSectionResizeMode(1, QHeaderView.Stretch)
        table_header.setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.setItemDelegateForColumn(1, PathDelegate(self.table))
        self.table.setItemDelegateForColumn(2, PathDelegate(self.table))
        self.table.setItemDelegateForColumn(4, ProgressDelegate(self.colors, self))
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)
        top_layout.addWidget(self.table)

        bottom = QFrame()
        bottom.setObjectName("card")
        bottom_layout = QVBoxLayout(bottom)
        bottom_layout.setContentsMargins(16, 14, 16, 16)
        bottom_layout.setSpacing(8)
        self.details_title = QLabel(tr("reencode.details"))
        self.details_title.setObjectName("sectionTitle")
        self._label_keys.append((self.details_title, "reencode.details"))
        bottom_layout.addWidget(self.details_title)
        self.tabs = QTabWidget()
        self.command_edit = QPlainTextEdit()
        self.command_edit.setReadOnly(True)
        self.log_edit = QPlainTextEdit()
        self.log_edit.setReadOnly(True)
        self.tabs.addTab(self.command_edit, tr("reencode.tab.command"))
        self.tabs.addTab(self.log_edit, tr("reencode.tab.log"))
        bottom_layout.addWidget(self.tabs)

        divider = QFrame()
        divider.setObjectName("divider")
        divider.setFixedHeight(1)
        layout.addWidget(top, 1)
        layout.addWidget(divider, 0)
        layout.addWidget(bottom, 1)
        return panel

    def _add_toolbar(self, layout: QHBoxLayout) -> None:
        self.start_btn = QPushButton()
        self.start_btn.setObjectName("small")
        self.start_btn.setIcon(svg_icon(ICONS["play"], self.colors["success"], 15))
        self.start_btn.clicked.connect(self.runner.start_all)
        self.pause_btn = QPushButton()
        self.pause_btn.setObjectName("small")
        self.pause_btn.setIcon(svg_icon(ICONS["pause"], self.colors["warning"], 15))
        self.pause_btn.clicked.connect(self._toggle_pause)
        self.abort_btn = QPushButton()
        self.abort_btn.setObjectName("small"); self.abort_btn.setProperty("danger", True)
        self.abort_btn.setIcon(svg_icon(ICONS["stop"], self.colors["danger"], 15))
        self.abort_btn.clicked.connect(self._abort_selected)
        self.remove_btn = QPushButton()
        self.remove_btn.setObjectName("small"); self.remove_btn.setProperty("danger", True)
        self.remove_btn.setIcon(svg_icon(ICONS["trash"], self.colors["danger"], 15))
        self.remove_btn.clicked.connect(self._remove_selected)
        self._tool_buttons = [
            (self.start_btn, "common.start"),
            (self.pause_btn, "common.pause"),
            (self.abort_btn, "common.abort"),
            (self.remove_btn, "common.remove"),
        ]
        for button, _ in self._tool_buttons:
            layout.addWidget(button)

    @staticmethod
    def _format_duration_en(seconds: float) -> str:
        """English duration: 1h 23m 18s, omitting zero-leading units."""
        total = max(0, int(seconds))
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

    @staticmethod
    def _format_duration_zh(seconds: float) -> str:
        """Chinese duration: 1时 23分 48秒, omitting zero-leading units."""
        total = max(0, int(seconds))
        hours, remainder = divmod(total, 3600)
        minutes, secs = divmod(remainder, 60)
        parts = []
        if hours:
            parts.append(f"{hours}时")
        if minutes:
            parts.append(f"{minutes}分")
        if secs or not parts:
            parts.append(f"{secs}秒")
        return " ".join(parts)

    def _elapsed_text(self, job: EncodeJob) -> str:
        if not job.started_at or job.status == "queued":
            return "-"
        if i18n().language == "en":
            return self._format_duration_en(job.elapsed_seconds)
        return self._format_duration_zh(job.elapsed_seconds)

    def _eta_text(self, job: EncodeJob) -> str:
        if job.status != "running":
            return "-"
        seconds = self._eta_values.get(job.id)
        if seconds is None:
            return "-"
        if i18n().language == "en":
            return self._format_duration_en(seconds)
        return self._format_duration_zh(seconds)

    def _tick_eta(self) -> None:
        """Sample progress on a slow timer and derive an ETA with a smoothed rate.

        Runs purely in memory: no runtime/encoding log writes here, so a long
        job cannot inflate the log with per-sample calculation noise.
        """
        now = time.monotonic()
        model = self.table.model()
        for job in self.runner.jobs:
            if job.status != "running" or not job.started_at:
                self._eta_samples.pop(job.id, None)
                self._eta_values.pop(job.id, None)
                continue
            progress = job.progress
            previous = self._eta_samples.get(job.id)
            self._eta_samples[job.id] = (now, progress)
            if previous is None:
                continue
            prev_time, prev_progress = previous
            elapsed = now - prev_time
            gained = progress - prev_progress
            # Guard against timer jitter, pass transitions (progress may jump)
            # and stalls: only a steady advance yields a usable rate.
            if elapsed <= 0 or gained <= 0 or gained > 25:
                continue
            rate = gained / elapsed  # percent per second
            value = (100.0 - progress) / rate
            old = self._eta_values.get(job.id)
            # Exponential moving average keeps the number from bouncing.
            self._eta_values[job.id] = value if old is None else 0.6 * old + 0.4 * value
            row = self._job_rows.get(job.id)
            if row is not None:
                item = model.item(row, 7)
                if item is not None:
                    item.setText(self._eta_text(job))

    @staticmethod
    def _row(*widgets) -> QHBoxLayout:
        layout = QHBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        for widget in widgets:
            layout.addWidget(widget)
        return layout

    # ---- drag and drop ---------------------------------------------------
    def dragEnterEvent(self, event) -> None:
        urls = event.mimeData().urls()
        if urls and urls[0].isLocalFile():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        urls = event.mimeData().urls()
        if urls and urls[0].isLocalFile():
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:
        urls = event.mimeData().urls()
        if urls and urls[0].isLocalFile():
            path = urls[0].toLocalFile()
            if path:
                self._on_input_dropped(path)
                event.acceptProposedAction()
                return
        super().dropEvent(event)

    def _on_input_dropped(self, path: str) -> None:
        self.input_edit.setText(path)
        self.settings.last_input_dir = str(Path(path).parent)
        self.settings.sync()
        self._set_auto_output(path)
        log_runtime("input.dropped", path=path)

    def _on_output_edited(self) -> None:
        self._output_auto_generated = False

    def _set_auto_output(self, source: str) -> None:
        if not source or not self._output_auto_generated:
            return
        self.output_edit.setText(self._suggested_output(source))

    def _suggested_output(self, source: str) -> str:
        return suggested_output(
            source,
            self.settings.output_dir,
            self.encoder_combo.currentData(),
            self.variant_combo.currentData(),
        )

    # ---- queue persistence ----------------------------------------------
    def _restore_queue(self) -> None:
        restored = 0
        for data in load_queue_data():
            try:
                job = job_from_dict(data)
            except (TypeError, ValueError):
                continue
            if not job.id or not job.input or not job.output:
                continue
            if job.status in {"running", "paused"}:
                job.status = "queued"
                job.progress = 0.0
                job.speed = "-"
                job.started_at = 0.0
                job.finished_at = 0.0
                job.paused_seconds = 0.0
                job.paused_at = 0.0
                job.wall_elapsed = 0.0
            self.runner.jobs.append(job)
            self._next_id = max(self._next_id, job.id + 1)
            restored += 1
        if restored:
            log_runtime("queue.restored", jobs=restored)

    def persist_queue(self) -> None:
        """Write the current queue immediately (also called on close)."""
        self._save_timer.stop()
        save_queue_data([job.to_dict() for job in self.runner.jobs])
        self._saved_status = {job.id: job.status for job in self.runner.jobs}

    def _schedule_queue_save(self) -> None:
        self._save_timer.start()

    def _schedule_status_save(self, job: EncodeJob) -> None:
        if self._saved_status.get(job.id) != job.status:
            self._save_timer.start()

    def _tick_elapsed(self) -> None:
        model = self.table.model()
        for job in self.runner.jobs:
            row = self._job_rows.get(job.id)
            if row is None or job.status not in {"running", "paused"}:
                continue
            item = model.item(row, 6)
            if item is not None:
                item.setText(self._elapsed_text(job))

    # ---- form actions ----------------------------------------------------
    def _browse_input(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("reencode.input"),
            self.settings.last_input_dir,
            "Media files (*.mp4 *.mkv *.avi *.mov *.ts *.m2ts *.flv *.wmv *.m4v *.mpg *.mpeg *.vob *.avs *.py);;All files (*.*)",
        )
        if not path:
            return
        self.input_edit.setText(path)
        self.settings.last_input_dir = str(Path(path).parent)
        self.settings.sync()
        self._set_auto_output(path)

    def _browse_output(self) -> None:
        current = self.output_edit.text().strip()
        directory = self.settings.last_output_dir or (str(Path(current).parent) if current else "")
        path, _ = QFileDialog.getSaveFileName(
            self, tr("reencode.output"), directory or current,
            "H.264 stream (*.264);;HEVC stream (*.hevc);;All files (*.*)",
        )
        if not path:
            return
        self.output_edit.setText(path)
        self.settings.last_output_dir = str(Path(path).parent)
        self.settings.sync()

    def _gather_options(self) -> dict:
        return {
            "encoder": self.encoder_combo.currentData(),
            "architecture": self.arch_combo.currentData(),
            "variant": self.variant_combo.currentData(),
            "mode": self.mode_combo.currentData(),
            "crf": float(self.crf_spin.value()),
            "bitrate": int(self.bitrate_spin.value()),
            "preset": self.preset_combo.currentData(),
            "tune": self.tune_combo.currentData(),
            "profile": self.profile_combo.currentData(),
            "custom_params": self.custom_edit.text().strip(),
            "avs2yuv": self.avs_edit.text().strip(),
            "keep_tracks": False,
        }

    def _apply_options(self, options: dict) -> None:
        for combo, value in [
            (self.encoder_combo, options.get("encoder")),
            (self.arch_combo, options.get("architecture")),
            (self.variant_combo, options.get("variant")),
            (self.mode_combo, options.get("mode")),
            (self.preset_combo, options.get("preset")),
            (self.tune_combo, options.get("tune")),
        ]:
            index = combo.findData(value)
            if index >= 0:
                combo.setCurrentIndex(index)
        # Profile choices depend on the encoder + bit-depth pair, so rebuild
        # them before applying the saved profile value.
        self._refresh_profiles()
        index = self.profile_combo.findData(options.get("profile"))
        if index >= 0:
            self.profile_combo.setCurrentIndex(index)
        try:
            self.crf_spin.setValue(float(options.get("crf", 18.0)))
        except (TypeError, ValueError):
            pass
        try:
            self.bitrate_spin.setValue(int(options.get("bitrate", DEFAULT_OPTIONS["bitrate"])))
        except (TypeError, ValueError):
            pass
        self.custom_edit.setText(str(options.get("custom_params") or ""))
        self.avs_edit.setText(str(options.get("avs2yuv") or ""))
        self._update_rate_control()

    def _add_job(self) -> None:
        source = self.input_edit.text().strip()
        target = self.output_edit.text().strip()
        if not source:
            self._set_status_key("reencode.msg.noInput", "warning")
            return
        if not target:
            self._set_status_key("reencode.msg.noOutput", "warning")
            return
        if os.path.normcase(os.path.abspath(source)) == os.path.normcase(os.path.abspath(target)):
            self._set_status_key("reencode.msg.samePath", "warning")
            return

        options = self._gather_options()
        # Encoding always writes a bare elementary stream; no muxing step.
        self.output_edit.setText(target)
        job = EncodeJob(id=self._next_id, input=source, output=target, options=options)
        self._next_id += 1
        if is_vapoursynth_script(source):
            # vspipe evaluates the .vpy without decoding frames; ffprobe
            # cannot open script files at all.
            job.duration, job.total_frames = probe_vspipe(source, self.settings.vspipe)
        else:
            # AviSynth scripts need an explicit demuxer hint for ffprobe.
            demuxer = "avisynth" if is_avisynth_script(source) else ""
            job.duration = probe_duration(source, self.settings.ffprobe, demuxer)
            if "x265" in str(options.get("encoder", "")):
                # x265 reports frame counts, not a percentage; pre-count frames.
                job.total_frames = probe_frames(
                    source, self.settings.ffprobe, job.duration, demuxer
                )
        if job.duration <= 0:
            log_runtime("job.probe.failed", level="WARNING", id=job.id, source=source)
            self._set_status_key("reencode.msg.probeFailed", "warning")
        self.runner.enqueue(job, start=self.immediate_check.isChecked())
        if is_vapoursynth_script(source):
            if not (self.runner.vspipe and self.runner.x264 and self.runner.x265):
                self._set_status_key("reencode.msg.noVspipe", "error")
            else:
                self._set_status_key("reencode.msg.added", "success")
        elif is_avisynth_script(source):
            if not avisynth_available():
                self._set_status_key("reencode.msg.noAvisynth", "error")
            elif not (self.runner.ffmpeg and self.runner.x264 and self.runner.x265):
                self._set_status_key("reencode.msg.noExecutable", "error")
            else:
                self._set_status_key("reencode.msg.added", "success")
        elif not (self.runner.ffmpeg and self.runner.x264 and self.runner.x265):
            self._set_status_key("reencode.msg.noExecutable", "error")
        else:
            self._set_status_key("reencode.msg.added", "success")
        self.output_edit.setText(self._suggested_output(source))
        self._output_auto_generated = True
        if self.form_dialog.isVisible():
            self.form_dialog.accept()

    def _open_new_task(self) -> None:
        self._clear_form()
        self.form_dialog.setWindowTitle(tr("reencode.newTask"))
        self.form_dialog.exec()

    def _clear_form(self) -> None:
        self.input_edit.clear()
        self.output_edit.clear()
        self.custom_edit.clear()
        self.avs_edit.clear()
        self._output_auto_generated = True
        self._apply_options(dict(DEFAULT_OPTIONS))
        self._set_status("", "info")

    def _set_status(self, text: str, kind: str, key: str | None = None) -> None:
        self._status_key = key
        self._status_kind = kind
        if kind in {"success", "warning", "error"}:
            self.messageChanged.emit(text, kind)

    def _set_status_key(self, key: str, kind: str) -> None:
        self._set_status(tr(key), kind, key)

    def _prompt_text(self, title: str, label: str, default: str = "") -> tuple[str, bool]:
        dialog = QInputDialog(self)
        dialog.setWindowTitle(title)
        dialog.setLabelText(label)
        dialog.setTextValue(default)
        dialog.setOkButtonText(tr("common.ok"))
        dialog.setCancelButtonText(tr("common.cancel"))
        if dialog.exec() == QDialog.Accepted:
            return dialog.textValue(), True
        return "", False

    def _confirm(self, title: str, text: str) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setText(text)
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.button(QMessageBox.Yes).setText(tr("common.yes"))
        box.button(QMessageBox.No).setText(tr("common.no"))
        box.setDefaultButton(QMessageBox.No)
        return box.exec() == QMessageBox.Yes

    # ---- template actions ------------------------------------------------
    def _apply_templates(self) -> None:
        self._reload_templates()

    def _reload_templates(self, select_name: str | None = None, apply: bool = True) -> None:
        self.template_combo.blockSignals(True)
        self.template_combo.clear()
        for template in self.settings.templates():
            self.template_combo.addItem(str(template.get("name", "Template")), template)
        index = self.template_combo.findText(select_name) if select_name is not None else 0
        if index >= 0:
            self.template_combo.setCurrentIndex(index)
        self.template_combo.blockSignals(False)
        if apply:
            self._apply_selected_template()

    def _apply_selected_template(self) -> None:
        template = self.template_combo.currentData()
        if isinstance(template, dict):
            merged = dict(DEFAULT_OPTIONS)
            merged.update(template)
            self._apply_options(merged)

    def _save_as_template(self) -> None:
        """Create a new template from the current form options."""
        name, ok = self._prompt_text(tr("common.saveAs"), tr("reencode.templateName"))
        if not ok or not name.strip():
            return
        name = name.strip()
        templates = self.settings.templates()
        if any(str(item.get("name", "")) == name for item in templates):
            self._set_status_key("reencode.msg.templateExists", "warning")
            return
        template = {"name": name, **self._gather_options()}
        templates.append(template)
        self.settings.save_templates(templates)
        log_runtime("template.saved", name=name)
        self._reload_templates(select_name=name, apply=False)
        self._set_status_key("reencode.msg.templateSaved", "success")

    def _save_template(self) -> None:
        """Overwrite the currently selected template with the form options."""
        current = self.template_combo.currentData()
        if not isinstance(current, dict):
            self._set_status_key("reencode.msg.noTemplate", "warning")
            return
        name = str(current.get("name", ""))
        templates = self.settings.templates()
        for item in templates:
            if str(item.get("name", "")) == name:
                item.update(self._gather_options())
                break
        self.settings.save_templates(templates)
        log_runtime("template.updated", name=name)
        self._reload_templates(select_name=name, apply=False)
        self._set_status_key("reencode.msg.templateUpdated", "success")

    def _rename_template(self) -> None:
        current = self.template_combo.currentData()
        if not isinstance(current, dict):
            self._set_status_key("reencode.msg.noTemplate", "warning")
            return
        old_name = str(current.get("name", ""))
        name, ok = self._prompt_text(tr("common.rename"), tr("reencode.templateName"), old_name)
        if not ok or not name.strip():
            return
        new_name = name.strip()
        if new_name == old_name:
            return
        templates = self.settings.templates()
        if any(str(item.get("name", "")) == new_name for item in templates):
            self._set_status_key("reencode.msg.templateExists", "warning")
            return
        for item in templates:
            if str(item.get("name", "")) == old_name:
                item["name"] = new_name
                break
        self.settings.save_templates(templates)
        log_runtime("template.renamed", old_name=old_name, new_name=new_name)
        self._reload_templates(select_name=new_name, apply=False)
        self._set_status_key("reencode.msg.templateRenamed", "success")

    def _delete_template(self) -> None:
        template = self.template_combo.currentData()
        if not isinstance(template, dict):
            return
        name = str(template.get("name", ""))
        if not self._confirm(tr("common.delete"), tr("reencode.confirmDelete", name=name)):
            return
        templates = [t for t in self.settings.templates() if t.get("name") != name]
        self.settings.save_templates(templates)
        log_runtime("template.deleted", name=name)
        self._reload_templates()
        self._set_status_key("reencode.msg.templateDeleted", "success")

    # ---- encoder dependent options ---------------------------------------
    def _refresh_profiles(self, preserve: bool = True) -> None:
        """Rebuild profile options from the current encoder + bit depth."""
        encoder = self.encoder_combo.currentData()
        variant = self.variant_combo.currentData()
        values = profiles_for(encoder, variant)
        current = self.profile_combo.currentData() if preserve else None
        if current not in values:
            current = default_profile(encoder, variant)
        self._fill_combo(self.profile_combo, values, current)

    def _on_encoder_changed(self) -> None:
        encoder = self.encoder_combo.currentData()
        enc_key = "x265" if "265" in str(encoder) else "x264"
        # Default depth only: both encoders support 8-bit and 10-bit.
        default_variant = "10-bit" if enc_key == "x265" else "8-bit"
        index = self.variant_combo.findData(default_variant)
        if index >= 0:
            self.variant_combo.setCurrentIndex(index)
        self._refresh_profiles()
        self._set_auto_output(self.input_edit.text().strip())

    def _on_variant_changed(self) -> None:
        self._refresh_profiles()
        self._set_auto_output(self.input_edit.text().strip())

    def _update_rate_control(self) -> None:
        two_pass = self.mode_combo.currentData() == "2-Pass"
        self.rate_stack.setCurrentIndex(1 if two_pass else 0)

    # ---- queue / details -------------------------------------------------
    def _selected_job(self) -> EncodeJob | None:
        for job in self.runner.jobs:
            if job.id == self._selected_id:
                return job
        return None

    def _on_selection_changed(self) -> None:
        indexes = self.table.selectionModel().selectedRows()
        self._selected_id = None
        if indexes:
            for job_id, row in self._job_rows.items():
                if row == indexes[0].row():
                    self._selected_id = job_id
                    break
        self._show_details()
        self._update_buttons()

    def _show_details(self) -> None:
        job = self._selected_job()
        if job is None:
            self.command_edit.setPlaceholderText(tr("reencode.noSelection"))
            self.log_edit.setPlaceholderText(tr("reencode.noSelection"))
            self.command_edit.clear()
            self.log_edit.clear()
            return
        self.command_edit.setPlainText(job.command or tr("reencode.noSelection"))
        self.log_edit.setPlainText("\n".join(job.log))

    def _refresh_table(self) -> None:
        model = self.table.model()
        model.removeRows(0, model.rowCount())
        self._job_rows.clear()
        for row, job in enumerate(self.runner.jobs):
            self._job_rows[job.id] = row
            items = [QStandardItem() for _ in self.COLUMNS]
            items[0].setText(str(job.id))
            items[1].setText(job.input)
            items[2].setText(job.output)
            items[3].setText(self._status_text(job.status))
            items[3].setForeground(QColor(self._status_color(job.status)))
            items[4].setData(job.progress, Qt.UserRole + 1)
            items[5].setText(job.speed)
            items[6].setText(self._elapsed_text(job))
            items[7].setText(self._eta_text(job))
            for column in (0, 3, 4, 5, 6, 7):
                items[column].setTextAlignment(Qt.AlignCenter)
            for column in (1, 2):
                items[column].setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            for column, item in enumerate(items):
                if column == 1:
                    item.setToolTip(job.input)
                elif column == 2:
                    item.setToolTip(job.output)
                model.setItem(row, column, item)
        table_header = self.table.horizontalHeader()
        for column in (0, 3, 4, 5, 6, 7):
            table_header.setSectionResizeMode(column, QHeaderView.Fixed)
        table_header.setSectionResizeMode(1, QHeaderView.Stretch)
        table_header.setSectionResizeMode(2, QHeaderView.Stretch)
        if self._selected_id is not None:
            row = self._job_rows.get(self._selected_id)
            if row is not None:
                self.table.selectionModel().select(
                    model.index(row, 0),
                    QItemSelectionModel.Select | QItemSelectionModel.Rows,
                )
        self._update_buttons()
        self._show_details()

    def _status_text(self, status: str) -> str:
        return tr(f"reencode.status.{status}")

    def _status_color(self, status: str) -> str:
        return {
            "queued": self.colors["text_dim"],
            "running": self.colors["accent"],
            "paused": self.colors["warning"],
            "finished": self.colors["success"],
            "failed": self.colors["danger"],
            "aborted": self.colors["danger"],
        }.get(status, self.colors["text_dim"])

    def _on_job_changed(self, job: EncodeJob) -> None:
        row = self._job_rows.get(job.id)
        if row is not None:
            model = self.table.model()
            status_item = model.item(row, 3)
            status_item.setText(self._status_text(job.status))
            status_item.setForeground(QColor(self._status_color(job.status)))
            progress_item = model.item(row, 4)
            progress_item.setData(job.progress, Qt.UserRole + 1)
            model.item(row, 5).setText(job.speed)
            model.item(row, 6).setText(self._elapsed_text(job))
            model.item(row, 7).setText(self._eta_text(job))
        if job.id == self._selected_id:
            self._show_details()
        self._update_buttons()

    def _update_buttons(self) -> None:
        has_queued = any(job.status == "queued" for job in self.runner.jobs)
        current = self.runner.current
        self.start_btn.setEnabled(has_queued and current is None)
        self.pause_btn.setEnabled(current is not None)
        self.pause_btn.setToolTip(
            tr("common.resume") if current is not None and current.status == "paused" else tr("common.pause")
        )
        self.pause_btn.setIcon(
            svg_icon(
                ICONS["play"] if current is not None and current.status == "paused" else ICONS["pause"],
                self.colors["warning"] if current is not None and current.status == "paused" else self.colors["warning"],
                15,
            )
        )
        self.abort_btn.setEnabled(current is not None)
        self.remove_btn.setEnabled(self._selected_job() is not None)

    def _toggle_pause(self) -> None:
        job = self.runner.current
        if job is None:
            return
        if job.status == "running":
            self.runner.pause(job)
        elif job.status == "paused":
            self.runner.resume(job)

    def _abort_selected(self) -> None:
        job = self.runner.current
        if job is not None:
            self.runner.abort(job)
            self._set_status_key("reencode.msg.aborted", "warning")

    def _remove_selected(self) -> None:
        job = self._selected_job()
        if job is not None:
            self.runner.remove(job)
            self._selected_id = None

    # ---- i18n / theme ----------------------------------------------------
    def retranslate(self) -> None:
        for label, key in self._label_keys:
            label.setText(tr(key))
        self.input_edit.setPlaceholderText(tr("reencode.inputPlaceholder"))
        self.output_edit.setPlaceholderText(tr("reencode.outputPlaceholder"))
        self.custom_edit.setPlaceholderText(tr("reencode.customParamsPlaceholder"))
        self.avs_edit.setPlaceholderText(tr("reencode.avs2yuvPlaceholder"))
        self.input_btn.setText(tr("common.browse"))
        self.output_btn.setText(tr("common.browse"))
        self.save_as_template_btn.setText(tr("common.saveAs"))
        self.save_template_btn.setText(tr("common.save"))
        self.rename_template_btn.setText(tr("common.rename"))
        self.delete_template_btn.setText(tr("common.delete"))
        self.add_btn.setText(tr("common.add"))
        self.clear_btn.setText(tr("common.clear"))
        self.new_task_btn.setText(tr("reencode.newTask"))
        self.form_dialog.setWindowTitle(tr("reencode.newTask"))
        for button, key in self._tool_buttons:
            button.setToolTip(tr(key))
        for combo, key in [
            (self.encoder_combo, "encoder"),
            (self.arch_combo, "architecture"),
            (self.variant_combo, "variant"),
            (self.mode_combo, "mode"),
            (self.preset_combo, "preset"),
            (self.tune_combo, "tune"),
            (self.profile_combo, "profile"),
        ]:
            current = combo.currentData()
            if key == "encoder":
                values = list(ENCODERS)
            elif key == "architecture":
                values = ARCHITECTURES
            elif key == "variant":
                values = VARIANTS
            elif key == "mode":
                values = MODES
            elif key == "preset":
                values = PRESETS
            elif key == "tune":
                values = TUNINGS
            elif key == "profile":
                values = profiles_for(
                    self.encoder_combo.currentData(), self.variant_combo.currentData()
                )
            self._fill_combo(combo, values, current)
        self.tabs.setTabText(0, tr("reencode.tab.command"))
        self.tabs.setTabText(1, tr("reencode.tab.log"))
        model = self.table.model()
        headers = [tr(f"reencode.col.{name}") for name in self.COLUMNS]
        model.setHorizontalHeaderLabels(headers)
        for column in range(len(headers)):
            alignment = Qt.AlignCenter
            model.setHeaderData(column, Qt.Horizontal, alignment, Qt.TextAlignmentRole)
        self._refresh_table()

    def apply_theme(self, theme: str) -> None:
        self._theme = theme
        self.colors = palette(theme)
        self.table.setItemDelegateForColumn(4, ProgressDelegate(self.colors, self))
        self.add_btn.setIcon(svg_icon(ICONS["plus"], self.colors["accent_text"], 16))
        self.new_task_btn.setIcon(svg_icon(ICONS["plus"], self.colors["accent_text"], 16))
        self.form_dialog.setStyleSheet(build_stylesheet(theme))
        self._update_buttons()
        self._refresh_table()
