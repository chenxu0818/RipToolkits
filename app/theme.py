"""Modern tech-style dark/light theme and SVG icon helpers."""

from __future__ import annotations

import sys
from pathlib import Path
from string import Template

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

DARK = {
    "bg": "#0E1627",
    "surface": "#131B2E",
    "surface_alt": "#182239",
    "surface_hover": "#1E2A44",
    "border": "#26334D",
    "border_soft": "#1F2A40",
    "text": "#E8EEF9",
    "text_dim": "#9AAAC5",
    "text_faint": "#64748B",
    "accent": "#4F8CFF",
    "accent_hover": "#6BA0FF",
    "accent_soft": "#1B3055",
    "accent_text": "#FFFFFF",
    "success": "#34D399",
    "danger": "#F87171",
    "warning": "#FBBF24",
    "sidebar": "#0E1627",
    "nav_active": "#1A2A49",
    "nav_hover": "#172238",
    "table_header": "#162036",
    "table_alt": "#151E32",
    "input_bg": "#0E1627",
    "scrollbar": "#2B3A57",
    "shadow": "rgba(0,0,0,0.35)",
}

LIGHT = {
    "bg": "#FFFFFF",
    "surface": "#FFFFFF",
    "surface_alt": "#F7F9FE",
    "surface_hover": "#EDF3FF",
    "border": "#DDE5F2",
    "border_soft": "#EAF0F8",
    "text": "#1D293D",
    "text_dim": "#64748B",
    "text_faint": "#94A3B8",
    "accent": "#2563EB",
    "accent_hover": "#1D4ED8",
    "accent_soft": "#E6EFFF",
    "accent_text": "#FFFFFF",
    "success": "#059669",
    "danger": "#DC2626",
    "warning": "#D97706",
    "sidebar": "#FFFFFF",
    "nav_active": "#E8F0FF",
    "nav_hover": "#F3F7FF",
    "table_header": "#F5F8FD",
    "table_alt": "#FAFCFF",
    "input_bg": "#FFFFFF",
    "scrollbar": "#CBD5E1",
    "shadow": "rgba(15,23,42,0.10)",
}

