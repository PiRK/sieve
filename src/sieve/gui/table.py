"""A table that can be sorted and filtered, with one object for each row."""

from __future__ import annotations

from collections.abc import Callable, Hashable, Sequence
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    QSortFilterProxyModel,
    Qt,
)
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemDelegate,
    QAbstractItemView,
    QHeaderView,
    QMenu,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QWidget,
)

from .theme import colors

T = TypeVar("T")
Index = QModelIndex | QPersistentModelIndex
Role = Qt.ItemDataRole

SORT_ROLE = Role.UserRole
SEARCH_ROLE = Role.UserRole + 1


@dataclass(frozen=True)
class Column(Generic[T]):
    title: str
    text: Callable[[T], str]
    # What is compared to sort the rows. The text by default
    sort_key: Callable[[T], Any] | None = None
    align_right: bool = False
    # The name of one of our colors
    color: Callable[[T], str | None] | None = None
    icon: Callable[[T], QIcon] | None = None
    tooltip: Callable[[T], str] | None = None
    # Saves the text written by the user
    edit: Callable[[T, str], None] | None = None
    font: QFont | None = None
    # What is different in a long text is usually at its ends
    elide_middle: bool = False
    # None to take the remaining space
    width: int | None = 120


@dataclass(frozen=True)
class Action(Generic[T]):
    """An item of the context menu. Without text, it is a separator."""

    text: str = ""
    run: Callable[[T], object] | None = None
    is_enabled: Callable[[T], bool] = lambda _: True


class TableModel(QAbstractTableModel, Generic[T]):
    def __init__(
        self,
        columns: Sequence[Column[T]],
        key: Callable[[T], Hashable],
        search: Callable[[T], str],
    ):
        super().__init__()
        self.columns = columns
        self.key = key
        self._search = search
        self.rows: list[T] = []

    def set_rows(self, rows: list[T]) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent: Index | None = None) -> int:
        return 0 if parent and parent.isValid() else len(self.rows)

    def columnCount(self, parent: Index | None = None) -> int:
        return 0 if parent and parent.isValid() else len(self.columns)

    def headerData(
        self, section: int, orientation: Qt.Orientation, role: int = Role.DisplayRole
    ) -> Any:
        if orientation is not Qt.Orientation.Horizontal:
            return None
        column = self.columns[section]
        if role == Role.DisplayRole:
            return column.title
        if role == Role.TextAlignmentRole:
            return _alignment(column)
        return None

    def data(self, index: Index, role: int = Role.DisplayRole) -> Any:
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        column = self.columns[index.column()]
        if role in (Role.DisplayRole, Role.EditRole):
            return column.text(row)
        if role == SORT_ROLE:
            return (column.sort_key or column.text)(row)
        if role == SEARCH_ROLE:
            return self._search(row)
        if role == Role.TextAlignmentRole:
            return _alignment(column)
        if role == Role.ToolTipRole:
            if column.tooltip:
                return column.tooltip(row)
            return "Double click to edit" if column.edit else None
        if role == Role.ForegroundRole and column.color:
            name = column.color(row)
            return QColor(getattr(colors(), name)) if name else None
        if role == Role.DecorationRole and column.icon:
            return column.icon(row)
        if role == Role.FontRole:
            return column.font
        return None

    def flags(self, index: Index) -> Qt.ItemFlag:
        flags = super().flags(index)
        if index.isValid() and self.columns[index.column()].edit:
            flags |= Qt.ItemFlag.ItemIsEditable
        return flags

    def setData(self, index: Index, value: Any, role: int = Role.EditRole) -> bool:
        column = self.columns[index.column()]
        if role != Role.EditRole or column.edit is None:
            return False
        row = self.rows[index.row()]
        if value.strip() != column.text(row):
            column.edit(row, value.strip())
        return True


def _alignment(column: Column[Any]) -> Qt.AlignmentFlag:
    side = Qt.AlignmentFlag.AlignRight if column.align_right else Qt.AlignmentFlag(1)
    return side | Qt.AlignmentFlag.AlignVCenter


class _Proxy(QSortFilterProxyModel):
    """Sorts and filters the rows. All the words of the search must be found."""

    def __init__(self) -> None:
        super().__init__()
        self.words: list[str] = []
        self.accept: Callable[[Any], bool] = lambda _: True

    def update_filter(self) -> None:
        self.invalidateFilter()

    def filterAcceptsRow(self, source_row: int, source_parent: Index) -> bool:
        model = self.sourceModel()
        assert isinstance(model, TableModel)
        if not self.accept(model.rows[source_row]):
            return False
        if not self.words:
            return True
        text = model.index(source_row, 0).data(SEARCH_ROLE).lower()
        return all(word in text for word in self.words)

    def lessThan(self, left: Index, right: Index) -> bool:
        # Python objects can't be compared by Qt
        return bool(left.data(SORT_ROLE) < right.data(SORT_ROLE))


