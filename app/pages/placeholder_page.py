"""Placeholder page for modules that are planned but not yet implemented."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from ..i18n import tr
from ..theme import ICONS, palette, svg_icon


class PlaceholderPage(QWidget):

    def __init__(self, module: str, theme: str, parent=None):
        super().__init__(parent)
        self.module = module
        self.colors = palette(theme)
        self._label_keys: list[tuple[QLabel, str]] = []
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 28, 28, 28)
        root.setAlignment(Qt.AlignCenter)

        card = QFrame()
        card.setObjectName("card")
        card.setMaximumWidth(720)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(40, 36, 40, 36)
        layout.setSpacing(16)
        layout.setAlignment(Qt.AlignCenter)

        icon_label = QLabel()
        icon_label.setPixmap(
            svg_icon(ICONS[self.module], self.colors["accent"], 52).pixmap(QSize(52, 52))
        )
        icon_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(icon_label)

        badge = QLabel(tr("placeholder.planned"))
        badge.setObjectName("badge")
        badge.setAlignment(Qt.AlignCenter)
        self._label_keys.append((badge, "placeholder.planned"))
        layout.addWidget(badge)

        self.title = QLabel(tr(f"header.{self.module}.title"))
        self.title.setAlignment(Qt.AlignCenter)
        font = self.title.font()
        font.setPointSize(22)
        font.setBold(True)
        self.title.setFont(font)
        self._label_keys.append((self.title, f"header.{self.module}.title"))
        layout.addWidget(self.title)

        self.description = QLabel(tr(f"placeholder.{self.module}Desc"))
        self.description.setAlignment(Qt.AlignCenter)
        self.description.setWordWrap(True)
        self.description.setStyleSheet(f"color: {self.colors['text_dim']}; font-size: 13px;")
        self._label_keys.append((self.description, f"placeholder.{self.module}Desc"))
        layout.addWidget(self.description)

        divider = QFrame()
        divider.setObjectName("divider")
        divider.setFixedHeight(1)
        layout.addWidget(divider)

        roadmap = QLabel(tr("placeholder.roadmap"))
        roadmap.setObjectName("sectionTitle")
        roadmap.setAlignment(Qt.AlignCenter)
        self._label_keys.append((roadmap, "placeholder.roadmap"))
        layout.addWidget(roadmap)

        for key in ["placeholder.feature1", "placeholder.feature2", "placeholder.feature3", "placeholder.feature4"]:
            row = QHBoxLayout()
            check = QLabel("✓")
            check.setStyleSheet(f"color: {self.colors['accent']}; font-weight: bold; font-size: 15px;")
            row.addStretch(1)
            row.addWidget(check)
            text = QLabel(tr(key))
            text.setStyleSheet(f"color: {self.colors['text_dim']};")
            self._label_keys.append((text, key))
            row.addWidget(text)
            row.addStretch(1)
            layout.addLayout(row)

        self.note = QLabel(tr("placeholder.note"))
        self.note.setAlignment(Qt.AlignCenter)
        self.note.setWordWrap(True)
        self.note.setObjectName("hint")
        self._label_keys.append((self.note, "placeholder.note"))
        layout.addWidget(self.note)

        root.addWidget(card)

    def retranslate(self) -> None:
        for label, key in self._label_keys:
            label.setText(tr(key))

    def apply_theme(self, theme: str) -> None:
        self.colors = palette(theme)
        self.description.setStyleSheet(f"color: {self.colors['text_dim']}; font-size: 13px;")
        self.note.setStyleSheet(f"color: {self.colors['text_faint']};")
