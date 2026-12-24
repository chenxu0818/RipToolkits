"""Video remux page: combine streams from several sources into one container.

A single-page workflow arranged top to bottom: inputs, streams, chapters,
output and a start button. Multiple inputs are probed independently and every
stream is shown in one editable table where language, title, default and
forced flags can be adjusted. Chapters come either from a selected input or
from an uploaded chapter file, with a configurable two-digit name format.
"""

from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QStyle,
    QStyleOptionViewItem,
    QStyledItemDelegate,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ..core.demux import Track, discover_playlists
from ..core.probe_worker import ProbeWorker
from ..core.remux import (
    CHAPTER_FORMATS,
    CONTAINERS,
    DEFAULT_CHAPTER_FORMAT,
    DEFAULT_CONTAINER,
    LANGUAGES,
    PlaylistInfo,
    RemuxInput,
    RemuxJob,
    RemuxTrack,
    chapter_title,
    chapters_to_ffmetadata,
    cover_mode_for,
    job_chapters,
    output_path_for,
)
from ..core.remux_runner import RemuxRunner
from ..i18n import i18n, tr
from ..runtime_log import log_runtime
from ..settings import log_dir, normalise_path
from ..theme import ICONS, build_stylesheet, palette, svg_icon
from ..widgets import NoWheelComboBox, show_warning

# Shared fixed width for the container-format and chapter-name-format combos,
# so the two fields line up when stacked in their respective sections.
CHAPTER_FORMAT_WIDTH = 160

# Chapter text files belong to the Chapters module, never to the input list.
CHAPTER_FILE_SUFFIXES = {".txt", ".ffmeta"}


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


class CenteredCheckDelegate(QStyledItemDelegate):
    """Draw checkable cells with the check box centred horizontally.

    Qt's default item view draws the check indicator flush left even when the
    item's text alignment is centred.  This delegate redirects only checkable,
    non-editable cells (Default / Forced / Use) and leaves every other column
    to the normal delegate.
    """

    def paint(self, painter, option, index) -> None:
        flags = index.flags()
        if not (flags & Qt.ItemIsUserCheckable):
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.displayAlignment = Qt.AlignCenter
        widget = opt.widget or self.parent()
        style = widget.style() if widget else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, widget)


class LanguageDelegate(QStyledItemDelegate):
    """Combo editor for the per-stream language code."""

    def createEditor(self, parent, option, index):
        combo = NoWheelComboBox(parent)
        combo.setEditable(True)
        for code, label in LANGUAGES:
            combo.addItem(f"{code}  {label}", code)
        return combo

    def setEditorData(self, editor, index) -> None:
        value = str(index.data(Qt.EditRole) or "")
        position = editor.findData(value)
        if position >= 0:
            editor.setCurrentIndex(position)
        else:
            editor.setEditText(value)

    def setModelData(self, editor, model, index) -> None:
        data = editor.currentData()
        text = str(data if data else editor.currentText()).strip()
        code = text.split()[0] if text else ""
        model.setData(index, code, Qt.EditRole)


def all_tracks_from(inputs: list[RemuxInput]) -> list[RemuxTrack]:
    return [track for item in inputs for track in item.tracks]


