"""Shared widgets carrying project-wide interaction rules."""

from __future__ import annotations

from PySide6.QtWidgets import QComboBox, QDoubleSpinBox, QSpinBox


class NoWheelComboBox(QComboBox):
    """Dropdown that never changes selection when the mouse wheel is used.

    Project convention: every dropdown in RipToolkits must use this class.
    Scrolling the mouse wheel over a closed combo box used to change its
    value by accident; open the popup and click an item to choose instead.
    """

    def wheelEvent(self, event) -> None:
        event.ignore()


class NoWheelSpinBox(QSpinBox):
    """Integer input that never changes value when the mouse wheel is used.

    Project convention: every numeric input in RipToolkits must use
    ``NoWheelSpinBox`` or ``NoWheelDoubleSpinBox`` so scrolling the page over
    a number field cannot change it by accident. Type a value or use the
    arrow buttons instead.
    """

    def wheelEvent(self, event) -> None:
        event.ignore()


class NoWheelDoubleSpinBox(QDoubleSpinBox):
    """Floating-point variant of :class:`NoWheelSpinBox`."""

    def wheelEvent(self, event) -> None:
        event.ignore()