_STYLESHEET = Template(
    """
QWidget {
    background: $bg;
    color: $text;
    font-family: "Segoe UI", "Microsoft YaHei UI", "PingFang SC", sans-serif;
    font-size: 13px;
}
QFrame#sidebar {
    background: $sidebar;
    border-right: 1px solid $border;
}
QFrame#topbar {
    background: $bg;
    border-bottom: 1px solid $border_soft;
}
QFrame#card, QFrame#section {
    background: $bg;
    border: 1px solid $border;
    border-radius: 12px;
}
QFrame#divider { background: $border_soft; }
QFrame#formCard { background: $bg; border: none; border-radius: 0; }
QFrame#formSection { background: transparent; border: 1px solid $border; border-radius: 10px; }
QLineEdit#formInput, QComboBox#formInput, QSpinBox#formInput, QDoubleSpinBox#formInput {
    background: $bg; border: 1px solid $border;
    border-radius: 6px; padding: 3px 10px; min-height: 20px; max-height: 20px;
}
QListWidget#formInputList {
    background: $input_bg; border: 1px solid $border; border-radius: 6px;
    padding: 2px 4px;
}
QListWidget#formInputList::item { padding: 2px 6px; }
QPushButton#formButton {
    background: $bg; border: 1px solid $border; border-radius: 6px;
    padding: 4px 9px; font-size: 11px; color: $text_dim;
}
QPushButton#formButton:hover { background: $surface_hover; color: $accent; border-color: $accent; }
QLabel#logoTitle {
    font-size: 17px; font-weight: 700; letter-spacing: 0.4px; color: $text;
}
QLabel#logoSub { font-size: 11px; color: $text_faint; }
QLabel#navSection {
    font-size: 10px; font-weight: 700; letter-spacing: 1.2px; color: $text_faint;
    padding: 10px 12px 4px 12px;
}
QLabel#pageTitle { font-size: 20px; font-weight: 700; color: $text; }
QLabel#pageSubtitle { font-size: 12px; color: $text_dim; }
QLabel#fieldLabel { font-size: 11px; font-weight: 600; color: $text_dim; }
QLabel#sectionTitle { font-size: 13px; font-weight: 700; color: $text; }
QLabel#hint { font-size: 11px; color: $text_faint; }
QLabel#badge {
    background: $accent_soft; color: $accent; border-radius: 10px;
    padding: 3px 9px; font-size: 10px; font-weight: 700;
}
QLabel#statusReady { color: $success; font-size: 11px; font-weight: 600; }
QLabel#statusIdle { color: $text_faint; font-size: 11px; }

QPushButton {
    background: $surface_alt; color: $text; border: 1px solid $border;
    border-radius: 8px; padding: 7px 13px; min-height: 18px;
}
QPushButton:hover { background: $surface_hover; border-color: $accent; }
QPushButton:pressed { background: $accent_soft; }
QPushButton:disabled { color: $text_faint; background: $surface; border-color: $border_soft; }
QPushButton#primary {
    background: $accent; color: $accent_text; border: 1px solid $accent;
    font-weight: 700; padding: 9px 18px;
}
QPushButton#primary:hover { background: $accent_hover; border-color: $accent_hover; }
QPushButton#primary:disabled { background: $border; color: $text_faint; border-color: $border; }
QPushButton#primaryStart {
    background: $accent; color: $accent_text; border: 1px solid $accent;
    font-weight: 700; padding: 9px 8px;
}
QPushButton#primaryStart:hover { background: $accent_hover; border-color: $accent_hover; }
QPushButton#primaryStart:disabled { background: $border; color: $text_faint; border-color: $border; }
QPushButton#nav {
    background: transparent; border: none; border-radius: 9px;
    text-align: left; padding: 10px 12px; font-size: 13px; font-weight: 600; color: $text_dim;
}
QPushButton#nav:hover { background: $nav_hover; color: $text; }
QPushButton#nav:checked { background: $nav_active; color: $accent; }
QPushButton#icon {
    background: transparent; border: 1px solid transparent; border-radius: 8px;
    padding: 6px; min-width: 30px;
}
QPushButton#icon:hover { background: $surface_hover; border-color: $border; }
QPushButton#small {
    background: $surface_alt; border: 1px solid $border; border-radius: 6px;
    padding: 4px 9px; font-size: 11px; color: $text_dim;
}
QPushButton#small:hover { color: $accent; border-color: $accent; }
QPushButton[danger="true"]:hover { border-color: $danger; color: $danger; }

QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QPlainTextEdit {
    background: $input_bg; color: $text; border: 1px solid $border;
    border-radius: 8px; padding: 7px 10px; selection-background-color: $accent;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QPlainTextEdit:focus {
    border-color: $accent;
}
QLineEdit:read-only { color: $text_dim; }
QLineEdit::placeholder { color: $text_faint; }
QComboBox { min-height: 18px; }
QComboBox::drop-down { border: none; background: transparent; width: 22px; }
QComboBox::down-arrow { image: url($arrow); width: 12px; height: 8px; }
QComboBox QAbstractItemView {
    background: $bg; color: $text; border: 1px solid $border;
    border-radius: 8px; padding: 4px; selection-background-color: $accent_soft;
}
QSpinBox::up-button, QDoubleSpinBox::up-button,
QSpinBox::down-button, QDoubleSpinBox::down-button { width: 16px; border: none; background: transparent; }
QPlainTextEdit { font-family: "Cascadia Mono", "Consolas", monospace; font-size: 11px; line-height: 140%; }

QCheckBox { color: $text_dim; spacing: 8px; }
QCheckBox::indicator {
    width: 16px; height: 16px; border-radius: 4px;
    border: 1px solid $border; background: $input_bg;
}
QCheckBox::indicator:checked { background: $accent; border-color: $accent; image: url($check); }

QTableView {
    background: $bg; alternate-background-color: $bg;
    border: 1px solid $border; border-radius: 10px;
    gridline-color: $border; selection-background-color: $accent_soft;
    selection-color: $text; padding: 0px;
}
QHeaderView::section {
    background: $table_header; color: $text_dim;
    border: none; border-right: 1px solid $border; border-bottom: 1px solid $border;
    padding: 5px 10px; font-size: 12px; font-weight: 700;
}
QHeaderView::section:last { border-right: none; }

QTabWidget::pane { border: none; background: transparent; }
QTabBar::tab {
    background: transparent; color: $text_dim; padding: 8px 16px;
    border-bottom: 2px solid transparent; font-weight: 600;
}
QTabBar::tab:selected { color: $accent; border-bottom-color: $accent; }
QTabBar::tab:hover { color: $text; }

QScrollBar:vertical { background: transparent; width: 9px; margin: 2px; }
QScrollBar::handle:vertical { background: $scrollbar; border-radius: 4px; min-height: 24px; }
QScrollBar::horizontal { background: transparent; height: 9px; margin: 2px; }
QScrollBar::handle:horizontal { background: $scrollbar; border-radius: 4px; min-width: 24px; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; width: 0; }

QSplitter::handle { background: $border_soft; }
QSplitter::handle:horizontal { width: 1px; }
QSplitter::handle:vertical { height: 1px; }

QToolTip {
    background: $surface_alt; color: $text; border: 1px solid $border;
    border-radius: 6px; padding: 6px 8px;
}
QMessageBox { background: $bg; }
"""
)


