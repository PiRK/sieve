"""Small widgets and helpers used in several places."""

from __future__ import annotations

from collections.abc import Callable

import qrcode
from PySide6.QtCore import QSize, Qt, QUrl
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontDatabase,
    QPainter,
    QPaintEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..params import MAINNET, Network
from .theme import colors, icon

EXPLORER_URL = "https://explorer.e.cash"


def label(text: str = "", name: str = "", wrap: bool = False) -> QLabel:
    """Make a label that never interprets its text. The name chooses its style."""
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setObjectName(name)
    widget.setWordWrap(wrap)
    return widget


def selectable(widget: QLabel) -> QLabel:
    widget.setTextInteractionFlags(
        Qt.TextInteractionFlag.TextSelectableByMouse
        | Qt.TextInteractionFlag.TextSelectableByKeyboard
    )
    return widget


def button(
    text: str,
    on_click: Callable[[], object],
    primary: bool = False,
    icon_name: str = "",
) -> QPushButton:
    widget = QPushButton(text)
    widget.setProperty("primary", primary)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    widget.clicked.connect(lambda: on_click())
    if icon_name:
        widget.setIcon(icon(icon_name))
    return widget


def card(spacing: int = 12, margin: int = 20) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(margin, margin, margin, margin)
    layout.setSpacing(spacing)
    return frame, layout


def row(*widgets: QWidget | None, spacing: int = 8) -> QHBoxLayout:
    """Put widgets next to each other. None is a space that stretches."""
    layout = QHBoxLayout()
    layout.setSpacing(spacing)
    for widget in widgets:
        if widget is None:
            layout.addStretch()
        else:
            layout.addWidget(widget)
    return layout


def mono_font() -> QFont:
    return QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)


def password_field(placeholder: str = "Password") -> QLineEdit:
    field = QLineEdit()
    field.setEchoMode(QLineEdit.EchoMode.Password)
    field.setPlaceholderText(placeholder)
    return field


def copy(text: str) -> None:
    QApplication.clipboard().setText(text)


def can_explore(network: Network) -> bool:
    return network == MAINNET


def explore(kind: str, value: str) -> None:
    """Show a transaction or an address on the web site of a block explorer."""
    QDesktopServices.openUrl(QUrl(f"{EXPLORER_URL}/{kind}/{value}"))


class QrCode(QWidget):
    """Always dark on white, as many readers need it."""

    MARGIN = 4

    def __init__(self, text: str = "", size: int = 222):
        super().__init__()
        self._size = size
        self._matrix: list[list[bool]] = []
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.set_text(text)

    def set_text(self, text: str) -> None:
        self._matrix = []
        if text:
            code = qrcode.QRCode(border=0)
            # Upper case is the same address, and makes a smaller code
            code.add_data(text if "?" in text else text.upper())
            self._matrix = code.get_matrix()
        self.setAccessibleName(f"QR code of {text}")
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(self._size, self._size)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("white"))
        painter.drawRoundedRect(self.rect(), 8, 8)
        if not self._matrix:
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        count = len(self._matrix)
        scale = min(self.width(), self.height()) // (count + 2 * self.MARGIN)
        left = (self.width() - count * scale) // 2
        top = (self.height() - count * scale) // 2
        painter.setBrush(QColor("black"))
        for y, line in enumerate(self._matrix):
            for x, dark in enumerate(line):
                if dark:
                    painter.drawRect(left + x * scale, top + y * scale, scale, scale)


class Banner(QFrame):
    """A message that needs the attention of the user, with an action."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("banner")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 8, 8, 8)
        self._icon = QLabel()
        self._text = label(wrap=True)
        self._layout = layout
        self._buttons: list[QPushButton] = []
        layout.addWidget(self._icon)
        layout.addWidget(self._text, 1)
        self.hide()

    @property
    def text(self) -> str:
        return self._text.text() if not self.isHidden() else ""

    def show_message(
        self, text: str, *actions: tuple[str, Callable[[], object]]
    ) -> None:
        self._icon.setPixmap(icon("warning", colors().warning).pixmap(20, 20))
        self._text.setText(text)
        for widget in self._buttons:
            self._layout.removeWidget(widget)
            widget.deleteLater()
        self._buttons = [button(name, action) for name, action in actions]
        for widget in self._buttons:
            self._layout.addWidget(widget)
        self.show()
