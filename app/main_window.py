"""Main window: sidebar navigation, top bar and page coordination."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QIcon
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QStackedWidget,
    QApplication,
    QVBoxLayout,
    QWidget,
)

from .core.runner import JobRunner
from .i18n import LANGUAGES, i18n, tr
from .pages.demux_page import DemuxPage
from .pages.ptgen_page import PtgenPage
from .pages.reencode_page import ReencodePage
from .pages.remux_page import RemuxPage
from .pages.settings_page import SettingsPage
from .runtime_log import log_runtime
from .settings import resource_dir
from .theme import ICONS, build_stylesheet, palette, svg_icon
from .version import APP_VERSION_TAG
from .widgets import NoWheelComboBox, ask_yes_no


class MainWindow(QMainWindow):
    PAGES = ["reencode", "demux", "remux", "ptgen", "settings"]

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.runner = JobRunner(
            settings.ffmpeg, settings.x264, settings.x265,
            settings.vspipe, parent=self,
        )
        self.setWindowTitle(tr("app.name"))
        icon_path = resource_dir() / "resources" / "app_icon.ico"
        if icon_path.is_file():
            self.setWindowIcon(QIcon(str(icon_path)))
        self.setFixedSize(1360, 860)

        central = QWidget()
        central.setObjectName("central")
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.setCentralWidget(central)

        self.sidebar = self._build_sidebar()
        layout.addWidget(self.sidebar)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        self.topbar = self._build_topbar()
        content_layout.addWidget(self.topbar)
        self.stack = QStackedWidget()
        content_layout.addWidget(self.stack)
        layout.addWidget(content)

        self._build_pages()
        self._connect_signals()
        self._update_marker = ""
        self._closing = False
        self.apply_theme(settings.theme)
        self.retranslate()
        self._navigate(0)
        self.settings_page.updateFound.connect(self._on_update_found)
        # Defer until the event loop is idle so startup stays instant and the
        # network check never blocks the first paint.
        QTimer.singleShot(800, self.settings_page.check_background)

    def _build_sidebar(self) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(200)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(12, 18, 12, 14)
        layout.setSpacing(6)

        brand = QHBoxLayout()
        brand.setSpacing(10)
        icon = QLabel()
        icon.setPixmap(svg_icon(ICONS["spark"], palette(self.settings.theme)["accent"], 30).pixmap(QSize(30, 30)))
        brand.addWidget(icon)
        texts = QVBoxLayout()
        texts.setSpacing(1)
        self.logo_title = QLabel(tr("app.name"))
        self.logo_title.setObjectName("logoTitle")
        self.logo_sub = QLabel(tr("app.tagline"))
        self.logo_sub.setObjectName("logoSub")
        texts.addWidget(self.logo_title)
        texts.addWidget(self.logo_sub)
        brand.addLayout(texts)
        layout.addLayout(brand)
        layout.addSpacing(28)

        nav_label = QLabel(tr("nav.section"))
        nav_label.setObjectName("navSection")
        layout.addWidget(nav_label)
        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_buttons: list[QPushButton] = []
        for index, page in enumerate(self.PAGES[:4]):
            button = QPushButton(f"  {tr(f'nav.{page}')}")
            button.setObjectName("nav")
            button.setCheckable(True)
            button.setIcon(svg_icon(ICONS[page], palette(self.settings.theme)["text_dim"], 19))
            button.setIconSize(QSize(19, 19))
            self.nav_group.addButton(button, index)
            self.nav_buttons.append(button)
            layout.addWidget(button)

        system_label = QLabel(tr("nav.sectionSystem"))
        system_label.setObjectName("navSection")
        self.system_label = system_label
        layout.addWidget(system_label)
        settings_button = QPushButton(f"  {tr('nav.settings')}")
        settings_button.setObjectName("nav")
        settings_button.setCheckable(True)
        settings_button.setIcon(svg_icon(ICONS["settings"], palette(self.settings.theme)["text_dim"], 19))
        settings_button.setIconSize(QSize(19, 19))
        self.nav_group.addButton(settings_button, 4)
        self.nav_buttons.append(settings_button)
        layout.addWidget(settings_button)
        self._nav_labels = [nav_label, system_label]

        layout.addStretch(1)
        status_card = QFrame()
        status_card.setObjectName("section")
        status_layout = QVBoxLayout(status_card)
        status_layout.setContentsMargins(13, 12, 13, 12)
        status_layout.setSpacing(5)
        self.status_dot = QLabel("●")
        self.status_dot.setStyleSheet(f"color: {palette(self.settings.theme)['success']}; font-size: 12px;")
        self.status_text = QLabel(tr("nav.ready"))
        self.status_text.setObjectName("statusReady")
        self.version_label = QLabel(f"{tr('header.version')} {APP_VERSION_TAG}")
        self.version_label.setObjectName("logoSub")
        status_layout.addWidget(self.status_dot)
        status_layout.addWidget(self.status_text)
        status_layout.addWidget(self.version_label)
        layout.addWidget(status_card)
        return sidebar

    def _build_topbar(self) -> QFrame:
        topbar = QFrame()
        topbar.setObjectName("topbar")
        topbar.setFixedHeight(54)
        layout = QHBoxLayout(topbar)
        layout.setContentsMargins(26, 6, 24, 6)
        layout.setSpacing(14)

        texts = QVBoxLayout()
        texts.setSpacing(0)
        self.page_title = QLabel()
        self.page_title.setObjectName("pageTitle")
        self.page_subtitle = QLabel()
        self.page_subtitle.setObjectName("pageSubtitle")
        texts.addWidget(self.page_title)
        texts.addWidget(self.page_subtitle)
        layout.addLayout(texts)
        layout.addStretch(1)

        language_icon = QLabel()
        language_icon.setPixmap(svg_icon(ICONS["globe"], palette(self.settings.theme)["text_dim"], 17).pixmap(QSize(17, 17)))
        layout.addWidget(language_icon)
        self.language_combo = NoWheelComboBox()
        self.language_combo.setFixedWidth(96)
        for code, name in LANGUAGES:
            self.language_combo.addItem(name, code)
        layout.addWidget(self.language_combo)

        self.theme_button = QPushButton()
        self.theme_button.setObjectName("icon")
        self.theme_button.setToolTip(tr("header.theme.dark"))
        self.theme_button.clicked.connect(self._toggle_theme)
        layout.addWidget(self.theme_button)
        return topbar

    def _build_pages(self) -> None:
        self.reencode_page = ReencodePage(self.settings, self.runner, self.settings.theme, self)
        self.stack.addWidget(self.reencode_page)
        self.demux_page = DemuxPage(self.settings, self.settings.theme, self)
        self.stack.addWidget(self.demux_page)
        self.remux_page = RemuxPage(self.settings, self.settings.theme, self)
        self.stack.addWidget(self.remux_page)
        self.ptgen_page = PtgenPage(self.settings, self.settings.theme, self)
        self.stack.addWidget(self.ptgen_page)
        self.settings_page = SettingsPage(self.settings, self.settings.theme, self)
        self.stack.addWidget(self.settings_page)

    def _connect_signals(self) -> None:
        self.nav_group.idClicked.connect(self._navigate)
        self.language_combo.currentIndexChanged.connect(self._on_language_changed)
        i18n().languageChanged.connect(self.retranslate)
        self.settings_page.themeChanged.connect(self.apply_theme)
        self.reencode_page.messageChanged.connect(self._set_status)
        self.demux_page.messageChanged.connect(self._set_status)
        self.remux_page.messageChanged.connect(self._set_status)
        self.ptgen_page.messageChanged.connect(self._set_status)
        self.runner.jobChanged.connect(self._on_job_changed)

    def _navigate(self, index: int) -> None:
        if index < 0 or index >= self.stack.count():
            return
        self.stack.setCurrentIndex(index)
        if index < len(self.nav_buttons):
            self.nav_buttons[index].setChecked(True)
        page = self.PAGES[index]
        self.page_title.setText(tr(f"header.{page}.title"))
        subtitle = tr(f"header.{page}.subtitle")
        self.page_subtitle.setText(subtitle)
        self.page_subtitle.setVisible(bool(subtitle))

    def _on_update_found(self, version: str) -> None:
        """Badge the Settings navigation entry when a new release is found."""
        self._update_marker = version
        self._apply_nav_labels()

    def _apply_nav_labels(self) -> None:
        for button, page in zip(self.nav_buttons, self.PAGES):
            marker = " •" if page == "settings" and self._update_marker else ""
            button.setText(f"  {tr(f'nav.{page}')}{marker}")

    def _on_language_changed(self) -> None:
        code = self.language_combo.currentData()
        if not code:
            return
        self.settings.language = code
        self.settings.sync()
        i18n().set_language(code)
        log_runtime("settings.language.changed", language=code)
        target = self.settings_page.language_combo.findData(code)
        if target >= 0:
            self.settings_page.language_combo.blockSignals(True)
            self.settings_page.language_combo.setCurrentIndex(target)
            self.settings_page.language_combo.blockSignals(False)

    def _toggle_theme(self) -> None:
        new_theme = "light" if self.settings.theme == "dark" else "dark"
        self.settings.theme = new_theme
        self.settings.sync()
        log_runtime("settings.theme.changed", theme=new_theme)
        target = self.settings_page.theme_combo.findData(new_theme)
        if target >= 0:
            self.settings_page.theme_combo.blockSignals(True)
            self.settings_page.theme_combo.setCurrentIndex(target)
            self.settings_page.theme_combo.blockSignals(False)
        self.apply_theme(new_theme)

    def _on_job_changed(self, job) -> None:
        if job.status == "running":
            self._set_status(tr("reencode.status.running"), "accent")
        elif job.status == "finished":
            self._set_status(tr("reencode.status.finished"), "success")
        elif job.status == "failed":
            self._set_status(tr("reencode.status.failed"), "error")
        elif job.status == "aborted":
            self._set_status(tr("reencode.status.aborted"), "warning")

    def _set_status(self, text: str, kind: str) -> None:
        colors = palette(self.settings.theme)
        self.status_text.setText(text or tr("nav.ready"))
        color = colors.get("accent" if kind == "info" else kind, colors["text_dim"])
        self.status_text.setStyleSheet(f"color: {color}; font-size: 11px; font-weight: 600;")
        self.status_dot.setStyleSheet(f"color: {color}; font-size: 12px;")

    def apply_theme(self, theme: str) -> None:
        self.settings.theme = theme
        colors = palette(theme)
        self.setStyleSheet(build_stylesheet(theme))
        self.theme_button.setIcon(
            svg_icon(ICONS["sun"] if theme == "dark" else ICONS["moon"], colors["text_dim"], 18)
        )
        self.theme_button.setToolTip(tr("header.theme.light" if theme == "dark" else "header.theme.dark"))
        self.logo_title.setStyleSheet(f"color: {colors['text']};")
        self.status_dot.setStyleSheet(f"color: {colors['success']}; font-size: 12px;")
        for button, page in zip(self.nav_buttons, self.PAGES):
            button.setIcon(svg_icon(ICONS[page], colors["accent"] if button.isChecked() else colors["text_dim"], 19))
        self.reencode_page.apply_theme(theme)
        self.demux_page.apply_theme(theme)
        self.remux_page.apply_theme(theme)
        self.ptgen_page.apply_theme(theme)
        self.settings_page.apply_theme(theme)
        self._set_status(self.status_text.text(), "info")

    def retranslate(self) -> None:
        self.setWindowTitle(tr("app.name"))
        self.logo_title.setText(tr("app.name"))
        self.logo_sub.setText(tr("app.tagline"))
        self._nav_labels[0].setText(tr("nav.section"))
        self._nav_labels[1].setText(tr("nav.sectionSystem"))
        self._apply_nav_labels()
        self.status_text.setText(tr("nav.ready"))
        self.version_label.setText(f"{tr('header.version')} {APP_VERSION_TAG}")
        index = self.stack.currentIndex()
        self._navigate(index)
        self.reencode_page.retranslate()
        self.demux_page.retranslate()
        self.remux_page.retranslate()
        self.ptgen_page.retranslate()
        self.settings_page.retranslate()
        self.language_combo.blockSignals(True)
        target = self.language_combo.findData(i18n().language)
        if target >= 0:
            self.language_combo.setCurrentIndex(target)
        self.language_combo.blockSignals(False)

    def activate_window(self) -> None:
        """Bring the existing window to the front on a second launch."""
        self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()
        QApplication.alert(self, 0)

    def shutdown_tasks(self) -> None:
        """Abort every live job synchronously before exit or update relaunch."""
        for runner in (self.runner, self.demux_page.runner, self.remux_page.runner):
            try:
                runner.shutdown()
            except Exception as exc:
                log_runtime("app.shutdown.runnerFailed", level="ERROR", reason=exc)

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._closing and any(
            runner.has_active()
            for runner in (self.runner, self.demux_page.runner, self.remux_page.runner)
        ):
            if not ask_yes_no(self, tr("common.closeActiveTitle"), tr("common.closeActiveAsk")):
                event.ignore()
                return
        self._closing = True
        self.shutdown_tasks()
        self.reencode_page.persist_queue()
        self.demux_page.persist_queue()
        self.settings.sync()
        super().closeEvent(event)