def build_stylesheet(theme: str) -> str:
    base = Path(getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parent.parent)
    check_mark = (base / "resources" / "check_mark.png").as_posix()
    arrow_name = "combo_arrow_dark.png" if theme == "dark" else "combo_arrow_light.png"
    palette = dict(DARK if theme == "dark" else LIGHT)
    palette["check"] = check_mark
    palette["arrow"] = (base / "resources" / arrow_name).as_posix()
    return _STYLESHEET.substitute(palette)


def palette(theme: str) -> dict:
    return DARK if theme == "dark" else LIGHT


def svg_icon(svg: str, color: str, size: int = 20) -> QIcon:
    """Render an SVG template (with `{color}`) into a crisp QIcon."""
    data = svg.replace("{color}", color).encode("utf-8")
    renderer = QSvgRenderer(QByteArray(data))
    ratio = 2
    pixmap = QPixmap(size * ratio, size * ratio)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(ratio)
    return QIcon(pixmap)


def _stroke(body: str, size: int = 24) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="0 0 24 24" fill="none" stroke="{{color}}" stroke-width="1.8" '
        f'stroke-linecap="round" stroke-linejoin="round">{body}</svg>'
    )


ICONS = {
    "reencode": _stroke(
        '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 9h18M8 5v4M14 5v4"/>'
        '<path d="M10 12.5l4 2.5-4 2.5z" fill="{color}" stroke="none"/>'
    ),
    "demux": _stroke(
        '<path d="M5 12h5M10 12l3-4h6M10 12l3 4h6"/>'
        '<path d="M19 6l2 2-2 2M19 14l2 2-2 2"/><circle cx="4" cy="12" r="1.5"/>'
    ),
    "remux": _stroke(
        '<path d="M3 7h5l4 5M3 17h5l4-5"/><path d="M12 12h8"/>'
        '<path d="M17 8l4 4-4 4"/><circle cx="21" cy="12" r="0"/>'
    ),
    "settings": _stroke(
        '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 00.3 1.9l.1.1-2 2-.1-.1a1.7 1.7 0 00-1.9-.3 1.7 1.7 0 00-1 1.5V21h-3v-.1a1.7 1.7 0 00-1-1.5 1.7 1.7 0 00-1.9.3l-.1.1-2-2 .1-.1a1.7 1.7 0 00.3-1.9 1.7 1.7 0 00-1.5-1H5v-3h.1a1.7 1.7 0 001.5-1 1.7 1.7 0 00-.3-1.9l-.1-.1 2-2 .1.1a1.7 1.7 0 001.9.3 1.7 1.7 0 001-1.5V5h3v.1a1.7 1.7 0 001 1.5 1.7 1.7 0 001.9-.3l.1-.1 2 2-.1.1a1.7 1.7 0 00-.3 1.9 1.7 1.7 0 001.5 1H21v3h-.1a1.7 1.7 0 00-1.5 1z"/>'
    ),
    "ptgen": _stroke(
        '<path d="M5 3h10l4 4v14H5z"/><path d="M15 3v4h4"/><path d="M8 11h8M8 14h8M8 17h5"/>'
    ),
    "play": _stroke('<path d="M7 4.5v15l12-7.5z" fill="{color}" stroke="none"/>'),
    "pause": _stroke(
        '<rect x="6" y="5" width="4" height="14" rx="1" fill="{color}" stroke="none"/>'
        '<rect x="14" y="5" width="4" height="14" rx="1" fill="{color}" stroke="none"/>'
    ),
    "stop": _stroke('<rect x="6" y="6" width="12" height="12" rx="2" fill="{color}" stroke="none"/>'),
    "trash": _stroke(
        '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5M14 11v5"/>'
    ),
    "folder": _stroke('<path d="M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v9a2 2 0 01-2 2H5a2 2 0 01-2-2z"/>'),
    "plus": _stroke('<path d="M12 5v14M5 12h14"/>'),
    "sun": _stroke(
        '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>'
    ),
    "moon": _stroke('<path d="M20 15.5A8 8 0 018.5 4 8 8 0 1020 15.5z"/>'),
    "globe": _stroke(
        '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a15 15 0 010 18M12 3a15 15 0 000 18"/>'
    ),
    "refresh": _stroke('<path d="M20 12a8 8 0 10-2.3 5.7M20 6v6h-6"/>'),
    "check": _stroke('<path d="M5 12l4 4L19 6"/>'),
    "spark": _stroke(
        '<path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/>'
        '<path d="M18 16l.7 2.3L21 19l-2.3.7L18 22l-.7-2.3L15 19l2.3-.7z"/>'
    ),
    "file": _stroke('<path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4"/>'),
}
