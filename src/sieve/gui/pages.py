"""The pages of the main window."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Generic, TypeVar

from PySide6.QtCore import QLocale, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QStackedLayout,
    QVBoxLayout,
    QWidget,
)

from ..serialize import hash_to_hex
from ..text import (
    PaymentRequest,
    format_amount,
    format_xec,
    parse_payment_request,
    parse_xec,
)
from ..wallet import (
    DEFAULT_FEE_RATE,
    MAX_FEE_RATE,
    RECEIVE,
    AddressInfo,
    Coin,
    CoinStatus,
    HistoryEntry,
    PaymentError,
    UnsignedPayment,
    Wallet,
)
from .table import Action, Column, Table
from .theme import colors, icon
from .widgets import (
    QrCode,
    button,
    can_explore,
    card,
    copy,
    explore,
    label,
    mono_font,
    row,
    selectable,
)

if TYPE_CHECKING:
    from .main_window import MainWindow

T = TypeVar("T")


def format_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")


class Page(QWidget):
    title = ""
    icon_name = ""

    def __init__(self, window: MainWindow):
        super().__init__()
        self.window_ = window
        self.layout_ = QVBoxLayout(self)
        self.layout_.setContentsMargins(0, 0, 0, 0)
        self.layout_.setSpacing(12)

    @property
    def wallet(self) -> Wallet:
        return self.window_.wallet

    def refresh(self) -> None:
        """Show the current state of the wallet."""

    def focus(self) -> None:
        """Give the focus to the main widget of the page."""


class TablePage(Page, Generic[T]):
    """A table with a search field."""

    placeholder = ""
    empty_text = ""
    sort_column = 0
    descending = False

    def __init__(self, window: MainWindow):
        super().__init__(window)
        self.search = QLineEdit()
        self.search.setPlaceholderText(self.placeholder)
        self.search.setClearButtonEnabled(True)
        self.search.setMaximumWidth(380)
        self.summary = label(name="muted")
        self.toolbar = QHBoxLayout()
        self.toolbar.addWidget(self.search, 1)
        self.toolbar.addStretch()
        self.toolbar.addWidget(self.summary)
        self.layout_.addLayout(self.toolbar)

        self.table: Table[T] = Table(
            self.columns(),
            self.key,
            self.search_text,
            self.row_actions(),
            self.open,
            self.sort_column,
            self.descending,
        )
        self._empty = label(name="muted", wrap=True)
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._stack = QStackedLayout()
        self._stack.addWidget(self.table)
        self._stack.addWidget(self._empty)
        self.layout_.addLayout(self._stack, 1)
        self.search.textChanged.connect(self._filter)

    def columns(self) -> Sequence[Column[T]]:
        raise NotImplementedError

    def row_actions(self) -> Sequence[Action[T]]:
        raise NotImplementedError

    def key(self, item: T) -> bytes | str:
        raise NotImplementedError

    def search_text(self, item: T) -> str:
        raise NotImplementedError

    def open(self, item: T) -> None:
        raise NotImplementedError

    def set_rows(self, rows: list[T]) -> None:
        self.table.set_rows(rows)
        self.update_summary()

    def focus(self) -> None:
        self.table.setFocus()

    def _filter(self, text: str) -> None:
        self.table.search(text)
        self.update_summary()

    def update_summary(self) -> None:
        shown, total = self.table.count(), len(self.table.source.rows)
        self._stack.setCurrentIndex(0 if shown else 1)
        self._empty.setText("Nothing matches this search" if total else self.empty_text)
        self.summary.setText(self.summarize(self.table.visible_rows()))

    def summarize(self, rows: list[T]) -> str:
        return ""


# History


@dataclass(frozen=True)
class HistoryRow:
    entry: HistoryEntry
    position: int
    # UNIX time of the block, if we have its header
    time: float
    balance: int

    @property
    def txid(self) -> str:
        return hash_to_hex(self.entry.txid)


class HistoryPage(TablePage[HistoryRow]):
    title = "History"
    icon_name = "history"
    placeholder = "Search a label, address, amount or transaction"
    empty_text = (
        "No transactions yet\n\nPayments are shown here when they are in a block."
    )
    sort_column = 1
    descending = True

    def columns(self) -> Sequence[Column[HistoryRow]]:
        return [
            Column(
                "Status",
                self._status,
                lambda r: r.position,
                icon=self._icon,
                tooltip=self._status_tooltip,
                width=135,
            ),
            Column(
                "Date", lambda r: format_time(r.time), lambda r: r.position, width=150
            ),
            Column(
                "Label",
                lambda r: self.wallet.tx_label(r.entry.txid),
                edit=self._set_label,
                width=None,
            ),
            Column(
                "Amount (XEC)",
                lambda r: (
                    f"{'+' * (r.entry.delta_sats > 0)}"
                    f"{format_amount(r.entry.delta_sats)}"
                ),
                lambda r: r.entry.delta_sats,
                align_right=True,
                color=lambda r: "positive" if r.entry.delta_sats > 0 else "negative",
                width=170,
            ),
            Column(
                "Balance (XEC)",
                lambda r: format_amount(r.balance),
                lambda r: r.balance,
                align_right=True,
                width=170,
            ),
        ]

    def row_actions(self) -> Sequence[Action[HistoryRow]]:
        return [
            Action("Details…", self.open),
            Action("Edit label", lambda _: self.table.edit_current()),
            Action(),
            Action("Copy transaction ID", lambda r: copy(r.txid)),
            Action("Copy amount", lambda r: copy(_plain(r.entry.delta_sats))),
            Action("Copy raw transaction", self._copy_raw),
            Action(),
            Action(
                "View on explorer.e.cash",
                lambda r: explore("tx", r.txid),
                lambda _: can_explore(self.wallet.network),
            ),
        ]

    def key(self, item: HistoryRow) -> bytes:
        return item.entry.txid

    def open(self, item: HistoryRow) -> None:
        self.window_.show_transaction(item.entry.txid)

    def search_text(self, item: HistoryRow) -> str:
        details = self.wallet.tx_details(item.entry.txid)
        parts = [*details.inputs, *details.outputs] if details else []
        return " ".join(
            [
                self.wallet.tx_label(item.entry.txid),
                item.txid,
                format_amount(item.entry.delta_sats),
                _plain(item.entry.delta_sats),
                format_time(item.time),
                *(p.address for p in parts if p.address and p.is_mine),
                *(p.address for p in (details.outputs if details else ()) if p.address),
            ]
        )

    def refresh(self) -> None:
        rows = []
        balance = 0
        for position, entry in enumerate(self.wallet.history()):
            balance += entry.delta_sats
            time_ = entry.added_at
            if entry.height is not None:
                time_ = self.window_.block_time(entry.height) or time_
            rows.append(HistoryRow(entry, position, time_, balance))
        # The number of confirmations depends on it
        self.table.viewport().update()
        self.set_rows(rows)

    def summarize(self, rows: list[HistoryRow]) -> str:
        return _count(len(rows), "transaction") if rows else ""

    def _confirmations(self, item: HistoryRow) -> int:
        if item.entry.height is None:
            return 0
        return max(1, self.window_.tip_height - item.entry.height + 1)

    def _status(self, item: HistoryRow) -> str:
        count = self._confirmations(item)
        if not count:
            return "Pending"
        return "Confirmed" if count >= 6 else _count(count, "block")

    def _status_tooltip(self, item: HistoryRow) -> str:
        if item.entry.height is None:
            return "Not in a block yet"
        count = _count(self._confirmations(item), "confirmation")
        return f"In block {item.entry.height:,}, {count}"

    def _icon(self, item: HistoryRow) -> QIcon:
        if item.entry.height is None:
            return icon("pending", colors().warning)
        is_old = self._confirmations(item) >= 6
        return icon("confirmed", colors().positive if is_old else colors().muted)

    def _set_label(self, item: HistoryRow, text: str) -> None:
        self.wallet.set_tx_label(item.entry.txid, text)
        self.window_.refresh()

    def _copy_raw(self, item: HistoryRow) -> None:
        if details := self.wallet.tx_details(item.entry.txid):
            copy(details.tx.serialize().hex())


# Addresses


def _is_retired(address: AddressInfo) -> bool:
    return address.tx_count > 0 and not address.sats


class AddressesPage(TablePage[AddressInfo]):
    title = "Addresses"
    icon_name = "addresses"
    placeholder = "Search an address or a label"
    empty_text = "No address"

    FILTERS: tuple[tuple[str, Callable[[AddressInfo], bool]], ...] = (
        ("All addresses", lambda _: True),
        ("With coins", lambda a: a.sats > 0),
        ("Not used", lambda a: a.tx_count == 0),
        ("Receiving", lambda a: a.key_path.chain == RECEIVE),
        ("Change", lambda a: a.key_path.chain != RECEIVE),
    )

    def __init__(self, window: MainWindow):
        super().__init__(window)
        self.filter = QComboBox()
        self.filter.addItems([name for name, _ in self.FILTERS])
        self.filter.setAccessibleName("Addresses to show")
        self.show_retired = QCheckBox()
        self.show_retired.setToolTip("Addresses that were used, and have no coins left")
        self.show_retired.hide()
        self.filter.currentIndexChanged.connect(self._update_filter)
        self.show_retired.toggled.connect(self._update_filter)
        self.toolbar.insertWidget(1, self.filter)
        self.toolbar.insertWidget(2, self.show_retired)
        self._update_filter()

    def columns(self) -> Sequence[Column[AddressInfo]]:
        return [
            Column(
                "Type",
                lambda a: f"{_chain_name(a.key_path.chain)} {a.key_path.index}",
                lambda a: (a.key_path.chain, a.key_path.index),
                color=lambda _: "muted",
                tooltip=lambda a: (
                    f"{self.wallet.account_path}/{a.key_path.chain}/{a.key_path.index}"
                ),
                width=125,
            ),
            Column(
                "Address",
                lambda a: a.address,
                font=mono_font(),
                elide_middle=True,
                width=365,
            ),
            Column(
                "Label",
                lambda a: self.wallet.address_label(a.address),
                edit=self._set_label,
                width=None,
            ),
            Column(
                "Balance (XEC)",
                lambda a: format_amount(a.sats),
                lambda a: a.sats,
                align_right=True,
                color=lambda a: None if a.sats else "muted",
                width=150,
            ),
            Column(
                "Transactions",
                lambda a: str(a.tx_count),
                lambda a: a.tx_count,
                align_right=True,
                color=lambda a: None if a.tx_count else "muted",
                width=120,
            ),
        ]

    def row_actions(self) -> Sequence[Action[AddressInfo]]:
        return [
            Action("Show QR code…", self.open),
            Action(
                "Show transactions",
                lambda a: self.window_.search_history(a.address),
                lambda a: a.tx_count > 0,
            ),
            Action("Edit label", lambda _: self.table.edit_current()),
            Action(),
            Action("Copy address", lambda a: copy(a.address)),
            Action("Copy balance", lambda a: copy(_plain(a.sats))),
            Action(),
            Action(
                "View on explorer.e.cash",
                lambda a: explore("address", a.address),
                lambda _: can_explore(self.wallet.network),
            ),
        ]

    def key(self, item: AddressInfo) -> str:
        return item.address

    def search_text(self, item: AddressInfo) -> str:
        return f"{item.address} {self.wallet.address_label(item.address)}"

    def open(self, item: AddressInfo) -> None:
        self.window_.show_address(item.address)

    def refresh(self) -> None:
        addresses = self.wallet.addresses()
        count = sum(_is_retired(a) for a in addresses)
        self.show_retired.setText(f"Show retired ({count:,})")
        self.show_retired.setVisible(count > 0)
        self.set_rows(addresses)

    def summarize(self, rows: list[AddressInfo]) -> str:
        return f"{len(rows)} addresses, {format_xec(sum(a.sats for a in rows))}"

    def show_address(self, address: str) -> None:
        """Select an address, and change the filters if they hide it."""
        self.filter.setCurrentIndex(0)
        self.search.clear()
        if not self.table.select(address):
            self.show_retired.setChecked(True)
            self.table.select(address)

    def _filter(self, text: str) -> None:
        self._update_filter()
        super()._filter(text)

    def _update_filter(self) -> None:
        accept = self.FILTERS[self.filter.currentIndex()][1]
        # A search must not say that nothing matches because of a hidden address
        if self.show_retired.isChecked() or self.search.text().strip():
            self.table.set_filter(accept)
        else:
            self.table.set_filter(lambda a: accept(a) and not _is_retired(a))
        self.update_summary()

    def _set_label(self, item: AddressInfo, text: str) -> None:
        self.wallet.set_address_label(item.address, text)
        self.window_.refresh()


# Coins


@dataclass(frozen=True)
class CoinRow:
    coin: Coin
    address: str
    status: CoinStatus

    @property
    def txid(self) -> str:
        return hash_to_hex(self.coin.outpoint.txid)

    @property
    def outpoint(self) -> str:
        return f"{self.txid}:{self.coin.outpoint.index}"


class CoinsPage(TablePage[CoinRow]):
    title = "Coins"
    icon_name = "coins"
    placeholder = "Search an address, a label or a transaction"
    empty_text = (
        "No coins\n\nEach payment that you receive is a coin, until you spend it."
    )
    sort_column = 4
    descending = True

    STATUS_TEXT = {  # noqa: RUF012
        CoinStatus.CONFIRMED: ("Confirmed", "In a block"),
        CoinStatus.UNCONFIRMED: ("Pending", "Not in a block yet"),
        CoinStatus.IMMATURE: (
            "Immature",
            "Mined coins can only be spent after 100 blocks",
        ),
        CoinStatus.TOKEN_LOCKED: (
            "Locked",
            "It may carry eTokens. Sieve does not support them, so it never spends "
            "this coin, to not burn them",
        ),
    }

    def columns(self) -> Sequence[Column[CoinRow]]:
        return [
            Column(
                "Status",
                lambda r: self.STATUS_TEXT[r.status][0],
                icon=self._icon,
                tooltip=lambda r: self.STATUS_TEXT[r.status][1],
                width=125,
            ),
            Column(
                "Block",
                lambda r: "" if r.coin.height is None else f"{r.coin.height:,}",
                lambda r: r.coin.height or 1 << 31,
                align_right=True,
                width=95,
            ),
            Column(
                "Address",
                lambda r: r.address,
                font=mono_font(),
                elide_middle=True,
                width=330,
            ),
            Column(
                "Label",
                lambda r: (
                    self.wallet.address_label(r.address)
                    or self.wallet.tx_label(r.coin.outpoint.txid)
                ),
                width=None,
                tooltip=lambda _: "The label of the address, or of the transaction",
            ),
            Column(
                "Amount (XEC)",
                lambda r: format_amount(r.coin.output.sats),
                lambda r: r.coin.output.sats,
                align_right=True,
                width=160,
            ),
        ]

    def row_actions(self) -> Sequence[Action[CoinRow]]:
        return [
            Action("Transaction details…", self.open),
            Action("Show address", lambda r: self.window_.show_address_row(r.address)),
            Action(),
            Action("Copy amount", lambda r: copy(_plain(r.coin.output.sats))),
            Action("Copy address", lambda r: copy(r.address)),
            Action("Copy outpoint", lambda r: copy(r.outpoint)),
            Action("Copy transaction ID", lambda r: copy(r.txid)),
            Action(),
            Action(
                "View on explorer.e.cash",
                lambda r: explore("tx", r.txid),
                lambda _: can_explore(self.wallet.network),
            ),
        ]

    def key(self, item: CoinRow) -> str:
        return item.outpoint

    def search_text(self, item: CoinRow) -> str:
        return " ".join(
            [
                item.address,
                item.outpoint,
                self.wallet.address_label(item.address),
                self.wallet.tx_label(item.coin.outpoint.txid),
                self.STATUS_TEXT[item.status][0],
                _plain(item.coin.output.sats),
            ]
        )

    def open(self, item: CoinRow) -> None:
        self.window_.show_transaction(item.coin.outpoint.txid)

    def refresh(self) -> None:
        self.set_rows(
            [
                CoinRow(
                    coin,
                    self.wallet.address_of(coin.output.script) or "",
                    self.wallet.coin_status(coin),
                )
                for coin in self.wallet.coins()
            ]
        )

    def summarize(self, rows: list[CoinRow]) -> str:
        if not rows:
            return ""
        total = sum(r.coin.output.sats for r in rows)
        return f"{_count(len(rows), 'coin')}, {format_xec(total)}"

    def _icon(self, item: CoinRow) -> QIcon:
        if item.status is CoinStatus.CONFIRMED:
            return icon("confirmed", colors().positive)
        if item.status is CoinStatus.TOKEN_LOCKED:
            return icon("locked", colors().muted)
        return icon("pending", colors().warning)


# Send


class SendPage(Page):
    title = "Send"
    icon_name = "send"

    def __init__(self, window: MainWindow):
        super().__init__(window)
        self._payment: UnsignedPayment | None = None
        self._is_sending = False
        self._can_send = False

        frame, layout = card(spacing=16, margin=24)
        frame.setMaximumWidth(760)
        layout.addWidget(label("Send a payment", "title"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(12)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)

        self.address = QLineEdit()
        self.address.setFont(mono_font())
        self.address.setPlaceholderText(f"{self.wallet.network.address_prefix}:q…")
        self.amount = QLineEdit()
        self.amount.setPlaceholderText("0.00")
        self.send_all = QCheckBox("Send everything")
        self.label_ = QLineEdit()
        self.label_.setPlaceholderText("Optional, only saved in this wallet")
        self.fee_rate = QDoubleSpinBox()
        self.fee_rate.setRange(1, MAX_FEE_RATE)
        self.fee_rate.setDecimals(1)
        self.fee_rate.setValue(DEFAULT_FEE_RATE)
        self.fee_rate.setSuffix(" sat/byte")
        self.fee_rate.setFixedWidth(150)
        # The same decimal separator as the amounts, in all languages
        self.fee_rate.setLocale(QLocale.c())
        self.fee_rate.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)

        amount_row = QHBoxLayout()
        amount_row.setSpacing(8)
        amount_row.addWidget(self.amount, 1)
        amount_row.addWidget(label("XEC", "muted"))
        amount_row.addSpacing(12)
        amount_row.addWidget(self.send_all)
        fields: tuple[tuple[str, QWidget, QWidget | QHBoxLayout], ...] = (
            ("Pay &to", self.address, self.address),
            ("A&mount", self.amount, amount_row),
            ("&Label", self.label_, self.label_),
            ("&Fee", self.fee_rate, row(self.fee_rate, None)),
        )
        for i, (text, field, content) in enumerate(fields):
            name = QLabel(text)
            name.setBuddy(field)
            grid.addWidget(name, i, 0)
            if isinstance(content, QWidget):
                grid.addWidget(content, i, 1)
            else:
                grid.addLayout(content, i, 1)

        self.message = label(wrap=True)
        self.message.setMinimumHeight(40)
        layout.addWidget(self.message)
        self.send_button = button("Review and send", self._send, primary=True)
        self.clear_button = button("Clear", self.clear)
        layout.addLayout(row(None, self.clear_button, self.send_button))
        self.layout_.addWidget(frame)
        self.layout_.addStretch()

        self.address.textChanged.connect(self._read_address)
        self.amount.textChanged.connect(self._update)
        self.send_all.toggled.connect(self._update)
        self.fee_rate.valueChanged.connect(self._update)
        self.amount.returnPressed.connect(self._send)
        self.label_.returnPressed.connect(self._send)

    def clear(self) -> None:
        self.address.clear()
        self.amount.clear()
        self.label_.clear()
        self.send_all.setChecked(False)
        self.fee_rate.setValue(DEFAULT_FEE_RATE)

    def focus(self) -> None:
        self.address.setFocus()

    def set_sending(self, is_sending: bool) -> None:
        self._is_sending = is_sending
        self._update()

    def set_can_send(self, can_send: bool) -> None:
        """Only allow to send when the wallet is synced."""
        if can_send != self._can_send:
            self._can_send = can_send
            self._update()

    def refresh(self) -> None:
        self._update()

    def fill(self, request: PaymentRequest) -> None:
        self.address.setText(request.address)
        if request.sats is not None:
            self.send_all.setChecked(False)
            self.amount.setText(_plain(request.sats))
        if request.label:
            self.label_.setText(request.label)

    def _read_address(self, text: str) -> None:
        """Fill the other fields if this is a payment request."""
        if "?" in text:
            try:
                self.fill(parse_payment_request(text, self.wallet.network))
            except ValueError:
                # Shown by _update
                pass
            else:
                return
        self._update()

    def _update(self) -> None:
        """Prepare the payment again, and show its fee or what is wrong."""
        self._payment = None
        self.amount.setEnabled(not self.send_all.isChecked())
        text, style = "", "muted"
        address, amount = self.address.text().strip(), self.amount.text().strip()
        if address:
            try:
                request = parse_payment_request(address, self.wallet.network)
                if amount or self.send_all.isChecked():
                    sats = None if self.send_all.isChecked() else parse_xec(amount)
                    self._payment = self.wallet.build_payment(
                        request.address, sats, self.fee_rate.value()
                    )
                    text = self._describe(self._payment)
            except (PaymentError, ValueError) as e:
                text, style = _sentence(str(e)), "error"
        if self._is_sending:
            text, style = "Sending…", "muted"
        elif self._payment and not self._can_send:
            text += "\nYou can send it when the wallet is synced."
        self.message.setText(text)
        self.message.setObjectName(style)
        self.message.style().polish(self.message)
        self.send_button.setEnabled(
            self._payment is not None and self._can_send and not self._is_sending
        )

    def _describe(self, payment: UnsignedPayment) -> str:
        fee = f"Fee: {format_xec(payment.fee)}"
        if self.send_all.isChecked():
            return f"{format_xec(payment.tx.outputs[0].sats)} will be received. {fee}"
        return fee

    def _send(self) -> None:
        # The coins may have changed since the last time
        self._update()
        if self._payment and self.send_button.isEnabled():
            address = parse_payment_request(
                self.address.text().strip(), self.wallet.network
            ).address
            self.window_.confirm_payment(
                self._payment, address, self.label_.text().strip()
            )


# Receive


class ReceivePage(Page):
    title = "Receive"
    icon_name = "receive"

    def __init__(self, window: MainWindow):
        super().__init__(window)
        self._address = ""
        frame, layout = card(spacing=14, margin=24)
        frame.setMaximumWidth(760)
        layout.addWidget(label("Receive a payment", "title"))
        self.qr_code = QrCode()
        self.address = selectable(label(wrap=True))
        self.address.setFont(mono_font())
        self.label_ = QLineEdit()
        self.label_.setPlaceholderText("What is this payment for? Only you can see it")
        self.label_.editingFinished.connect(self._save_label)
        self.copied = label(name="muted")

        self.copy_button = button("Copy address", self._copy, primary=True)
        side = QVBoxLayout()
        side.setSpacing(12)
        side.addWidget(label("Your next unused address", "muted"))
        side.addWidget(self.address)
        side.addLayout(
            row(
                self.copy_button,
                self.copied,
                None,
            )
        )
        side.addSpacing(8)
        name = QLabel("&Label")
        name.setBuddy(self.label_)
        side.addWidget(name)
        side.addWidget(self.label_)
        side.addStretch()
        side.addWidget(
            label(
                "A new address is shown when this one has received a payment. Using "
                "each one only once makes it harder for others to follow your "
                "payments.",
                "muted",
                wrap=True,
            )
        )
        content = QHBoxLayout()
        content.setSpacing(24)
        content.addWidget(self.qr_code, 0, Qt.AlignmentFlag.AlignTop)
        content.addLayout(side, 1)
        layout.addLayout(content)
        self.layout_.addWidget(frame)
        self.layout_.addStretch()

    def refresh(self) -> None:
        address = self.wallet.address()
        if address != self._address:
            self._address = address
            self.address.setText(address)
            self.qr_code.set_text(address)
            self.copied.clear()
            self.label_.setText(self.wallet.address_label(address))
        elif not self.label_.hasFocus():
            self.label_.setText(self.wallet.address_label(address))

    def focus(self) -> None:
        self.copy_button.setFocus()

    def _copy(self) -> None:
        copy(self._address)
        self.copied.setText("Copied")

    def _save_label(self) -> None:
        text = self.label_.text().strip()
        if text != self.wallet.address_label(self._address):
            self.wallet.set_address_label(self._address, text)
            self.window_.refresh()


def _plain(sats: int) -> str:
    """An amount without separators, to be used by other programs."""
    return f"{format_amount(sats)}".replace(",", "")


def _count(number: int, noun: str) -> str:
    return f"{number:,} {noun}{'s' * (number != 1)}"


def _chain_name(chain: int) -> str:
    return "Receiving" if chain == RECEIVE else "Change"


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]
