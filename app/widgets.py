"""Shared widgets carrying project-wide interaction rules."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialogButtonBox,
    QDoubleSpinBox,
    QLineEdit,
    QMessageBox,
    QSpinBox,
)

from .i18n import tr
from .settings import normalise_path  # PATH CONVENTION: normalise every path here.


def _center_message_buttons(box: QMessageBox) -> None:
    """Centre the standard button row of a QMessageBox."""
    row = box.findChild(QDialogButtonBox)
    if row is not None:
        row.setCenterButtons(True)


def ask_yes_no(parent, title: str, text: str, default_no: bool = True) -> bool:
    """Localised Yes/No confirmation with centred, translated buttons."""
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    box.setIcon(QMessageBox.Question)
    box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
    box.button(QMessageBox.Yes).setText(tr("common.yes"))
    box.button(QMessageBox.No).setText(tr("common.no"))
    box.setDefaultButton(QMessageBox.No if default_no else QMessageBox.Yes)
    _center_message_buttons(box)
    return box.exec() == QMessageBox.Yes


def show_warning(parent, title: str, text: str) -> None:
    """Localised warning dialog with a centred, translated OK button."""
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    box.setIcon(QMessageBox.Warning)
    box.setStandardButtons(QMessageBox.Ok)
    box.button(QMessageBox.Ok).setText(tr("common.ok"))
    box.setDefaultButton(QMessageBox.Ok)
    _center_message_buttons(box)
    box.exec()



class FileDropLineEdit(QLineEdit):
    """Text field that accepts a file dragged in from Explorer."""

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
            path = normalise_path(urls[0].toLocalFile())
            if path:
                self.setText(path)
                self.fileDropped.emit(path)
                event.acceptProposedAction()
                return
        super().dropEvent(event)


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