class RemuxPage(QWidget):
    messageChanged = Signal(str, str)

    TRACK_COLUMNS = ["no", "src", "type", "desc", "language", "title", "default", "forced", "select"]

    CONTAINER_LABELS = [
        ("mkv", "Matroska (.mkv)"),
        ("mp4", "MP4 (.mp4)"),
        ("mov", "QuickTime (.mov)"),
        ("ts", "MPEG-TS (.ts)"),
        ("m2ts", "Blu-ray TS (.m2ts)"),
    ]
    CHAPTER_FORMAT_KEYS = ["chapter", "zh", "keep"]

    def __init__(self, settings, theme: str, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.runner = RemuxRunner(settings.ffmpeg, settings.mkvmerge, self)
        self.colors = palette(theme)
        self._theme = theme
        self._label_keys: list[tuple[QLabel, str]] = []
        self._check_keys: list[tuple[QCheckBox, str]] = []
        self._inputs: list[RemuxInput] = []
        self._playlists: dict[int, list[PlaylistInfo]] = {}
        self._table_tracks: list[RemuxTrack] = []
        self._filling_tracks = False
        self._probe_timer = QTimer(self)
        self._probe_timer.setSingleShot(True)
        self._probe_timer.setInterval(350)
        self._probe_timer.timeout.connect(self._probe_current)
        # FFprobe runs off the GUI thread. Each input gets an independent
        # worker; the (input, generation) token keeps results aligned with the
        # right item even after inputs are added, removed or reordered.
        self._probe_workers: dict[int, ProbeWorker] = {}
        self._probe_gen: dict[int, int] = {}
        self._chapter_meta_file = ""
        self._output_auto_generated = True
        self._busy = False
        self.setAcceptDrops(True)
        self._build_ui()
        self._reset_form()
        self.retranslate()

        self.runner.jobChanged.connect(self._on_job_changed)
        self.runner.messageChanged.connect(self.messageChanged)

    # ---- helpers ----------------------------------------------------------
    def _field(self, key: str, widget: QWidget) -> QWidget:
        wrapper = QWidget()
        layout = QHBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        widget.setObjectName("formInput")
        label = QLabel(tr(key))
        label.setObjectName("fieldLabel")
        self._label_keys.append((label, key))
        layout.addWidget(label)
        layout.addWidget(widget, 1)
        return wrapper

    def _section(self, key: str, content: QWidget, collapsible: bool = False) -> QFrame:
        frame = QFrame()
        frame.setObjectName("formSection")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(6)
        label = QLabel(tr(key))
        label.setObjectName("sectionTitle")
        self._label_keys.append((label, key))
        if collapsible:
            header = QHBoxLayout()
            header.setContentsMargins(0, 0, 0, 0)
            header.setSpacing(6)
            header.addWidget(label)
            header.addStretch(1)
            toggle = QPushButton(tr("remux.chapter.expand"))
            toggle.setObjectName("formButton")
            toggle.setFixedWidth(62)
            toggle.setCheckable(True)
            toggle.setChecked(False)
            toggle.clicked.connect(lambda checked: self._set_chapter_expanded(checked, content, toggle))
            header.addWidget(toggle)
            layout.addLayout(header)
            self._chapter_toggle = toggle
            content.hide()
        else:
            layout.addWidget(label)
        layout.addWidget(content)
        return frame

    def _set_chapter_expanded(self, expanded: bool, content: QWidget, toggle: QPushButton) -> None:
        content.setVisible(expanded)
        toggle.setText(tr("remux.chapter.collapse" if expanded else "remux.chapter.expand"))

    def _row(self, *widgets) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        for widget in widgets:
            row.addWidget(widget)
        return row

    @staticmethod
    def _input_type_rank(item: RemuxInput) -> int:
        """Rank an input by its highest-priority track kind for sorting."""
        kinds = {track.kind for track in item.tracks}
        for rank, kind in enumerate(("video", "audio", "subtitle")):
            if kind in kinds:
                return rank
        return 3

    def _sort_inputs_by_kind(self) -> None:
        """Order inputs as video, audio, subtitle; stable within one type."""
        order = sorted(range(len(self._inputs)),
                       key=lambda i: self._input_type_rank(self._inputs[i]))
        if order == list(range(len(self._inputs))):
            return
        old_playlists = self._playlists
        self._inputs = [self._inputs[i] for i in order]
        self._playlists = {new: old_playlists.get(old, [])
                           for new, old in enumerate(order)}

    def _apply_track_defaults(self) -> None:
        """First track of each kind is default; keep probed source languages."""
        seen: set[str] = set()
        for item in self._inputs:
            for track in item.tracks:
                if track.kind not in ("video", "audio", "subtitle"):
                    continue
                # Preserve the language read from the source (e.g. fre / chi).
                # A placeholder is only needed when the source carries no
                # language tag; filling "eng" unconditionally used to hide the
                # real language in both the table and the output metadata.
                if not track.out_language and not track.language:
                    track.out_language = "und" if track.kind == "video" else "eng"
                if track.kind not in seen:
                    seen.add(track.kind)
                    track.out_default = True
                else:
                    track.out_default = False

    # ---- UI ---------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(14, 4, 14, 14)
        root.setSpacing(12)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(900)

        card = QFrame()
        card.setObjectName("formCard")
        form = QVBoxLayout(card)
        form.setContentsMargins(12, 6, 12, 12)
        form.setSpacing(8)

        # 1. Inputs ----------------------------------------------------------
        io_widget = QWidget()
        io = QVBoxLayout(io_widget)
        io.setContentsMargins(0, 0, 0, 0)
        io.setSpacing(6)
        self.input_list = QListWidget()
        self.input_list.setObjectName("formInputList")
        self.input_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.input_list.setAlternatingRowColors(True)
        self.input_list.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.input_list.currentRowChanged.connect(self._on_input_selected)
        io.addWidget(self.input_list)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(6)
        self.add_files_btn = QPushButton(tr("remux.addFiles"))
        self.add_files_btn.setObjectName("formButton")
        self.add_files_btn.clicked.connect(self._add_files)
        self.remove_input_btn = QPushButton(tr("remux.removeInput"))
        self.remove_input_btn.setObjectName("formButton")
        self.remove_input_btn.clicked.connect(self._remove_input)
        self.move_up_btn = QPushButton(tr("common.up"))
        self.move_up_btn.setObjectName("formButton")
        self.move_up_btn.setMinimumWidth(52)
        self.move_up_btn.clicked.connect(lambda: self._move_input(-1))
        self.move_down_btn = QPushButton(tr("common.down"))
        self.move_down_btn.setObjectName("formButton")
        self.move_down_btn.setMinimumWidth(52)
        self.move_down_btn.clicked.connect(lambda: self._move_input(1))
        for button in (self.add_files_btn, self.remove_input_btn,
                       self.move_up_btn, self.move_down_btn):
            buttons.addWidget(button)
        buttons.addStretch(1)
        io.addLayout(buttons)

        self.playlist_widget = QWidget()
        playlist_layout = QHBoxLayout(self.playlist_widget)
        playlist_layout.setContentsMargins(0, 0, 0, 0)
        playlist_layout.setSpacing(6)
        self.playlist_label = QLabel(tr("remux.playlist"))
        self._label_keys.append((self.playlist_label, "remux.playlist"))
        self.playlist_combo = NoWheelComboBox()
        self.playlist_combo.setObjectName("formInput")
        self.playlist_combo.setFixedHeight(28)
        self.playlist_combo.currentIndexChanged.connect(self._on_playlist_changed)
        playlist_layout.addWidget(self.playlist_label)
        playlist_layout.addWidget(self.playlist_combo, 1)
        self.playlist_widget.hide()
        io.addWidget(self.playlist_widget)

        # Keep the probe status inside the input section instead of a separate
        # form row: an empty status label used to sit between Input and Streams
        # and opened a visibly larger gap than the Streams/Chapters spacing.
        self.probe_status = QLabel()
        self.probe_status.setObjectName("hint")
        self.probe_status.setWordWrap(True)
        io.addWidget(self.probe_status)
        form.addWidget(self._section("remux.input", io_widget))

        # 2. Track table -----------------------------------------------------
        self.track_table = QTableView()
        self.track_table.setModel(QStandardItemModel(0, len(self.TRACK_COLUMNS)))
        self.track_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.track_table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.SelectedClicked)
        self.track_table.setAlternatingRowColors(True)
        self.track_table.setShowGrid(True)
        self.track_table.verticalHeader().hide()
        # desc is the Stretch column. The three check columns are +10px each
        # and fixed: 56->66, 56->66, 52->62. desc shrinks by 30px: 150->120.
        # Other columns stay unchanged.
        widths = {"no": 36, "src": 60, "type": 64, "desc": 120,
                  "language": 124, "title": 150, "default": 66, "forced": 66, "select": 62}
        for column, key in enumerate(self.TRACK_COLUMNS):
            self.track_table.setColumnWidth(column, widths[key])
        track_header = self.track_table.horizontalHeader()
        track_header.setSectionResizeMode(self.TRACK_COLUMNS.index("desc"), QHeaderView.Stretch)
        for key in ("default", "forced", "select"):
            column = self.TRACK_COLUMNS.index(key)
            track_header.setSectionResizeMode(column, QHeaderView.Fixed)
            self.track_table.setItemDelegateForColumn(column, CenteredCheckDelegate(self))
        self.track_table.setItemDelegateForColumn(
            self.TRACK_COLUMNS.index("language"), LanguageDelegate(self))
        self.track_table.setMinimumHeight(220)
        self.track_table.model().itemChanged.connect(self._on_track_item_changed)
        form.addWidget(self._section("remux.tracks", self.track_table))

        # 3. Chapters --------------------------------------------------------
        chapter_widget = QWidget()
        chapter_layout = QVBoxLayout(chapter_widget)
        chapter_layout.setContentsMargins(0, 0, 0, 0)
        chapter_layout.setSpacing(6)

        source_row = QHBoxLayout()
        source_row.setContentsMargins(0, 0, 0, 0)
        source_row.setSpacing(6)
        self.chapter_source_combo = NoWheelComboBox()
        self.chapter_source_combo.setObjectName("formInput")
        for key in ("input", "file"):
            self.chapter_source_combo.addItem(tr(f"remux.chapter.source.{key}"), key)
        self.chapter_source_combo.currentIndexChanged.connect(self._on_chapter_source_changed)
        chapter_pick = QWidget()
        pick = QHBoxLayout(chapter_pick)
        pick.setContentsMargins(0, 0, 0, 0)
        pick.setSpacing(6)
        self.chapter_input_combo = NoWheelComboBox()
        self.chapter_input_combo.setObjectName("formInput")
        self.chapter_input_combo.currentIndexChanged.connect(self._on_chapter_input_changed)
        self.chapter_file_edit = QLineEdit()
        self.chapter_file_edit.setObjectName("formInput")
        self.chapter_file_edit.setPlaceholderText(tr("remux.chapter.filePlaceholder"))
        self.chapter_file_edit.setReadOnly(True)
        self.chapter_file_btn = QPushButton(tr("common.browse"))
        self.chapter_file_btn.setObjectName("formButton")
        self.chapter_file_btn.setFixedWidth(68)
        self.chapter_file_btn.clicked.connect(self._browse_chapter_file)
        self.chapter_file_clear_btn = QPushButton(tr("common.clear"))
        self.chapter_file_clear_btn.setObjectName("formButton")
        self.chapter_file_clear_btn.setFixedWidth(52)
        self.chapter_file_clear_btn.clicked.connect(self._clear_chapter_file)
        pick.addWidget(self.chapter_input_combo, 1)
        pick.addWidget(self.chapter_file_edit, 1)
        pick.addWidget(self.chapter_file_btn)
        pick.addWidget(self.chapter_file_clear_btn)

        self.chapter_format_label = QLabel(tr("remux.chapter.nameFormat"))
        self._label_keys.append((self.chapter_format_label, "remux.chapter.nameFormat"))
        self.chapter_format_combo = NoWheelComboBox()
        self.chapter_format_combo.setObjectName("formInput")
        self.chapter_format_combo.setFixedWidth(CHAPTER_FORMAT_WIDTH)
        for key in self.CHAPTER_FORMAT_KEYS:
            self.chapter_format_combo.addItem(tr(f"remux.chapter.format.{key}"), key)
        index = self.chapter_format_combo.findData(DEFAULT_CHAPTER_FORMAT)
        if index >= 0:
            self.chapter_format_combo.setCurrentIndex(index)
        self.chapter_format_combo.currentIndexChanged.connect(self._on_chapter_format_changed)

        source_row.addWidget(self.chapter_source_combo)
        source_row.addWidget(chapter_pick, 1)
        source_row.addWidget(self.chapter_format_label)
        source_row.addWidget(self.chapter_format_combo)
        chapter_layout.addLayout(source_row)

        self.chapter_preview = QListWidget()
        self.chapter_preview.setObjectName("formInputList")
        self.chapter_preview.setMaximumHeight(120)
        chapter_layout.addWidget(self.chapter_preview)

        self.chapter_status = QLabel()
        self.chapter_status.setObjectName("hint")
        self.chapter_status.setWordWrap(True)
        chapter_layout.addWidget(self.chapter_status)
        form.addWidget(self._section("remux.chapters", chapter_widget, collapsible=True))

        # 4. Output ----------------------------------------------------------
        out_widget = QWidget()
        out = QVBoxLayout(out_widget)
        out.setContentsMargins(0, 0, 0, 0)
        out.setSpacing(6)

        # Row 1: container title and cover image (both optional).
        self.output_title_edit = QLineEdit()
        self.output_title_edit.setPlaceholderText(tr("remux.outputTitlePlaceholder"))
        title_field = self._field("remux.outputTitle", self.output_title_edit)
        self.cover_edit = QLineEdit()
        self.cover_edit.setObjectName("formInput")
        self.cover_edit.setPlaceholderText(tr("remux.coverPlaceholder"))
        self.cover_edit.setReadOnly(True)
        self.cover_btn = QPushButton(tr("common.browse"))
        self.cover_btn.setObjectName("formButton")
        self.cover_btn.setFixedWidth(68)
        self.cover_btn.clicked.connect(self._browse_cover)
        cover_picker = QWidget()
        cover_picker_layout = QHBoxLayout(cover_picker)
        cover_picker_layout.setContentsMargins(0, 0, 0, 0)
        cover_picker_layout.setSpacing(6)
        cover_picker_layout.addWidget(self.cover_edit, 1)
        cover_picker_layout.addWidget(self.cover_btn)
        cover_field = self._field("remux.cover", cover_picker)
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(6)
        title_row.addWidget(title_field, 1)
        title_row.addWidget(cover_field, 1)
        out.addLayout(title_row)

        # Row 2: output directory and container format.  The container combo
        # uses the same fixed width as the chapter name-format combo so the two
        # fields line up vertically.
        self.output_edit = QLineEdit()
        self.output_edit.setObjectName("formInput")
        self.output_edit.setPlaceholderText(tr("remux.outputPlaceholder"))
        self.output_btn = QPushButton(tr("common.browse"))
        self.output_btn.setObjectName("formButton")
        self.output_btn.setFixedWidth(68)
        self.output_btn.clicked.connect(self._browse_output)
        self.container_label = QLabel(tr("remux.container"))
        self._label_keys.append((self.container_label, "remux.container"))
        self.container_combo = NoWheelComboBox()
        self.container_combo.setObjectName("formInput")
        self.container_combo.setFixedHeight(28)
        self.container_combo.setFixedWidth(CHAPTER_FORMAT_WIDTH)
        for key, label in self.CONTAINER_LABELS:
            self.container_combo.addItem(label, key)
        index = self.container_combo.findData(DEFAULT_CONTAINER)
        if index >= 0:
            self.container_combo.setCurrentIndex(index)
        # Container choice governs whether cover art is possible at all.
        self.container_combo.currentIndexChanged.connect(self._sync_cover_availability)
        out.addLayout(self._row(
            self.output_edit, self.output_btn, self.container_label, self.container_combo))
        form.addWidget(self._section("remux.output", out_widget))

        # 5. Start -----------------------------------------------------------
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 2, 0, 0)
        actions.setSpacing(10)
        self.start_btn = QPushButton(tr("remux.start"))
        # Dedicated object name trims the generic #primary horizontal padding,
        # which otherwise clips the longer English label "Start Remux" even
        # though the button itself is wide enough.
        self.start_btn.setObjectName("primaryStart")
        self.start_btn.setIcon(svg_icon(ICONS["play"], self.colors["accent_text"], 16))
        self.start_btn.setFixedWidth(128)
        self.start_btn.clicked.connect(self._on_start)
        self.abort_btn = QPushButton(tr("common.abort"))
        self.abort_btn.setObjectName("formButton")
        self.abort_btn.setFixedWidth(80)
        self.abort_btn.clicked.connect(self._on_abort)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedWidth(160)
        self.status_label = QLabel()
        self.status_label.setObjectName("hint")
        actions.addStretch(1)
        actions.addWidget(self.start_btn)
        actions.addWidget(self.abort_btn)
        actions.addWidget(self.progress_bar)
        actions.addWidget(self.status_label)
        actions.addStretch(1)
        form.addLayout(actions)
        # Absorb any spare vertical space at the bottom so sections keep their
        # natural height. Without this, collapsing the chapters section makes
        # the scroll area stretch the input section and open a large gap above
        # the file buttons.
        form.addStretch(1)

        scroll.setWidget(card)
        root.addWidget(scroll)
        self.setStyleSheet(build_stylesheet(self._theme))

    # ---- form: inputs -----------------------------------------------------
    def dragEnterEvent(self, event) -> None:
        if event.mimeData().urls() and event.mimeData().urls()[0].isLocalFile():
            event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().urls() and event.mimeData().urls()[0].isLocalFile():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        if self._busy:
            return
        paths = [normalise_path(url.toLocalFile()) for url in event.mimeData().urls()
                 if url.isLocalFile() and os.path.isfile(url.toLocalFile())]
        if paths:
            self._add_input_paths(paths)
            event.acceptProposedAction()

    def _add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, tr("remux.addFiles"), self.settings.last_input_dir or self.settings.output_dir,
            tr("remux.fileFilter"),
        )
        if paths:
            normalised = [normalise_path(p) for p in paths]
            self.settings.last_input_dir = str(Path(normalised[0]).parent)
            self.settings.sync()
            self._add_input_paths(normalised)

    def _browse_output(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, tr("remux.output"), self.settings.last_output_dir or self.settings.output_dir,
        )
        if path:
            path = normalise_path(path)
            self.output_edit.setText(path)
            self.settings.last_output_dir = path
            self.settings.sync()
            self._output_auto_generated = False

    def _browse_cover(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, tr("remux.cover"), self.settings.last_input_dir or self.settings.output_dir,
            tr("remux.coverFilter"),
        )
        if path:
            self.cover_edit.setText(normalise_path(path))

    def _current_cover_mode(self) -> str:
        container = str(self.container_combo.currentData() or DEFAULT_CONTAINER)
        return cover_mode_for(container)

    def _sync_cover_availability(self) -> None:
        """Enable cover inputs only for containers that can carry cover art.

        Switching to an unsupported container clears any previously chosen
        image so a stale cover can never be silently embedded.  The
        placeholder states the exact supported range.
        """
        supported = bool(self._current_cover_mode())
        self.cover_edit.setEnabled(supported and not self._busy)
        self.cover_btn.setEnabled(supported and not self._busy)
        if not supported:
            self.cover_edit.clear()
        self.cover_edit.setPlaceholderText(tr(
            "remux.coverPlaceholder" if supported else "remux.coverUnsupported"))

    def _sync_auto_output_dir(self) -> None:
        """Follow the first input's folder until the user picks one manually."""
        if not self._output_auto_generated:
            return
        target = str(Path(self._inputs[0].path).parent) if self._inputs else self.settings.output_dir
        self.output_edit.setText(target)

    def _browse_chapter_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, tr("remux.chapter.file"), self.settings.last_input_dir or self.settings.output_dir,
            tr("remux.chapter.fileFilter"),
        )
        if path:
            path = normalise_path(path)
            self.chapter_file_edit.setText(path)
            self._refresh_chapters()

    def _clear_chapter_file(self) -> None:
        if self._busy:
            return
        self.chapter_file_edit.setText("")
        self._refresh_chapters()

    def _add_input_paths(self, paths: list[str]) -> None:
        rejected: list[str] = []
        for raw in paths:
            path = normalise_path(raw)
            if not path or not os.path.isfile(path):
                continue
            if Path(path).suffix.lower() in CHAPTER_FILE_SUFFIXES:
                rejected.append(Path(path).name)
                continue
            if any(item.path == path for item in self._inputs):
                continue
            source = len(self._inputs)
            self._inputs.append(RemuxInput(path=path))
            self._playlists[source] = []
            self._probe_input(source)
        if rejected:
            message = tr("remux.msg.chapterFileAsInput", names=", ".join(rejected))
            self.messageChanged.emit(message, "warning")
            show_warning(self, tr("common.warning"), message)
        self._refresh_input_list()
        if self._inputs:
            self.input_list.setCurrentRow(len(self._inputs) - 1)
        self._sync_auto_output_dir()
        self._set_probe_status()

    def _remove_input(self) -> None:
        row = self.input_list.currentRow()
        if not 0 <= row < len(self._inputs) or self._busy:
            return
        removed = self._inputs.pop(row)
        removed_id = id(removed)
        self._probe_gen[removed_id] = self._probe_gen.get(removed_id, 0) + 1
        self._probe_workers.pop(removed_id, None)
        shifted = {}
        for index, value in self._playlists.items():
            shifted[index - 1 if index > row else index] = value
        self._playlists = shifted
        self._refresh_input_list()
        self._reindex_tracks()
        self.input_list.setCurrentRow(min(row, len(self._inputs) - 1))
        self._sync_auto_output_dir()
        self._refresh_chapter_sources()

    def _move_input(self, delta: int) -> None:
        row = self.input_list.currentRow()
        target = row + delta
        if not 0 <= row < len(self._inputs) or not 0 <= target < len(self._inputs) or self._busy:
            return
        self._inputs[row], self._inputs[target] = self._inputs[target], self._inputs[row]
        self._playlists[row], self._playlists[target] = self._playlists[target], self._playlists[row]
        self._refresh_input_list()
        self._reindex_tracks()
        self.input_list.setCurrentRow(target)
        self._sync_auto_output_dir()
        self._refresh_chapter_sources()

    def _refresh_input_list(self) -> None:
        self.input_list.blockSignals(True)
        self.input_list.clear()
        for index, item in enumerate(self._inputs, 1):
            self.input_list.addItem(f"{index}: {item.path}")
        self.input_list.blockSignals(False)
        # Keep a constant height regardless of item count; the vertical scroll
        # bar (ScrollBarAsNeeded) takes over when there are too many inputs.
        self.input_list.setFixedHeight(160)

    def _on_input_selected(self, row: int) -> None:
        if not 0 <= row < len(self._inputs):
            self.playlist_widget.hide()
            return
        self._refresh_playlist_combo()
        self._set_probe_status()

    def _refresh_playlist_combo(self) -> None:
        row = self.input_list.currentRow()
        playlists = self._playlists.get(row, [])
        self.playlist_combo.blockSignals(True)
        self.playlist_combo.clear()
        for info in playlists:
            total = max(0, int(info.duration))
            hours, rem = divmod(total, 3600)
            minutes, seconds = divmod(rem, 60)
            duration = (f"{hours}h {minutes:02d}m" if hours else f"{minutes}m {seconds:02d}s")
            self.playlist_combo.addItem(tr("remux.playlistItem").format(
                name=info.name, duration=duration, size=f"{info.size / 1024 ** 3:.2f}"))
        self.playlist_combo.blockSignals(False)
        self.playlist_widget.setVisible(bool(playlists))

    # ---- form: probing ----------------------------------------------------
    def _probe_input(self, source: int) -> None:
        if not 0 <= source < len(self._inputs):
            return
        item = self._inputs[source]
        path = normalise_path(item.path)
        item.path = path
        # Clear the previous result so a changed input never shows stale tracks.
        item.resolved = path
        item.duration = 0.0
        item.error = ""
        item.chapters = []
        item.tracks = []
        suffix = Path(path).suffix.lower()
        playlists: list = []
        if path and os.path.isfile(path):
            playlists = discover_playlists(path) if suffix in (".bdmv", ".mpls", ".mpl") else []
        self._playlists[source] = playlists
        playlist_path = ""
        if 0 <= self.playlist_combo.currentIndex() < len(playlists):
            playlist_path = playlists[self.playlist_combo.currentIndex()].path
        # One worker per input; bump the generation so any older answer for
        # this same input object is discarded when it arrives later.
        generation = self._probe_gen.get(id(item), 0) + 1
        self._probe_gen[id(item)] = generation
        self._set_probe_status()
        if not path or not os.path.isfile(path):
            return
        worker = ProbeWorker((id(item), generation), path,
                             self.settings.ffprobe, playlist_path, self)
        worker.result.connect(self._on_probe_result)
        worker.finished.connect(worker.deleteLater)
        self._probe_workers[id(item)] = worker
        worker.start()

    def _on_probe_result(self, token, tracks, chapters, duration, error, resolved) -> None:
        item_id, generation = token
        if self._probe_gen.get(item_id) != generation:
            return  # superseded by a newer probe for this input
        item = next((entry for entry in self._inputs if id(entry) == item_id), None)
        self._probe_workers.pop(item_id, None)
        if item is None:
            self._set_probe_status()  # input was removed while probing
            return
        # Cover art is an attached picture (FFprobe disposition
        # attached_pic=1), not a playable stream.  It must not appear in
        # the remux track table even though FFprobe labels it "video".
        tracks = [track for track in tracks if not track.attached_pic]
        source = self._inputs.index(item)
        item.resolved = resolved
        item.duration = duration
        item.error = error
        item.chapters = chapters
        item.tracks = [RemuxTrack.from_track(source, track) for track in tracks]
        for track in item.tracks:
            track.selected = True
        # Sorting by kind needs the freshly probed track list, so it happens
        # here rather than at insertion time.
        self._sort_inputs_by_kind()
        self._reindex_tracks()
        self._refresh_input_list()
        self._set_probe_status()
        self._refresh_chapter_sources()

    def _probe_current(self) -> None:
        row = self.input_list.currentRow()
        if 0 <= row < len(self._inputs):
            self._probe_input(row)
        else:
            self._set_probe_status()

    def _on_playlist_changed(self) -> None:
        row = self.input_list.currentRow()
        if 0 <= row < len(self._inputs):
            self._probe_input(row)

    def _reindex_tracks(self) -> None:
        for index, item in enumerate(self._inputs):
            for track in item.tracks:
                track.source = index
        # Default flags/languages follow the current input order, so they are
        # recomputed whenever inputs are added, removed or moved.
        self._apply_track_defaults()
        self._fill_track_table()

    def _set_probe_status(self) -> None:
        if not self._inputs:
            self.probe_status.setText("")
            return
        if self._probe_workers:
            self.probe_status.setText(tr("remux.probing"))
            return
        counts = {kind: 0 for kind in ("video", "audio", "subtitle")}
        chapters = 0
        errors = []
        for item in self._inputs:
            for track in item.tracks:
                if track.kind in counts:
                    counts[track.kind] += 1
            chapters += len(item.chapters)
            if item.error:
                errors.append(item.error)
        if errors:
            self.probe_status.setText(tr("remux.probeFailed").format(error="; ".join(errors)))
            return
        self.probe_status.setText(tr("remux.probeOk").format(
            video=counts["video"], audio=counts["audio"],
            subtitle=counts["subtitle"], chapters=chapters))

    def _fill_track_table(self) -> None:
        model = self.track_table.model()
        self._filling_tracks = True
        model.removeRows(0, model.rowCount())
        self._table_tracks = all_tracks_from(self._inputs)
        for row, track in enumerate(self._table_tracks):
            language = track.out_language or track.language
            title = track.out_title or track.title
            default = track.out_default if track.out_default is not None else track.default
            forced = track.out_forced if track.out_forced is not None else track.forced
            values = [
                str(row + 1), str(track.source + 1), tr(f"remux.kind.{track.kind}"),
                track.label, language, title, "", "", "",
            ]
            items = [QStandardItem(value) for value in values]
            # Only language and title stay editable; all other columns (incl.
            # the three check columns) are read-only. The default/forced/use
            # columns are toggled by a single click on the check box and no
            # longer open an inline editor on double click.
            for column in ("no", "src", "type", "desc", "default", "forced", "select"):
                item = items[self.TRACK_COLUMNS.index(column)]
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            for column in ("default", "forced", "select"):
                item = items[self.TRACK_COLUMNS.index(column)]
                item.setCheckable(True)
                state = {"default": default, "forced": forced,
                         "select": track.selected}[column]
                item.setCheckState(Qt.Checked if state else Qt.Unchecked)
                item.setText("")
            for column in ("no", "src", "type", "default", "forced", "select"):
                items[self.TRACK_COLUMNS.index(column)].setTextAlignment(Qt.AlignCenter)
            for column, item in enumerate(items):
                model.setItem(row, column, item)
        model.setHorizontalHeaderLabels([tr(f"remux.track.{key}") for key in self.TRACK_COLUMNS])
        for column in range(len(self.TRACK_COLUMNS)):
            model.setHeaderData(column, Qt.Horizontal, Qt.AlignCenter, Qt.TextAlignmentRole)
        self._filling_tracks = False

    def _on_track_item_changed(self, item) -> None:
        if self._filling_tracks:
            return
        row, column = item.row(), item.column()
        if not 0 <= row < len(self._table_tracks):
            return
        track = self._table_tracks[row]
        key = self.TRACK_COLUMNS[column]
        if key == "select":
            track.selected = item.checkState() == Qt.Checked
        elif key == "default":
            checked = item.checkState() == Qt.Checked
            track.out_default = checked
            # Only one default track per stream type. Multiple default audio
            # tracks confuse players (some stay silent instead of picking one).
            if checked:
                self._filling_tracks = True
                model = self.track_table.model()
                for other in self._table_tracks:
                    if other is track or other.kind != track.kind:
                        continue
                    other.out_default = False
                    row_other = self._table_tracks.index(other)
                    cell = model.item(row_other, self.TRACK_COLUMNS.index("default"))
                    if cell is not None:
                        cell.setCheckState(Qt.Unchecked)
                self._filling_tracks = False
        elif key == "forced":
            track.out_forced = item.checkState() == Qt.Checked
        elif key == "language":
            track.out_language = str(item.text()).strip()
        elif key == "title":
            track.out_title = str(item.text()).strip()

    # ---- form: chapters ---------------------------------------------------
    def _refresh_chapter_sources(self) -> None:
        current = self.chapter_input_combo.currentData()
        self.chapter_input_combo.blockSignals(True)
        self.chapter_input_combo.clear()
        # Only inputs that actually carry chapters are selectable.  The item
        # data stays the real index into self._inputs so _make_job / job_chapters
        # still resolve the correct source.
        for index, item in enumerate(self._inputs):
            if not item.chapters:
                continue
            label = f"{index + 1}: {Path(item.path).name} ({len(item.chapters)})"
            self.chapter_input_combo.addItem(label, index)
        if current is not None:
            position = self.chapter_input_combo.findData(current)
            if position >= 0:
                self.chapter_input_combo.setCurrentIndex(position)
        self.chapter_input_combo.blockSignals(False)
        self._refresh_chapters()

    def _on_chapter_source_changed(self) -> None:
        self._sync_chapter_visibility()
        self._refresh_chapters()

    def _on_chapter_input_changed(self) -> None:
        self._refresh_chapters()

    def _on_chapter_format_changed(self) -> None:
        self._refresh_chapters()

    def _sync_chapter_visibility(self) -> None:
        is_file = self.chapter_source_combo.currentData() == "file"
        self.chapter_file_edit.setVisible(is_file)
        self.chapter_file_btn.setVisible(is_file)
        self.chapter_file_clear_btn.setVisible(is_file)
        self.chapter_input_combo.setVisible(not is_file)

    def _refresh_chapters(self) -> None:
        chapters, duration, error = job_chapters(self._make_job(preview=True))
        self._chapter_preview_chapters = chapters
        self._chapter_preview_duration = duration
        self.chapter_preview.clear()
        fmt = str(self.chapter_format_combo.currentData() or DEFAULT_CHAPTER_FORMAT)
        for index, chapter in enumerate(chapters, 1):
            total = max(0, int(chapter.time))
            hours, rem = divmod(total, 3600)
            minutes, seconds = divmod(rem, 60)
            stamp = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
            name = chapter_title(index, fmt, chapter.title)
            self.chapter_preview.addItem(f"{stamp}  {name}")
        if error:
            self.chapter_status.setText(error)
        elif chapters:
            self.chapter_status.setText(tr("remux.chapter.count").format(count=len(chapters)))
        else:
            self.chapter_status.setText(tr("remux.chapter.empty"))

    # ---- start / execution ------------------------------------------------
    def _make_job(self, preview: bool = False) -> RemuxJob:
        inputs = [
            RemuxInput(
                path=item.path, resolved=item.resolved,
                tracks=[RemuxTrack.from_dict(t.to_dict()) for t in item.tracks],
                chapters=list(item.chapters), duration=item.duration, error=item.error,
            )
            for item in self._inputs
        ]
        output_dir = normalise_path(self.output_edit.text().strip() or self.settings.output_dir)
        container = str(self.container_combo.currentData() or DEFAULT_CONTAINER)
        if container not in CONTAINERS:
            container = DEFAULT_CONTAINER
        chapter_source = str(self.chapter_source_combo.currentData() or "input")
        chapter_input = int(self.chapter_input_combo.currentData() or 0)
        chapter_file = normalise_path(self.chapter_file_edit.text().strip()) if chapter_source == "file" else ""
        chapter_format = str(self.chapter_format_combo.currentData() or DEFAULT_CHAPTER_FORMAT)
        return RemuxJob(
            id=1, inputs=inputs, output_dir=output_dir, container=container,
            output_title=self.output_title_edit.text().strip(),
            cover_path=normalise_path(self.cover_edit.text().strip()) if self.cover_edit.text().strip() else "",
            export_chapters=True, chapter_source=chapter_source,
            chapter_input=chapter_input, chapter_file=chapter_file,
            chapter_format=chapter_format,
        )

    def _on_start(self) -> None:
        if self._busy:
            return
        if not self._inputs:
            self.messageChanged.emit(tr("remux.msg.noInput"), "error")
            show_warning(self, tr("common.error"), tr("remux.msg.noInput"))
            return
        for item in self._inputs:
            if item.error and not item.tracks:
                self.messageChanged.emit(tr("remux.probeFailed").format(error=item.error), "error")
                return
        tracks = all_tracks_from(self._inputs)
        if not [track for track in tracks if track.selected]:
            self.messageChanged.emit(tr("remux.msg.noTracks"), "error")
            show_warning(self, tr("common.error"), tr("remux.msg.noTracks"))
            return

        output_dir = normalise_path(self.output_edit.text().strip() or self.settings.output_dir)
        self.output_edit.setText(output_dir)
        job = self._make_job()
        if job.cover_path and not cover_mode_for(job.container):
            # Defensive: the UI already clears covers for unsupported
            # containers, but a stale job must never break the mux.
            job.cover_path = ""
            self.messageChanged.emit(tr("remux.coverUnsupported"), "warning")
        chapters, duration, error = job_chapters(job)
        if error:
            # Bad chapter file / missing chapter source: warn but continue without chapters.
            self.messageChanged.emit(error, "error")
            show_warning(self, tr("common.error"), error)
            return

        # Generate the chapter metadata file up front so the command can be
        # logged and resumed without recomputing chapter titles.
        self._chapter_meta_file = ""
        if chapters:
            try:
                target_dir = log_dir("remux")
                target_dir.mkdir(parents=True, exist_ok=True)
                meta_path = target_dir / f"job-{job.id:03d}-chapters.ffmeta"
                meta_path.write_text(
                    chapters_to_ffmetadata(chapters, duration, job.chapter_format),
                    encoding="utf-8",
                )
                self._chapter_meta_file = str(meta_path)
            except OSError as exc:
                self.messageChanged.emit(str(exc), "error")
                return

        self._busy = True
        self._set_controls_enabled(False)
        self.progress_bar.setValue(0)
        self.status_label.setText(tr("remux.status.running"))
        self.runner.jobs = [job]
        self.runner.enqueue(job, start=True, chapter_meta_path=self._chapter_meta_file)
        log_runtime("remux.job.started", sources=len(job.inputs), container=job.container,
                    tracks=len(job.selected_tracks), chapters=len(chapters))

    def _on_abort(self) -> None:
        current = self.runner.current
        if current is not None:
            self.runner.abort(current)

    def _on_job_changed(self, job: RemuxJob) -> None:
        self.progress_bar.setValue(int(job.progress))
        if job.status == "running":
            if job.stage == "preparing":
                self.status_label.setText(f"{tr('remux.status.preparing')} {job.progress:.0f}%")
            else:
                self.status_label.setText(f"{tr('remux.status.running')} {job.progress:.0f}%")
        elif job.status == "finished":
            self.status_label.setText(tr("remux.status.finished"))
            self.messageChanged.emit(tr("remux.msg.finished"), "success")
            self._finish_job()
        elif job.status == "failed":
            self.status_label.setText(tr("remux.status.failed"))
            detail = job.error or tr("remux.msg.failed")
            self.messageChanged.emit(detail, "error")
            show_warning(self, tr("common.error"), detail)
            self._finish_job()
        elif job.status == "aborted":
            self.status_label.setText(tr("remux.status.aborted"))
            self._finish_job()

    def _finish_job(self) -> None:
        self._busy = False
        self._set_controls_enabled(True)
        self._chapter_meta_file = ""

    def _set_controls_enabled(self, enabled: bool) -> None:
        for widget in (self.add_files_btn, self.remove_input_btn,
                       self.move_up_btn, self.move_down_btn, self.chapter_source_combo,
                       self.chapter_input_combo, self.chapter_file_btn,
                       self.chapter_file_clear_btn, self.chapter_format_combo, self.output_btn):
            widget.setEnabled(enabled)
        self.cover_btn.setEnabled(enabled and bool(self._current_cover_mode()))
        self.cover_edit.setEnabled(enabled and bool(self._current_cover_mode()))
        self.start_btn.setEnabled(enabled)
        self.abort_btn.setEnabled(not enabled)

    # ---- form state -------------------------------------------------------
    def _reset_form(self) -> None:
        if self._busy:
            return
        for item in self._inputs:
            item_id = id(item)
            self._probe_gen[item_id] = self._probe_gen.get(item_id, 0) + 1
        self._probe_workers.clear()
        self._inputs = []
        self._playlists = {}
        self._table_tracks = []
        self.input_list.clear()
        self.playlist_combo.clear()
        self.playlist_widget.hide()
        self._output_auto_generated = True
        self._sync_auto_output_dir()
        self.probe_status.setText("")
        self.chapter_file_edit.setText("")
        self.output_title_edit.setText("")
        self.cover_edit.setText("")
        index = self.chapter_source_combo.findData("input")
        if index >= 0:
            self.chapter_source_combo.setCurrentIndex(index)
        index = self.chapter_format_combo.findData(DEFAULT_CHAPTER_FORMAT)
        if index >= 0:
            self.chapter_format_combo.setCurrentIndex(index)
        index = self.container_combo.findData(DEFAULT_CONTAINER)
        if index >= 0:
            self.container_combo.setCurrentIndex(index)
        self._sync_chapter_visibility()
        self._fill_track_table()
        self._refresh_chapter_sources()
        self._sync_cover_availability()
        self.progress_bar.setValue(0)
        self.status_label.setText("")

    # ---- i18n / theme -----------------------------------------------------
    def retranslate(self) -> None:
        for label, key in self._label_keys:
            label.setText(tr(key))
        for check, key in self._check_keys:
            check.setText(tr(key))
        self.output_edit.setPlaceholderText(tr("remux.outputPlaceholder"))
        self.output_title_edit.setPlaceholderText(tr("remux.outputTitlePlaceholder"))
        self.cover_edit.setPlaceholderText(tr("remux.coverPlaceholder"))
        self.chapter_file_edit.setPlaceholderText(tr("remux.chapter.filePlaceholder"))
        self.add_files_btn.setText(tr("remux.addFiles"))
        self.remove_input_btn.setText(tr("remux.removeInput"))
        self.move_up_btn.setText(tr("common.up"))
        self.move_down_btn.setText(tr("common.down"))
        self.output_btn.setText(tr("common.browse"))
        self.cover_btn.setText(tr("common.browse"))
        self.chapter_file_btn.setText(tr("common.browse"))
        self.chapter_file_clear_btn.setText(tr("common.clear"))
        if hasattr(self, "_chapter_toggle"):
            self._chapter_toggle.setText(tr(
                "remux.chapter.collapse" if self._chapter_toggle.isChecked()
                else "remux.chapter.expand"))
        self.start_btn.setText(tr("remux.start"))
        self.abort_btn.setText(tr("common.abort"))

        index = self.chapter_source_combo.currentIndex()
        self.chapter_source_combo.blockSignals(True)
        self.chapter_source_combo.clear()
        for key in ("input", "file"):
            self.chapter_source_combo.addItem(tr(f"remux.chapter.source.{key}"), key)
        if 0 <= index < self.chapter_source_combo.count():
            self.chapter_source_combo.setCurrentIndex(index)
        self.chapter_source_combo.blockSignals(False)

        index = self.chapter_format_combo.currentIndex()
        self.chapter_format_combo.blockSignals(True)
        self.chapter_format_combo.clear()
        for key in self.CHAPTER_FORMAT_KEYS:
            self.chapter_format_combo.addItem(tr(f"remux.chapter.format.{key}"), key)
        if 0 <= index < self.chapter_format_combo.count():
            self.chapter_format_combo.setCurrentIndex(index)
        self.chapter_format_combo.blockSignals(False)

        index = self.container_combo.currentIndex()
        self.container_combo.blockSignals(True)
        self.container_combo.clear()
        for key, label in self.CONTAINER_LABELS:
            self.container_combo.addItem(tr(f"remux.container.{key}"), key)
        if 0 <= index < self.container_combo.count():
            self.container_combo.setCurrentIndex(index)
        self.container_combo.blockSignals(False)

        self._set_probe_status()
        self._fill_track_table()
        self._sync_chapter_visibility()
        self._sync_cover_availability()
        self._refresh_chapters()

    def apply_theme(self, theme: str) -> None:
        self._theme = theme
        self.colors = palette(theme)
        self.start_btn.setIcon(svg_icon(ICONS["play"], self.colors["accent_text"], 16))
        self.setStyleSheet(build_stylesheet(theme))