class _Delegate(QStyledItemDelegate):
    def __init__(self, columns: Sequence[Column[Any]], parent: QWidget):
        super().__init__(parent)
        self._columns = columns

    def initStyleOption(self, option: QStyleOptionViewItem, index: Index) -> None:
        super().initStyleOption(option, index)
        is_middle = self._columns[index.column()].elide_middle
        mode = Qt.TextElideMode
        # The type hints of PySide6 don't know this attribute
        option.textElideMode = (  # type: ignore[attr-defined]
            mode.ElideMiddle if is_middle else mode.ElideRight
        )


class Table(QTableView, Generic[T]):
    def __init__(
        self,
        columns: Sequence[Column[T]],
        key: Callable[[T], Hashable],
        search: Callable[[T], str],
        actions: Sequence[Action[T]],
        on_open: Callable[[T], object],
        sort_column: int = 0,
        descending: bool = False,
    ):
        super().__init__()
        self.source = TableModel(columns, key, search)
        self.proxy = _Proxy()
        self.proxy.setSourceModel(self.source)
        self.setModel(self.proxy)
        self._actions = actions
        self._on_open = on_open
        # Received while a label is edited
        self._waiting_rows: list[T] | None = None

        self.setSortingEnabled(True)
        order = Qt.SortOrder.DescendingOrder if descending else Qt.SortOrder(0)
        self.sortByColumn(sort_column, order)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.EditKeyPressed)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setItemDelegate(_Delegate(columns, self))
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(38)
        header = self.horizontalHeader()
        header.setHighlightSections(False)
        header.setMinimumSectionSize(90)
        for i, column in enumerate(columns):
            if column.width is None:
                header.setSectionResizeMode(i, QHeaderView.ResizeMode.Stretch)
            else:
                header.resizeSection(i, column.width)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)
        self.doubleClicked.connect(self._open_or_edit)

    # Rows

    def set_rows(self, rows: list[T]) -> None:
        """Replace the rows, and keep the selected one."""
        if self.state() == QAbstractItemView.State.EditingState:
            # Don't lose what the user is writing
            self._waiting_rows = rows
            return
        if rows == self.source.rows:
            # The labels are not in the rows, so they can still be different
            self.viewport().update()
            return
        selected = self.current_row()
        position = self.verticalScrollBar().value()
        self.source.set_rows(rows)
        if selected is not None:
            self.select(self.source.key(selected))
        self.verticalScrollBar().setValue(position)

    def closeEditor(
        self, editor: QWidget, hint: QAbstractItemDelegate.EndEditHint
    ) -> None:
        super().closeEditor(editor, hint)
        if self._waiting_rows is not None:
            rows, self._waiting_rows = self._waiting_rows, None
            self.set_rows(rows)

    def row_at(self, index: Index) -> T | None:
        if not index.isValid():
            return None
        return self.source.rows[self.proxy.mapToSource(index).row()]

    def current_row(self) -> T | None:
        return self.row_at(self.currentIndex())

    def visible_rows(self) -> list[T]:
        rows = (self.row_at(self.proxy.index(i, 0)) for i in range(self.count()))
        return [row for row in rows if row is not None]

    def count(self) -> int:
        return self.proxy.rowCount()

    def select(self, key: Hashable) -> bool:
        for i, row in enumerate(self.source.rows):
            if self.source.key(row) == key:
                index = self.proxy.mapFromSource(self.source.index(i, 0))
                self.setCurrentIndex(index)
                return index.isValid()
        return False

    # Filter

    def search(self, text: str) -> None:
        self.proxy.words = text.lower().split()
        self.proxy.update_filter()

    def set_filter(self, accept: Callable[[T], bool]) -> None:
        self.proxy.accept = accept
        self.proxy.update_filter()

    # Actions

    def edit_current(self) -> None:
        for i, column in enumerate(self.source.columns):
            if column.edit:
                self.edit(self.proxy.index(self.currentIndex().row(), i))

    def make_menu(self, row: T) -> QMenu:
        menu = QMenu(self)
        for action in self._actions:
            if action.run is None:
                menu.addSeparator()
                continue
            item = QAction(action.text, menu)
            item.setEnabled(action.is_enabled(row))
            item.triggered.connect(lambda _=False, run=action.run: run(row))
            menu.addAction(item)
        return menu

    def _show_menu(self, position: QPoint) -> None:
        row = self.row_at(self.indexAt(position))
        if row is None:
            return
        menu = self.make_menu(row)
        menu.exec(self.viewport().mapToGlobal(position))
        menu.deleteLater()

    def _open_or_edit(self, index: QModelIndex) -> None:
        if self.source.columns[index.column()].edit:
            self.edit(index)
        elif (row := self.row_at(index)) is not None:
            self._on_open(row)

    def keyPressEvent(self, event: Any) -> None:
        row = self.current_row()
        is_editing = self.state() == QAbstractItemView.State.EditingState
        if row is not None and not is_editing:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._on_open(row)
                return
            if event.matches(QKeySequence.StandardKey.Copy):
                # The first action that copies something is the main one
                for action in self._actions:
                    if action.run and action.text.startswith("Copy"):
                        action.run(row)
                        return
        super().keyPressEvent(event)
