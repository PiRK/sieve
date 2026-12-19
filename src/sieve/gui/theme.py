"""Colors, style sheet and icons."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QIcon,
    QPainter,
    QPalette,
    QPixmap,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication


@dataclass(frozen=True)
class Colors:
    window: str
    sidebar: str
    card: str
    hover: str
    border: str
    text: str
    muted: str
    accent: str
    # Behind white text
    button: str
    button_hover: str
    selection: str
    positive: str
    negative: str
    warning: str
    warning_background: str


LIGHT = Colors(
    window="#f4f6f9",
    sidebar="#ffffff",
    card="#ffffff",
    hover="#eef2f7",
    border="#dfe4ec",
    text="#1b2430",
    muted="#667386",
    accent="#0a6ed1",
    button="#0a6ed1",
    button_hover="#095fb4",
    selection="#dcebfb",
    positive="#14804a",
    negative="#c0362c",
    warning="#8a5a00",
    warning_background="#fff4d9",
)

DARK = Colors(
    window="#12161c",
    sidebar="#181d25",
    card="#1c222b",
    hover="#242c37",
    border="#2c3541",
    text="#e7ecf3",
    muted="#93a0b3",
    accent="#3d94f0",
    button="#2374c6",
    button_hover="#2f84da",
    selection="#1f3d5e",
    positive="#4cc38a",
    negative="#f2766b",
    warning="#f0c060",
    warning_background="#3a2f16",
)


class Theme(Enum):
    SYSTEM = "system"
    LIGHT = "light"
    DARK = "dark"


_current = LIGHT


def colors() -> Colors:
    return _current


def apply_theme(app: QApplication, theme: Theme) -> None:
    global _current
    if theme is Theme.SYSTEM:
        scheme = QGuiApplication.styleHints().colorScheme()
        theme = Theme.DARK if scheme == Qt.ColorScheme.Dark else Theme.LIGHT
    _current = c = DARK if theme is Theme.DARK else LIGHT
    icon.cache_clear()

    palette = QPalette()
    for role, color in {
        QPalette.ColorRole.Window: c.window,
        QPalette.ColorRole.WindowText: c.text,
        QPalette.ColorRole.Base: c.card,
        QPalette.ColorRole.AlternateBase: c.hover,
        QPalette.ColorRole.Text: c.text,
        QPalette.ColorRole.Button: c.card,
        QPalette.ColorRole.ButtonText: c.text,
        QPalette.ColorRole.ToolTipBase: c.card,
        QPalette.ColorRole.ToolTipText: c.text,
        QPalette.ColorRole.PlaceholderText: c.muted,
        QPalette.ColorRole.Highlight: c.selection,
        QPalette.ColorRole.HighlightedText: c.text,
        QPalette.ColorRole.Link: c.accent,
        QPalette.ColorRole.Accent: c.accent,
    }.items():
        palette.setColor(role, QColor(color))
    for role in (
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
        QPalette.ColorRole.WindowText,
    ):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(c.muted))
    app.setPalette(palette)
    app.setStyleSheet(_style_sheet(c))


def _style_sheet(c: Colors) -> str:
    images = (Path(__file__).parent / "images").as_posix()
    return f"""
    QToolTip {{
        background: {c.card}; color: {c.text}; border: 1px solid {c.border};
        padding: 4px;
    }}
    #sidebar {{ background: {c.sidebar}; border-right: 1px solid {c.border}; }}
    #sidebar QToolButton {{
        border: none; border-radius: 8px; padding: 9px 12px; color: {c.muted};
        font-weight: 500; text-align: left;
    }}
    #sidebar QToolButton:hover {{ background: {c.hover}; color: {c.text}; }}
    #sidebar QToolButton:checked {{ background: {c.selection}; color: {c.text}; }}
    #sidebar QToolButton:focus {{ border: 1px solid {c.accent}; padding: 8px 11px; }}
    #walletName {{ font-weight: 600; }}
    #card {{
        background: {c.card}; border: 1px solid {c.border}; border-radius: 10px;
    }}
    #balance {{ font-size: 26pt; font-weight: 600; }}
    #unit {{ font-size: 13pt; color: {c.muted}; }}
    #title {{ font-size: 16pt; font-weight: 600; }}
    #muted {{ color: {c.muted}; }}
    #error {{ color: {c.negative}; }}
    #warning {{ color: {c.warning}; }}
    #banner {{
        background: {c.warning_background}; border: 1px solid {c.warning};
        border-radius: 8px;
    }}
    #banner QLabel {{ color: {c.warning}; }}
    #word {{
        background: {c.hover}; border: 1px solid {c.border}; border-radius: 6px;
        padding: 6px 10px;
    }}

    QLineEdit, QPlainTextEdit, QComboBox, QDateEdit, QSpinBox,
    QDoubleSpinBox {{
        background: {c.card}; border: 1px solid {c.border}; border-radius: 6px;
        padding: 6px 8px; min-height: 20px; selection-background-color: {c.button};
        selection-color: white;
    }}
    QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QDateEdit:focus,
    QSpinBox:focus, QDoubleSpinBox:focus {{ border: 1px solid {c.accent}; }}
    QLineEdit:disabled, QDateEdit:disabled, QSpinBox:disabled {{ color: {c.muted}; }}
    QComboBox::drop-down, QDateEdit::drop-down {{ border: none; width: 26px; }}
    QComboBox::down-arrow, QDateEdit::down-arrow {{
        image: url("{images}/arrow.svg"); width: 12px; height: 12px;
    }}
    QComboBox QAbstractItemView {{
        background: {c.card}; border: 1px solid {c.border}; outline: none;
        selection-background-color: {c.selection}; selection-color: {c.text};
    }}

    QCheckBox, QRadioButton {{ spacing: 8px; }}
    QCheckBox::indicator, QRadioButton::indicator {{
        width: 16px; height: 16px; background: {c.card}; border: 1px solid {c.muted};
    }}
    QCheckBox::indicator {{ border-radius: 4px; }}
    QRadioButton::indicator {{ border-radius: 9px; }}
    QCheckBox::indicator:focus, QRadioButton::indicator:focus {{
        border: 1px solid {c.accent};
    }}
    QCheckBox::indicator:checked {{
        background: {c.button}; border: 1px solid {c.button};
        image: url("{images}/check.svg");
    }}
    QRadioButton::indicator:checked {{
        width: 8px; height: 8px; background: white; border: 5px solid {c.button};
    }}

    QPushButton {{
        background: {c.card}; border: 1px solid {c.border}; border-radius: 6px;
        padding: 7px 16px; font-weight: 500; min-height: 20px;
    }}
    QPushButton:hover {{ background: {c.hover}; }}
    QPushButton:focus {{ border: 1px solid {c.accent}; }}
    QPushButton:disabled {{ color: {c.muted}; background: {c.window}; }}
    QPushButton[primary="true"] {{
        background: {c.button}; border: 1px solid {c.button}; color: white;
    }}
    QPushButton[primary="true"]:hover, QPushButton[primary="true"]:focus {{
        background: {c.button_hover};
    }}
    QPushButton[primary="true"]:disabled {{
        background: {c.border}; border: 1px solid {c.border}; color: {c.muted};
    }}

    QTableView {{
        background: {c.card}; border: 1px solid {c.border}; border-radius: 10px;
        gridline-color: transparent; outline: none;
        selection-background-color: {c.selection}; selection-color: {c.text};
    }}
    QTableView::item {{
        padding: 0 8px; border: none; border-bottom: 1px solid {c.hover};
    }}
    QTableView::item:selected {{ background: {c.selection}; }}
    QTableView QLineEdit {{ padding: 0 6px; min-height: 0; border-radius: 0; }}
    QHeaderView {{ background: transparent; border: none; }}
    QHeaderView::section {{
        background: transparent; color: {c.muted}; border: none;
        border-bottom: 1px solid {c.border}; padding: 8px; font-weight: 600;
    }}
    QTableCornerButton::section {{ background: transparent; border: none; }}

    QMenuBar {{ background: {c.sidebar}; border-bottom: 1px solid {c.border}; }}
    QMenuBar::item {{ padding: 6px 10px; background: transparent; }}
    QMenuBar::item:selected {{ background: {c.hover}; }}
    QMenu {{
        background: {c.card}; border: 1px solid {c.border}; padding: 4px;
    }}
    QMenu::item {{ padding: 6px 24px 6px 12px; border-radius: 4px; }}
    QMenu::item:selected {{ background: {c.selection}; }}
    QMenu::item:disabled {{ color: {c.muted}; }}
    QMenu::separator {{ height: 1px; background: {c.border}; margin: 4px 8px; }}

    QProgressBar {{
        background: {c.border}; border: none; border-radius: 3px; max-height: 6px;
        min-height: 6px;
    }}
    QProgressBar::chunk {{ background: {c.accent}; border-radius: 3px; }}

    QScrollArea {{ border: none; background: transparent; }}
    QScrollArea > QWidget > QWidget {{ background: transparent; }}
    QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
    QScrollBar::handle:vertical {{
        background: {c.border}; border-radius: 3px; min-height: 30px;
    }}
    QScrollBar::handle:vertical:hover {{ background: {c.muted}; }}
    QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
    QScrollBar::handle:horizontal {{
        background: {c.border}; border-radius: 3px; min-width: 30px;
    }}
    QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
    QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
    """


# Drawn in a square of 24 pixels, with lines of 2 pixels
_ICONS = {
    "history": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "send": '<path d="M7 17 17 7M9 7h8v8"/>',
    "receive": '<path d="M17 7 7 17M15 17H7V9"/>',
    "addresses": '<rect x="4" y="3" width="16" height="18" rx="2"/>'
    '<path d="M8 8h8M8 12h8M8 16h5"/>',
    "coins": '<ellipse cx="12" cy="6" rx="7" ry="3"/>'
    '<path d="M5 6v6c0 1.7 3.1 3 7 3s7-1.3 7-3V6"/>'
    '<path d="M5 12v6c0 1.7 3.1 3 7 3s7-1.3 7-3v-6"/>',
    "confirmed": '<circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/>',
    "pending": '<circle cx="12" cy="12" r="9" stroke-dasharray="4 3"/>'
    '<path d="M12 8v4l2 2"/>',
    "locked": '<rect x="5" y="11" width="14" height="9" rx="2"/>'
    '<path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
    "copy": '<rect x="9" y="9" width="11" height="11" rx="2"/>'
    '<path d="M5 15H4V4h11v1"/>',
    "search": '<circle cx="11" cy="11" r="6"/><path d="m20 20-4.5-4.5"/>',
    "node": '<rect x="4" y="4" width="16" height="6" rx="2"/>'
    '<rect x="4" y="14" width="16" height="6" rx="2"/><path d="M8 7h.01M8 17h.01"/>',
    "warning": '<path d="M12 4 2.5 20h19L12 4zM12 10v4M12 17h.01"/>',
}

# A sieve: what we look for goes through, the rest stays
_LOGO = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
<stop offset="0" stop-color="#2f9bff"/><stop offset="1" stop-color="#0a4fb0"/>
</linearGradient></defs>
<rect width="64" height="64" rx="15" fill="url(#g)"/>
<path d="M12 22h40l-3 8a18.5 18.5 0 0 1-34 0z" fill="#fff"/>
<g fill="#0a6ed1"><circle cx="22" cy="28" r="2"/><circle cx="29" cy="28" r="2"/>
<circle cx="36" cy="28" r="2"/><circle cx="43" cy="28" r="2"/>
<circle cx="25.5" cy="34" r="2"/><circle cx="32" cy="34" r="2"/>
<circle cx="39" cy="34" r="2"/></g>
<circle cx="32" cy="50" r="4" fill="#ffd257"/>
<g fill="#fff" opacity=".75"><circle cx="23" cy="14" r="3"/>
<circle cx="32" cy="12" r="3"/><circle cx="41" cy="14" r="3"/></g></svg>"""


@lru_cache(maxsize=100)
def icon(name: str, color: str | None = None) -> QIcon:
    """Return one of our icons, in the color of the muted text by default."""
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        f'stroke="{color or colors().muted}" stroke-width="2" stroke-linecap="round" '
        f'stroke-linejoin="round">{_ICONS[name]}</svg>'
    )
    return _render(svg, (16, 20, 32, 48))


def logo() -> QIcon:
    return _render(_LOGO, (16, 32, 48, 64, 128, 256))


def _render(svg: str, sizes: tuple[int, ...]) -> QIcon:
    renderer = QSvgRenderer(QByteArray(svg.encode()))
    result = QIcon()
    for size in sizes:
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        renderer.render(painter, QRectF(0, 0, size, size))
        painter.end()
        result.addPixmap(pixmap)
    return result
