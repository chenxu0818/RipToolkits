"""Video demux page: track selection, job queue and live stream-copy output.

The page mirrors the re-encode page layout: a queue table with details, plus a
modal dialog holding the new-task form, so both modules share one UI language.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from PySide6.QtCore import QItemSelectionModel, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QApplication,
    QScrollArea,
    QStyle,
    QStyleOptionViewItem,
    QStyledItemDelegate,
    QTabWidget,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ..core.demux import (
    DemuxJob,
    PlaylistInfo,
    Track,
    discover_playlists,
    load_queue,
    safe_stem,
    save_queue,
)
from ..core.demux_runner import DemuxRunner
from ..core.probe_worker import ProbeWorker
from ..i18n import i18n, tr
from ..runtime_log import log_runtime
from ..settings import demux_queue_file, normalise_path  # PATH CONVENTION
from ..theme import ICONS, build_stylesheet, palette, svg_icon
from ..widgets import FileDropLineEdit, NoWheelComboBox, WheelForwardingTableView, show_warning


class ProgressDelegate(QStyledItemDelegate):
    """Rounded progress bar reused visually from the encode queue."""

    def __init__(self, colors: dict, parent=None):
        super().__init__(parent)
        self.colors = colors

    def paint(self, painter, option, index) -> None:
        from PySide6.QtGui import QPainter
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

    def paint(self, painter, option, index) -> None:
        from PySide6.QtGui import QPalette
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
        painter.drawText(rect, int(opt.displayAlignment),
                         opt.fontMetrics.elidedText(text, Qt.ElideRight, max(1, rect.width())))
        painter.restore()


class DemuxPage(QWidget):
    messageChanged = Signal(str, str)

    COLUMNS = ["no", "source", "output", "tracks", "status", "progress", "elapsed"]

    def __init__(self, settings, theme: str, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.runner = DemuxRunner(settings.ffmpeg, self)
        self.colors = palette(theme)
        self._theme = theme
        self._label_keys: list[tuple[QLabel, str]] = []
        self._check_keys: list[tuple[QCheckBox, str]] = []
        self._status_key: str | None = None
        self._status_kind = "info"
        self._next_id = 1
        self._selected_id: int | None = None
        self._job_rows: dict[int, int] = {}
        self._tracks: list[Track] = []
        self._filling_tracks = False
        # Chapter export is controlled solely by the chapter row's "Use" cell
        # in the track table; the options panel no longer duplicates it.
        self._export_chapters = True
        self._chapters: list = []
        self._duration = 0.0
        self._output_auto_generated = True
        self._probe_error = ""
        self._probe_status_key = ""
        self._probe_status_args: dict = {}
        self._playlists: list[PlaylistInfo] = []
        self._resolved_input = ""
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(400)
        self._save_timer.timeout.connect(self.persist_queue)
        self._probe_timer = QTimer(self)
        self._probe_timer.setSingleShot(True)
        self._probe_timer.setInterval(350)
        self._probe_timer.timeout.connect(self._probe_tracks)
        # FFprobe runs off the GUI thread; a generation counter discards the
        # answer of a superseded probe when the user edits the input quickly.
        self._probe_worker: ProbeWorker | None = None
        self._probe_gen = 0
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._tick_elapsed)
        self._elapsed_timer.start()
        self.setAcceptDrops(True)
        self._build_ui()
        self._restore_queue()
        self._refresh_table()
        self._update_buttons()
        self.retranslate()

    # ---- helpers ----------------------------------------------------------
    def _field(self, key: str, widget: QWidget) -> QWidget:
        wrapper = QWidget()
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        widget.setObjectName("formInput")
        label = QLabel(tr(key))
        label.setObjectName("fieldLabel")
        self._label_keys.append((label, key))
        layout.addWidget(label)
        layout.addWidget(widget)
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

    def _row(self, *widgets) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        for widget in widgets:
            row.addWidget(widget)
        return row

    # ---- UI ---------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(14, 4, 14, 14)
        root.setSpacing(12)
        root.addWidget(self._build_queue_panel())

        self.form_dialog = QDialog(self)
        self.form_dialog.setWindowTitle(tr("demux.newTask"))
        self.form_dialog.setFixedSize(560, 720)
        dialog_layout = QHBoxLayout(self.form_dialog)
        dialog_layout.setContentsMargins(0, 0, 0, 0)
        dialog_layout.addWidget(self._build_form_panel())
        self.form_dialog.setStyleSheet(build_stylesheet(self._theme))

        self.runner.jobChanged.connect(self._on_job_changed)
        self.runner.queueChanged.connect(self._refresh_table)
        self.runner.queueChanged.connect(self._schedule_queue_save)
        self.runner.messageChanged.connect(self.messageChanged)
        self.runner.allFinished.connect(lambda: self.messageChanged.emit(tr("common.success"), "info"))

    def _build_form_panel(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(560)

        card = QFrame()
        card.setObjectName("formCard")
        card.setMaximumWidth(560)
        form = QVBoxLayout(card)
        form.setContentsMargins(12, 6, 12, 12)
        form.setSpacing(8)

        header = QLabel(tr("demux.newTask"))
        header.setObjectName("sectionTitle")
        self._label_keys.append((header, "demux.newTask"))
        form.addWidget(header)

        # Input / output ----------------------------------------------------
        io_widget = QWidget()
        io = QVBoxLayout(io_widget)
        io.setContentsMargins(0, 0, 0, 0)
        io.setSpacing(6)
        self.input_edit = FileDropLineEdit()
        self.input_edit.setObjectName("formInput")
        self.input_edit.setPlaceholderText(tr("demux.inputPlaceholder"))
        self.input_edit.fileDropped.connect(self._on_input_dropped)
        self.input_edit.textChanged.connect(self._on_input_changed)
        self.input_btn = QPushButton(tr("common.browse"))
        self.input_btn.setObjectName("formButton")
        self.input_btn.setFixedWidth(68)
        self.input_btn.clicked.connect(self._browse_input)
        self.dir_btn = QPushButton(tr("common.directory"))
        self.dir_btn.setObjectName("formButton")
        self.dir_btn.setFixedWidth(68)
        self.dir_btn.clicked.connect(self._browse_directory)
        io.addLayout(self._row(self.input_edit, self.input_btn, self.dir_btn))

        self.playlist_widget = QWidget()
        playlist_layout = QHBoxLayout(self.playlist_widget)
        playlist_layout.setContentsMargins(0, 0, 0, 0)
        playlist_layout.setSpacing(6)
        self.playlist_label = QLabel(tr("demux.playlist"))
        self._label_keys.append((self.playlist_label, "demux.playlist"))
        self.playlist_combo = NoWheelComboBox()
        self.playlist_combo.setObjectName("formInput")
        self.playlist_combo.setFixedHeight(28)
        self.playlist_combo.currentIndexChanged.connect(self._on_playlist_changed)
        playlist_layout.addWidget(self.playlist_label)
        playlist_layout.addWidget(self.playlist_combo, 1)
        self.playlist_widget.hide()
        io.addWidget(self.playlist_widget)

        self.output_edit = QLineEdit()
        self.output_edit.setObjectName("formInput")
        self.output_edit.setPlaceholderText(tr("demux.outputPlaceholder"))
        self.output_edit.textEdited.connect(self._on_output_edited)
        self.output_btn = QPushButton(tr("common.browse"))
        self.output_btn.setObjectName("formButton")
        self.output_btn.setFixedWidth(68)
        self.output_btn.clicked.connect(self._browse_output)
        io.addLayout(self._row(self.output_edit, self.output_btn))
        form.addWidget(self._section("demux.input", io_widget))

        self.probe_status = QLabel()
        self.probe_status.setObjectName("hint")
        self.probe_status.setWordWrap(True)
        form.addWidget(self.probe_status)

        # Track table -------------------------------------------------------
        self.track_table = QTableView()
        self.track_table.setModel(QStandardItemModel(0, 6))
        self.track_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.track_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.track_table.setAlternatingRowColors(True)
        self.track_table.setShowGrid(True)
        self.track_table.verticalHeader().hide()
        self.track_table.setColumnWidth(0, 40)
        self.track_table.setColumnWidth(1, 70)
        self.track_table.setColumnWidth(2, 70)
        self.track_table.setColumnWidth(3, 200)
        self.track_table.setColumnWidth(4, 60)
        self.track_table.setColumnWidth(5, 70)
        track_header = self.track_table.horizontalHeader()
        track_header.setSectionResizeMode(3, QHeaderView.Stretch)
        self.track_table.setMinimumHeight(220)
        self.track_table.model().itemChanged.connect(self._on_track_item_changed)
        form.addWidget(self._section("demux.tracks", self.track_table))

        # Options -----------------------------------------------------------
        options = QWidget()
        opt_layout = QVBoxLayout(options)
        opt_layout.setContentsMargins(0, 0, 0, 0)
        opt_layout.setSpacing(6)
        self.forced_check = QCheckBox(tr("demux.forcedOnly"))
        self._check_keys.append((self.forced_check, "demux.forcedOnly"))
        self.split_check = QCheckBox(tr("demux.splitTruehd"))
        self._check_keys.append((self.split_check, "demux.splitTruehd"))
        opt_layout.addWidget(self.forced_check)
        opt_layout.addWidget(self.split_check)
        form.addWidget(self._section("demux.options", options))

        # Actions -----------------------------------------------------------
        actions = QGridLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setHorizontalSpacing(8)
        self.add_btn = QPushButton(tr("common.add"))
        self.add_btn.setObjectName("primary")
        self.add_btn.setIcon(svg_icon(ICONS["plus"], self.colors["accent_text"], 16))
        self.add_btn.setFixedWidth(112)
        self.add_btn.clicked.connect(self._add_job)
        self.close_btn = QPushButton(tr("common.close"))
        self.close_btn.setObjectName("formButton")
        self.close_btn.setFixedWidth(72)
        self.close_btn.clicked.connect(self.form_dialog.reject)
        actions.setColumnStretch(0, 1)
        actions.setColumnStretch(1, 0)
        actions.setColumnStretch(2, 1)
        actions.addWidget(self.add_btn, 0, 1, Qt.AlignHCenter)
        actions.addWidget(self.close_btn, 0, 2, Qt.AlignRight)
        form.addLayout(actions)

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
        self.queue_title = QLabel(tr("demux.queue"))
        self.queue_title.setObjectName("sectionTitle")
        self._label_keys.append((self.queue_title, "demux.queue"))
        self.queue_hint = QLabel(tr("demux.queueHint"))
        self.queue_hint.setObjectName("hint")
        self._label_keys.append((self.queue_hint, "demux.queueHint"))
        self.new_task_btn = QPushButton(tr("demux.newTask"))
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

        self.table = WheelForwardingTableView()
        self.table.setModel(QStandardItemModel(0, len(self.COLUMNS)))
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(True)
        self.table.verticalHeader().hide()
        self.table.setColumnWidth(0, 36)
        self.table.setColumnWidth(3, 90)
        self.table.setColumnWidth(4, 70)
        self.table.setColumnWidth(5, 100)
        self.table.setColumnWidth(6, 100)
        table_header = self.table.horizontalHeader()
        for column in (0, 3, 4, 5, 6):
            table_header.setSectionResizeMode(column, QHeaderView.Fixed)
        table_header.setSectionResizeMode(1, QHeaderView.Stretch)
        table_header.setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.setItemDelegateForColumn(1, PathDelegate(self.table))
        self.table.setItemDelegateForColumn(2, PathDelegate(self.table))
        self.table.setItemDelegateForColumn(5, ProgressDelegate(self.colors, self))
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)
        top_layout.addWidget(self.table)

        bottom = QFrame()
        bottom.setObjectName("card")
        bottom_layout = QVBoxLayout(bottom)
        bottom_layout.setContentsMargins(16, 14, 16, 16)
        bottom_layout.setSpacing(8)
        self.details_title = QLabel(tr("demux.details"))
        self.details_title.setObjectName("sectionTitle")
        self._label_keys.append((self.details_title, "demux.details"))
        bottom_layout.addWidget(self.details_title)
        self.tabs = QTabWidget()
        self.command_edit = QPlainTextEdit()
        self.command_edit.setReadOnly(True)
        self.log_edit = QPlainTextEdit()
        self.log_edit.setReadOnly(True)
        self.tabs.addTab(self.command_edit, tr("demux.tab.command"))
        self.tabs.addTab(self.log_edit, tr("demux.tab.log"))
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
        self.start_btn.clicked.connect(self._on_start_clicked)
        self.pause_btn = QPushButton()
        self.pause_btn.setObjectName("small")
        self.pause_btn.setIcon(svg_icon(ICONS["pause"], self.colors["warning"], 15))
        self.pause_btn.clicked.connect(self._on_pause_clicked)
        self.abort_btn = QPushButton()
        self.abort_btn.setObjectName("small")
        self.abort_btn.setProperty("danger", True)
        self.abort_btn.setIcon(svg_icon(ICONS["stop"], self.colors["danger"], 15))
        self.abort_btn.clicked.connect(self._abort_selected)
        self.remove_btn = QPushButton()
        self.remove_btn.setObjectName("small")
        self.remove_btn.setProperty("danger", True)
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

    # ---- form interactions ------------------------------------------------
    def dragEnterEvent(self, event) -> None:
        urls = event.mimeData().urls()
        if urls and urls[0].isLocalFile():
            event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:
        urls = event.mimeData().urls()
        if urls and urls[0].isLocalFile():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        urls = event.mimeData().urls()
        if urls and urls[0].isLocalFile():
            path = normalise_path(urls[0].toLocalFile())
            if path:
                self.input_edit.setText(path)
                event.acceptProposedAction()

    def _on_input_dropped(self, path: str) -> None:
        self.input_edit.setText(normalise_path(path))

    def _on_input_changed(self) -> None:
        self._discover_source()
        self._probe_timer.start()

    def _discover_source(self) -> None:
        """Populate the playlist selector for disc folders and BDMV files."""
        path = self.input_edit.text().strip()
        self._playlists = []
        self._resolved_input = ""
        self.playlist_widget.hide()
        self.playlist_combo.blockSignals(True)
        self.playlist_combo.clear()
        self.playlist_combo.blockSignals(False)
        if not path:
            return
        suffix = Path(path).suffix.lower()
        if os.path.isdir(path) or suffix in (".bdmv", ".mpls", ".mpl"):
            self._playlists = discover_playlists(path)
            if self._playlists:
                self._refresh_playlist_combo()
                self.playlist_widget.show()

    def _refresh_playlist_combo(self) -> None:
        current = self.playlist_combo.currentIndex()
        self.playlist_combo.blockSignals(True)
        self.playlist_combo.clear()
        for info in self._playlists:
            total = max(0, int(info.duration))
            hours, rem = divmod(total, 3600)
            minutes, seconds = divmod(rem, 60)
            if hours:
                duration = f"{hours}h {minutes:02d}m"
            else:
                duration = f"{minutes}m {seconds:02d}s"
            self.playlist_combo.addItem(tr("demux.playlistItem").format(
                name=info.name, duration=duration, size=f"{info.size / 1024 ** 3:.2f}"))
        self.playlist_combo.setCurrentIndex(current if 0 <= current < self.playlist_combo.count() else 0)
        self.playlist_combo.blockSignals(False)

    def _on_playlist_changed(self) -> None:
        self._resolved_input = ""
        self._probe_timer.start()

    def _on_output_edited(self) -> None:
        self._output_auto_generated = False

    def _browse_input(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, tr("demux.input"), self.settings.last_input_dir or self.settings.output_dir,
            tr("demux.fileFilter"),
        )
        if path:
            path = normalise_path(path)
            self.input_edit.setText(path)
            self.settings.last_input_dir = str(Path(path).parent)
            self.settings.sync()

    def _browse_directory(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, tr("common.directory"), self.settings.last_input_dir or self.settings.output_dir,
        )
        if path:
            path = normalise_path(path)
            self.input_edit.setText(path)
            self.settings.last_input_dir = path
            self.settings.sync()

    def _browse_output(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, tr("demux.output"), self.settings.last_output_dir or self.settings.output_dir,
        )
        if path:
            path = normalise_path(path)
            self.output_edit.setText(path)
            self.settings.last_output_dir = path
            self.settings.sync()
            self._output_auto_generated = False

    def _probe_tracks(self) -> None:
        path = normalise_path(self.input_edit.text().strip())
        if self.input_edit.text().strip() and self.input_edit.text() != path:
            self.input_edit.blockSignals(True)
            self.input_edit.setText(path)
            self.input_edit.blockSignals(False)
        self._tracks = []
        self._chapters = []
        self._duration = 0.0
        self._probe_error = ""
        self._resolved_input = ""
        model = self.track_table.model()
        model.removeRows(0, model.rowCount())
        if not path or not (os.path.isfile(path) or os.path.isdir(path)):
            self._set_probe_status()
            return
        playlist_path = ""
        if 0 <= self.playlist_combo.currentIndex() < len(self._playlists):
            playlist_path = self._playlists[self.playlist_combo.currentIndex()].path
        # Bump the generation so any in-flight probe is ignored when it returns.
        self._probe_gen += 1
        generation = self._probe_gen
        self._set_probe_status("demux.probing")
        worker = ProbeWorker(generation, path, self.settings.ffprobe, playlist_path, self)
        worker.result.connect(self._on_probe_result)
        worker.finished.connect(worker.deleteLater)
        self._probe_worker = worker
        worker.start()

    def _on_probe_result(self, generation, tracks, chapters, duration, error, resolved) -> None:
        if generation != self._probe_gen:
            return  # a newer probe has superseded this result
        self._probe_worker = None
        self._resolved_input = resolved
        self._probe_error = error
        if error:
            self._set_probe_status("demux.probeFailed", error=error)
            return
        self._tracks = tracks
        # New demux tasks start with every detected stream selected; users can
        # still uncheck the ones they do not want before adding the job.
        for track in self._tracks:
            track.selected = True
        self._chapters = chapters
        self._duration = duration
        self._set_probe_status(
            "demux.probeOk",
            video=sum(1 for t in tracks if t.kind == "video" and not t.attached_pic),
            audio=sum(1 for t in tracks if t.kind == "audio"),
            subtitle=sum(1 for t in tracks if t.kind == "subtitle"),
            chapters=len(chapters),
        )
        self._fill_track_table()
        if self._output_auto_generated:
            self.output_edit.setText(self.settings.output_dir)

    def _set_probe_status(self, key: str = "", **args) -> None:
        """Keep the probe hint localised without re-running FFprobe."""
        self._probe_status_key = key
        self._probe_status_args = args
        self.probe_status.setText(tr(key).format(**args) if key else "")

    def _fill_track_table(self) -> None:
        """Populate the track table from ``_tracks`` using the active language."""
        model = self.track_table.model()
        self._filling_tracks = True
        model.removeRows(0, model.rowCount())
        for row, track in enumerate(self._tracks):
            values = [
                str(row + 1),
                tr("demux.kind.cover" if track.attached_pic
                   else f"demux.kind.{track.kind}"),
                track.pid or "-",
                track.label,
                tr("common.yes") if track.forced else "-",
                tr("demux.select") if track.selected else "",
            ]
            items = [QStandardItem(value) for value in values]
            check = items[5]
            check.setCheckable(True)
            check.setCheckState(Qt.Checked if track.selected else Qt.Unchecked)
            items[0].setTextAlignment(Qt.AlignCenter)
            for column, item in enumerate(items):
                model.setItem(row, column, item)
        # Chapters are shown as a pseudo-track row so what was detected is
        # visible in the list. Its "Use" checkbox is the single control for
        # chapter export (no duplicate option in the Options panel).
        if self._chapters:
            row = len(self._tracks)
            values = [
                str(row + 1),
                tr("demux.kind.chapter"),
                "-",
                tr("demux.chapterDesc").format(count=len(self._chapters)),
                "-",
                tr("demux.select") if self._export_chapters else "",
            ]
            items = [QStandardItem(value) for value in values]
            check = items[5]
            check.setCheckable(True)
            check.setCheckState(Qt.Checked if self._export_chapters else Qt.Unchecked)
            items[0].setTextAlignment(Qt.AlignCenter)
            for column, item in enumerate(items):
                model.setItem(row, column, item)
        model.setHorizontalHeaderLabels([tr(f"demux.track.{key}")
                                         for key in ("no", "type", "pid", "desc", "forced", "select")])
        self._filling_tracks = False

    def _on_track_item_changed(self, item) -> None:
        if self._filling_tracks or item.column() != 5:
            return
        row = item.row()
        checked = item.checkState() == Qt.Checked
        self._filling_tracks = True
        item.setText(tr("demux.select") if checked else "")
        self._filling_tracks = False
        if row == len(self._tracks) and self._chapters:
            # Chapter pseudo-row is the only control for chapter export.
            self._export_chapters = checked
        elif 0 <= row < len(self._tracks):
            self._tracks[row].selected = checked

    def _reset_form(self) -> None:
        """Reset every field when the new-task dialog is opened again."""
        self._probe_timer.stop()
        self._probe_gen += 1  # discard any in-flight probe result
        self._probe_worker = None
        # Block signals so clearing the input does not schedule a stale probe.
        self.input_edit.blockSignals(True)
        self.output_edit.blockSignals(True)
        self.playlist_combo.blockSignals(True)
        self.input_edit.clear()
        self.output_edit.clear()
        self.playlist_combo.clear()
        self.input_edit.blockSignals(False)
        self.output_edit.blockSignals(False)
        self.playlist_combo.blockSignals(False)
        self._playlists = []
        self._resolved_input = ""
        self._probe_error = ""
        self._probe_status_key = ""
        self._probe_status_args = {}
        self._tracks = []
        self._chapters = []
        self._duration = 0.0
        self._output_auto_generated = True
        self.playlist_widget.hide()
        self.probe_status.setText("")
        self._export_chapters = True
        self.forced_check.setChecked(False)
        self.split_check.setChecked(False)
        self._fill_track_table()

    def _open_new_task(self) -> None:
        self._reset_form()
        self.form_dialog.show()
        self.form_dialog.raise_()

    def _add_job(self) -> None:
        path = normalise_path(self.input_edit.text().strip())
        source = normalise_path(self._resolved_input or path)
        output_dir = normalise_path(self.output_edit.text().strip() or self.settings.output_dir)
        self.input_edit.setText(path)
        self.output_edit.setText(output_dir)
        if not source or not os.path.isfile(source):
            self.messageChanged.emit(tr("demux.msg.noInput"), "error")
            show_warning(self, tr("common.error"), tr("demux.msg.noInput"))
            return
        if not self._tracks and self._probe_error:
            self.messageChanged.emit(tr("demux.probeFailed").format(error=self._probe_error), "error")
            return
        selected = [track for track in self._tracks if track.selected]
        if not selected:
            self.messageChanged.emit(tr("demux.msg.noTracks"), "error")
            show_warning(self, tr("common.error"), tr("demux.msg.noTracks"))
            return
        job = DemuxJob(
            id=self._next_id, input=source, output_dir=output_dir,
            tracks=[Track(**track.to_dict()) for track in self._tracks],
            export_chapters=self._export_chapters,
            forced_only=self.forced_check.isChecked(),
            split_truehd=self.split_check.isChecked(),
        )
        self._next_id += 1
        self.runner.set_chapters(self._chapters if job.export_chapters else [])
        self.runner.set_duration(self._duration)
        self.runner.enqueue(job, start=True)
        self.messageChanged.emit(tr("demux.msg.added"), "success")
        self.form_dialog.accept()
        log_runtime("demux.job.added", id=job.id, source=path, tracks=len(selected))

    # ---- selection / table ------------------------------------------------
    def _selected_job(self) -> DemuxJob | None:
        for job in self.runner.jobs:
            if job.id == self._selected_id:
                return job
        return None

    def _on_selection_changed(self) -> None:
        indexes = self.table.selectionModel().selectedRows()
        if not indexes:
            self._selected_id = None
        else:
            row = indexes[0].row()
            for job in self.runner.jobs:
                if self._job_rows.get(job.id) == row:
                    self._selected_id = job.id
                    break
        self._show_details()
        self._update_buttons()

    def _show_details(self) -> None:
        job = self._selected_job()
        self.command_edit.setPlainText(job.command if job else "")
        self.log_edit.setPlainText("\n".join(job.log) if job and job.log else "")

    def _tick_elapsed(self) -> None:
        # Update cells in place. Rebuilding the whole table here would clear
        # the user's row selection every second (the re-encode page does the
        # same), so only the elapsed text of running jobs is refreshed.
        model = self.table.model()
        for job in self.runner.jobs:
            row = self._job_rows.get(job.id)
            if row is None or job.status not in {"running", "paused"}:
                continue
            item = model.item(row, 6)
            if item is not None:
                item.setText(self._elapsed_text(job))

    def _refresh_table(self) -> None:
        model = self.table.model()
        model.removeRows(0, model.rowCount())
        self._job_rows.clear()
        for row, job in enumerate(self.runner.jobs):
            self._job_rows[job.id] = row
            selected_count = sum(1 for t in job.tracks if t.selected)
            values = [
                str(row + 1), job.input, job.output_dir,
                str(selected_count), self._status_text(job.status),
            ]
            items = [QStandardItem(value) for value in values]
            items[4].setForeground(QColor(self._status_color(job.status)))
            progress = QStandardItem()
            progress.setData(job.progress, Qt.UserRole + 1)
            items.append(progress)
            elapsed = QStandardItem(self._elapsed_text(job))
            items.append(elapsed)
            for column in (0, 3, 4, 5, 6):
                items[column].setTextAlignment(Qt.AlignCenter)
            for column in (1, 2):
                items[column].setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            items[1].setToolTip(job.input)
            items[2].setToolTip(job.output_dir)
            for column, item in enumerate(items):
                model.setItem(row, column, item)
        table_header = self.table.horizontalHeader()
        for column in (0, 3, 4, 5, 6):
            table_header.setSectionResizeMode(column, QHeaderView.Fixed)
        table_header.setSectionResizeMode(1, QHeaderView.Stretch)
        table_header.setSectionResizeMode(2, QHeaderView.Stretch)
        if self._selected_id is not None:
            row = self._job_rows.get(self._selected_id)
            if row is not None:
                self.table.selectionModel().select(
                    model.index(row, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows,
                )
        self._update_buttons()
        self._show_details()

    def _elapsed_text(self, job: DemuxJob) -> str:
        seconds = job.elapsed_seconds
        if i18n().language == "en":
            return self._format_en(seconds)
        return self._format_zh(seconds)

    @staticmethod
    def _format_en(seconds: float) -> str:
        total = max(0, int(round(seconds)))
        hours, rem = divmod(total, 3600)
        minutes, secs = divmod(rem, 60)
        parts = []
        if hours:
            parts.append(f"{hours}h")
        if minutes:
            parts.append(f"{minutes}m")
        if secs or not parts:
            parts.append(f"{secs}s")
        return " ".join(parts)

    @staticmethod
    def _format_zh(seconds: float) -> str:
        total = max(0, int(round(seconds)))
        hours, rem = divmod(total, 3600)
        minutes, secs = divmod(rem, 60)
        parts = []
        if hours:
            parts.append(f"{hours}时")
        if minutes:
            parts.append(f"{minutes}分")
        if secs or not parts:
            parts.append(f"{secs}秒")
        return " ".join(parts)

    def _status_text(self, status: str) -> str:
        return tr(f"demux.status.{status}")

    def _status_color(self, status: str) -> str:
        return {
            "queued": self.colors["text_dim"],
            "running": self.colors["accent"],
            "paused": self.colors["warning"],
            "finished": self.colors["success"],
            "failed": self.colors["danger"],
            "aborted": self.colors["danger"],
        }.get(status, self.colors["text_dim"])

    def _on_job_changed(self, job: DemuxJob) -> None:
        row = self._job_rows.get(job.id)
        if row is not None:
            model = self.table.model()
            status_item = model.item(row, 4)
            status_item.setText(self._status_text(job.status))
            status_item.setForeground(QColor(self._status_color(job.status)))
            model.item(row, 5).setData(job.progress, Qt.UserRole + 1)
            model.item(row, 6).setText(self._elapsed_text(job))
        if job.id == self._selected_id:
            self._show_details()
        self._update_buttons()

    def _update_buttons(self) -> None:
        current = self.runner.current
        status = current.status if current is not None else ""
        has_queued = any(j.status == "queued" for j in self.runner.jobs)
        job = self._selected_job()
        # Start button doubles as Resume: enabled only when nothing is actively
        # running (a paused current task, or queued jobs with no active task).
        self.start_btn.setEnabled(status == "paused" or (current is None and has_queued))
        self.start_btn.setToolTip(tr("common.resume") if status == "paused" else tr("common.start"))
        # Pause button is only meaningful for a running task.
        self.pause_btn.setEnabled(status == "running")
        self.pause_btn.setToolTip(tr("common.pause"))
        self.abort_btn.setEnabled(bool(current and current.status in ("running", "paused")))
        self.remove_btn.setEnabled(bool(job and job.status not in ("running", "paused")))

    def _on_start_clicked(self) -> None:
        current = self.runner.current
        if current is not None and current.status == "paused":
            self.runner.resume(current)
        else:
            self.runner.start_all()

    def _on_pause_clicked(self) -> None:
        current = self.runner.current
        if current is not None and current.status == "running":
            self.runner.pause(current)

    def _abort_selected(self) -> None:
        job = self._selected_job()
        if job is not None:
            self.runner.abort(job)

    def _remove_selected(self) -> None:
        job = self._selected_job()
        if job is not None:
            self.runner.remove(job)

    # ---- persistence ------------------------------------------------------
    def _queue_path(self) -> str:
        return str(demux_queue_file())

    def _restore_queue(self) -> None:
        jobs = load_queue(self._queue_path())
        for job in jobs:
            if job.status in ("running", "paused"):
                job.status = "queued"
        self.runner.jobs = jobs
        self._next_id = max([job.id for job in jobs], default=0) + 1

    def persist_queue(self) -> None:
        save_queue(self._queue_path(), self.runner.jobs)

    def _schedule_queue_save(self) -> None:
        self._save_timer.start()

    # ---- i18n / theme -----------------------------------------------------
    def retranslate(self) -> None:
        for label, key in self._label_keys:
            label.setText(tr(key))
        for check, key in self._check_keys:
            check.setText(tr(key))
        self.input_edit.setPlaceholderText(tr("demux.inputPlaceholder"))
        self.output_edit.setPlaceholderText(tr("demux.outputPlaceholder"))
        self.input_btn.setText(tr("common.browse"))
        self.dir_btn.setText(tr("common.directory"))
        self.output_btn.setText(tr("common.browse"))
        self.add_btn.setText(tr("common.add"))
        self.close_btn.setText(tr("common.close"))
        self.new_task_btn.setText(tr("demux.newTask"))
        self.form_dialog.setWindowTitle(tr("demux.newTask"))
        for button, key in self._tool_buttons:
            button.setToolTip(tr(key))
        self.tabs.setTabText(0, tr("demux.tab.command"))
        self.tabs.setTabText(1, tr("demux.tab.log"))
        if self._probe_status_key:
            self.probe_status.setText(
                tr(self._probe_status_key).format(**self._probe_status_args))
        self._fill_track_table()
        header = self.table.model()
        headers = [tr(f"demux.col.{name}") for name in self.COLUMNS]
        header.setHorizontalHeaderLabels(headers)
        for column in range(len(headers)):
            header.setHeaderData(column, Qt.Horizontal, Qt.AlignCenter, Qt.TextAlignmentRole)
        if self._playlists:
            self._refresh_playlist_combo()
        self._refresh_table()

    def apply_theme(self, theme: str) -> None:
        self._theme = theme
        self.colors = palette(theme)
        self.table.setItemDelegateForColumn(5, ProgressDelegate(self.colors, self))
        self.add_btn.setIcon(svg_icon(ICONS["plus"], self.colors["accent_text"], 16))
        self.new_task_btn.setIcon(svg_icon(ICONS["plus"], self.colors["accent_text"], 16))
        self.form_dialog.setStyleSheet(build_stylesheet(theme))
        self._update_buttons()
