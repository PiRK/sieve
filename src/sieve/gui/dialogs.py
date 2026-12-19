"""The dialogs of the main window."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDateEdit,
    QDialog,
    QFrame,
    QGridLayout,
    QLabel,
    QPlainTextEdit,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..keys import Seed, WrongPassword
from ..params import Network
from ..serialize import hash_to_hex
from ..text import (
    format_amount,
    format_birthday,
    format_filters_size,
    format_xec,
    parse_birthday,
    parse_peer,
)
from ..wallet import TxPart, UnsignedPayment
from .pages import format_time
from .widgets import (
    QrCode,
    button,
    can_explore,
    card,
    copy,
    explore,
    label,
    mono_font,
    password_field,
    row,
    selectable,
)

if TYPE_CHECKING:
    from .main_window import MainWindow


class Dialog(QDialog):
    def __init__(self, parent: QWidget | None, title: str, width: int = 520):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(width)
        self.layout_ = QVBoxLayout(self)
        self.layout_.setContentsMargins(24, 20, 24, 20)
        self.layout_.setSpacing(14)

    def add_title(self, text: str) -> None:
        self.layout_.addWidget(label(text, "title"))

    def add_text(self, text: str, name: str = "") -> QLabel:
        widget = label(text, name, wrap=True)
        self.layout_.addWidget(widget)
        return widget

    def add_buttons(self, *widgets: QWidget | None) -> None:
        # Here, as the space is otherwise shared between the texts
        self.layout_.addStretch()
        self.layout_.addLayout(row(*widgets))


def fields(*items: tuple[str, str], mono: tuple[str, ...] = ()) -> QGridLayout:
    """A list of names and values. The values can be selected."""
    grid = QGridLayout()
    grid.setHorizontalSpacing(20)
    grid.setVerticalSpacing(8)
    grid.setColumnStretch(1, 1)
    for i, (name, value) in enumerate(items):
        grid.addWidget(label(name, "muted"), i, 0, Qt.AlignmentFlag.AlignTop)
        widget = selectable(label(value, wrap=True))
        if name in mono:
            widget.setFont(mono_font())
        grid.addWidget(widget, i, 1)
    return grid


# Transactions and addresses


class TransactionDialog(Dialog):
    MAX_PARTS = 200

    def __init__(self, window: MainWindow, txid: bytes):
        super().__init__(window, "Transaction", width=780)
        wallet = window.wallet
        details = wallet.tx_details(txid)
        assert details is not None
        entry = details.entry
        hex_id = hash_to_hex(txid)
        size = len(details.tx.serialize())

        self.add_title("Received" if entry.delta_sats > 0 else "Sent")
        if entry.height is None:
            status = "Pending, not in a block yet"
            date = entry.added_at
        else:
            count = max(1, window.tip_height - entry.height + 1)
            plural = "s" * (count != 1)
            status = f"In block {entry.height:,}, {count:,} confirmation{plural}"
            date = window.block_time(entry.height) or entry.added_at
        items = [
            ("Transaction ID", hex_id),
            ("Status", status),
            ("Date", format_time(date)),
            ("Amount", format_xec(entry.delta_sats)),
        ]
        if details.fee is not None and not details.tx.is_coinbase:
            rate = details.fee / size
            items.append(("Fee", f"{format_xec(details.fee)} ({rate:.2f} sat/byte)"))
        items.append(("Size", f"{size:,} bytes"))
        if text := wallet.tx_label(txid):
            items.insert(1, ("Label", text))
        self.layout_.addLayout(fields(*items, mono=("Transaction ID",)))

        content = QWidget()
        parts = QVBoxLayout(content)
        parts.setContentsMargins(0, 0, 0, 0)
        parts.setSpacing(12)
        parts.addWidget(self._parts("Inputs", details.inputs, details.tx.is_coinbase))
        parts.addWidget(self._parts("Outputs", details.outputs))
        parts.addStretch()
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setWidget(content)
        area.setMinimumHeight(260)
        self.layout_.addWidget(area, 1)

        explorer = button("View on explorer.e.cash", lambda: explore("tx", hex_id))
        explorer.setVisible(can_explore(wallet.network))
        close = button("Close", self.accept, primary=True)
        close.setDefault(True)
        self.layout_.addLayout(
            row(
                button("Copy ID", lambda: copy(hex_id)),
                button(
                    "Copy raw transaction",
                    lambda: copy(details.tx.serialize().hex()),
                ),
                explorer,
                None,
                close,
            )
        )

    def _parts(
        self, title: str, parts: tuple[TxPart, ...], is_coinbase: bool = False
    ) -> QFrame:
        frame, layout = card(spacing=8, margin=14)
        layout.addWidget(label(f"{title} ({len(parts)})", "muted"))
        grid = QGridLayout()
        grid.setColumnStretch(0, 1)
        grid.setHorizontalSpacing(16)
        for i, part in enumerate(parts[: self.MAX_PARTS]):
            if is_coinbase:
                text = "New coins, from mining or staking"
            elif part.output is None:
                text = "An address that is not in this wallet"
            elif part.address:
                text = part.address
            elif part.output.script[:1] == b"\x6a":
                text = f"Data: {_shorten(part.output.script.hex())}"
            else:
                text = f"Script: {_shorten(part.output.script.hex())}"
            name = selectable(label(text))
            if part.address:
                name.setFont(mono_font())
            elif part.output is None:
                name.setObjectName("muted")
            grid.addWidget(name, i, 0)
            if part.is_mine:
                grid.addWidget(label("This wallet", "muted"), i, 1)
            if part.output:
                amount = label(format_amount(part.output.sats))
                amount.setAlignment(Qt.AlignmentFlag.AlignRight)
                grid.addWidget(amount, i, 2)
        if len(parts) > self.MAX_PARTS:
            text = f"… and {len(parts) - self.MAX_PARTS:,} more"
            grid.addWidget(label(text, "muted"), self.MAX_PARTS, 0)
        layout.addLayout(grid)
        return frame


def _shorten(text: str, length: int = 60) -> str:
    return text if len(text) <= length else text[:length] + "…"


class AddressDialog(Dialog):
    def __init__(self, window: MainWindow, address: str):
        super().__init__(window, "Address", width=440)
        wallet = window.wallet
        info = next(a for a in wallet.addresses() if a.address == address)
        self.layout_.addWidget(QrCode(address, 259), 0, Qt.AlignmentFlag.AlignCenter)
        path = f"{wallet.account_path}/{info.key_path.chain}/{info.key_path.index}"
        items = [
            ("Address", address),
            ("Balance", format_xec(info.sats)),
            ("Transactions", str(info.tx_count)),
            ("Path", path),
        ]
        if text := wallet.address_label(address):
            items.insert(1, ("Label", text))
        self.layout_.addLayout(fields(*items, mono=("Address",)))
        if info.tx_count:
            self.add_text(
                "This address was already used. It still works, but using a new one "
                "for each payment is better for your privacy.",
                "muted",
            )
        close = button("Close", self.accept, primary=True)
        close.setDefault(True)
        self.add_buttons(button("Copy address", lambda: copy(address)), None, close)


# Payments and seed


class PasswordDialog(Dialog):
    """Asks for the password, and leaves it in the password field."""

    def __init__(self, parent: QWidget | None, title: str, action: str):
        super().__init__(parent, title)
        self.password = password_field()
        self.error = label(name="error", wrap=True)
        self.error.hide()
        self._accept_button = button(action, self.accept, primary=True)
        self._accept_button.setDefault(True)
        self._accept_button.setEnabled(False)
        self.password.textChanged.connect(
            lambda text: self._accept_button.setEnabled(bool(text))
        )

    def add_password(self) -> None:
        self.layout_.addWidget(self.password)
        self.layout_.addWidget(self.error)
        self.add_buttons(None, button("Cancel", self.reject), self._accept_button)
        self.password.setFocus()

    def show_error(self, text: str) -> None:
        self.error.setText(text)
        self.error.show()
        self.password.selectAll()
        self.password.setFocus()


class PaymentDialog(PasswordDialog):
    def __init__(
        self, window: MainWindow, payment: UnsignedPayment, address: str, text: str
    ):
        super().__init__(window, "Confirm the payment", "Send")
        to = _full(window, address)
        outputs = payment.tx.outputs
        paid = sum(o.sats for o in outputs if window.wallet.address_of(o.script) == to)
        self.add_title(f"Send {format_xec(paid)}?")
        items = [
            ("To", to),
            ("Amount", format_xec(paid)),
            ("Fee", format_xec(payment.fee)),
            ("Total", format_xec(paid + payment.fee)),
        ]
        if text:
            items.append(("Label", text))
        self.layout_.addLayout(fields(*items, mono=("To",)))
        if window.wallet.is_our_address(address):
            self.add_text("This address is in this wallet.", "warning")
        self.add_text("A payment can't be cancelled once it is sent.", "muted")
        self.add_password()


def _full(window: MainWindow, address: str) -> str:
    """The address with its prefix, in lower case"""
    prefix = window.wallet.network.address_prefix
    return f"{prefix}:{address.lower().rpartition(':')[2]}"


class SeedPasswordDialog(PasswordDialog):
    def __init__(self, window: MainWindow):
        super().__init__(window, "Seed phrase", "Show")
        self._window = window
        self.seed: Seed | None = None
        self.add_title("Show the seed phrase")
        self.add_text(
            "Anyone who sees it can take all your money. Make sure that nobody is "
            "watching your screen.",
            "warning",
        )
        self.add_password()

    def accept(self) -> None:
        try:
            self.seed = self._window.wallet.seed(self.password.text())
        except WrongPassword as e:
            self.show_error(str(e).capitalize())
        else:
            super().accept()


class SeedDialog(Dialog):
    def __init__(self, window: MainWindow, seed: Seed):
        super().__init__(window, "Seed phrase", width=620)
        self.add_title("Backup of the wallet")
        self.add_text(
            "Write this on paper, and keep it in a safe place. Never type it on a web "
            "site, or give it to anyone who asks for it."
        )
        self.layout_.addWidget(WordGrid(seed.phrase))
        items = [("Path", window.wallet.account_path)]
        if seed.passphrase:
            items.insert(0, ("Passphrase", seed.passphrase))
        if birthday := format_birthday(window.wallet):
            items.append(("Birthday", birthday))
        self.layout_.addLayout(fields(*items))
        self.add_text(
            "The path and the birthday are not secret. The birthday makes restoring "
            "the wallet much faster.\nLabels are not in this backup: they are only in "
            "the wallet file.",
            "muted",
        )
        close = button("Close", self.accept, primary=True)
        close.setDefault(True)
        self.add_buttons(None, close)


class WordGrid(QWidget):
    """The words of a seed phrase, with their number"""

    COLUMNS = 4

    def __init__(self, phrase: str):
        super().__init__()
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        for i, word in enumerate(phrase.split()):
            widget = label(f"{i + 1}.  {word}", "word")
            grid.addWidget(widget, i // self.COLUMNS, i % self.COLUMNS)


# Nodes and old blocks

LOCALHOST = "127.0.0.1"


class NodesDialog(Dialog):
    def __init__(self, window: MainWindow, nodes: list[str]):
        super().__init__(window, "Nodes", width=600)
        self._network = window.wallet.network
        self.nodes = nodes
        self.add_title("Nodes")
        peers = window.backend.status.peers
        frame, layout = card(spacing=8, margin=14)
        layout.addWidget(label(f"Connected ({len(peers)})", "muted"))
        for peer in peers:
            layout.addWidget(selectable(label(f"{peer.address}   {peer.user_agent}")))
        if not peers:
            layout.addWidget(label("No connection"))
        self.layout_.addWidget(frame)
        if len(peers) == 1:
            self.add_text(
                "With a single node, recent payments can be hidden from you if it is "
                "dishonest. It can't steal or invent any.",
                "warning",
            )
        self.automatic = QRadioButton("&Find nodes automatically")
        self.local = QRadioButton("Use &localhost, on port:")
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.port.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.port.setValue(self._network.port)
        self.port.setFixedWidth(90)
        self.chosen = QRadioButton("&Only use these nodes:")
        self.text = QPlainTextEdit()
        self.text.setPlaceholderText(f"my.node:{self._network.port}\n[2001:db8::1]")
        self.text.setFont(mono_font())
        self.text.setFixedHeight(90)
        self.port.setEnabled(False)
        self.text.setEnabled(False)
        self.local.toggled.connect(self.port.setEnabled)
        self.chosen.toggled.connect(self.text.setEnabled)
        self.layout_.addWidget(self.automatic)
        self.layout_.addLayout(row(self.local, self.port, None))
        self.layout_.addWidget(self.chosen)
        self.layout_.addWidget(self.text)
        addresses = [parse_peer(node, self._network) for node in nodes]
        if not nodes:
            self.automatic.setChecked(True)
        elif len(nodes) == 1 and addresses[0][0] == LOCALHOST:
            self.port.setValue(addresses[0][1])
            self.local.setChecked(True)
        else:
            self.text.setPlainText("\n".join(nodes))
            self.chosen.setChecked(True)
        self.add_text(
            "Nodes must run with -blockfilterindex=1 -peerblockfilters=1, which are "
            "off by default. Public ones are very rare for now, so you may need "
            "your own.",
            "muted",
        )
        self.error = self.add_text("", "error")
        self.error.hide()
        save = button("Save", self.accept, primary=True)
        save.setDefault(True)
        self.add_buttons(None, button("Cancel", self.reject), save)

    def accept(self) -> None:
        nodes = []
        if self.local.isChecked():
            nodes = [f"{LOCALHOST}:{self.port.value()}"]
        elif self.chosen.isChecked():
            nodes = self.text.toPlainText().replace(",", " ").split()
        try:
            for node in nodes:
                parse_peer(node, self._network)
            if self.chosen.isChecked() and not nodes:
                raise ValueError("write the address of a node")
        except ValueError as e:
            self.error.setText(str(e).capitalize())
            self.error.show()
            return
        self.nodes = nodes
        super().accept()


class BirthdayPicker(QWidget):
    """Asks when a wallet was first used, and tells how much has to be downloaded."""

    def __init__(self, network: Network):
        super().__init__()
        self._network = network
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.choice = QComboBox()
        self.choice.setPlaceholderText("Please choose…")
        self.choice.setMinimumWidth(280)
        self._heights: list[int | None] = []
        choices: list[tuple[str, int]] = [("Any time", network.first_height)]
        if network.first_height < network.default_birthday:
            choices = [
                ("After November 2020", network.default_birthday),
                ("After August 2017", 478559),
                ("After January 2015", 337000),
                ("I don't know, search everything", network.first_height),
            ]
        for text, height in choices:
            self.choice.addItem(text)
            self._heights.append(height)
        self.choice.addItem("After this date:")
        self._heights.append(None)
        self.choice.setCurrentIndex(-1)
        self.date = QDateEdit(QDate.currentDate())
        self.date.setDisplayFormat("yyyy-MM-dd")
        self.date.setCalendarPopup(True)
        self.date.setMaximumDate(QDate.currentDate())
        # BIP39 did not exist before
        self.date.setMinimumDate(QDate(2013, 9, 1))
        self.date.hide()
        self.note = label(name="muted", wrap=True)
        layout.addLayout(row(self.choice, self.date, None))
        layout.addWidget(self.note)
        self.choice.currentIndexChanged.connect(self._update)

    def birthday(self) -> tuple[int | None, int | None]:
        """Return the time or the height, like parse_birthday."""
        if self.choice.currentIndex() < 0:
            raise ValueError("choose when this wallet was first used")
        height = self._heights[self.choice.currentIndex()]
        if height is not None:
            return None, height
        return parse_birthday(self.date.date().toString("yyyy-MM-dd"), self._network)

    def _update(self) -> None:
        height = self._heights[self.choice.currentIndex()]
        self.date.setVisible(height is None)
        text = "Older coins will not be found, even if they are still there."
        if height is not None and height <= self._network.first_height:
            text = "There is no older wallet of this kind."
        if height is not None and self._network.filter_sizes:
            size = format_filters_size(self._network, height)
            text = f"About {size} to download, only once for all your wallets. {text}"
        elif self._network.filter_sizes:
            text += " Dates before November 2020 need much larger downloads."
        self.note.setText(text)


class RescanDialog(Dialog):
    def __init__(self, window: MainWindow):
        super().__init__(window, "Search older blocks")
        self.add_title("Search older blocks")
        current = format_birthday(window.wallet)
        self.add_text(
            "The blocks are only searched since the birthday of the wallet "
            f"({current}). If some coins are missing, the wallet may be older "
            "than that."
        )
        self.layout_.addWidget(label("When was this wallet first used?", "muted"))
        self.picker = BirthdayPicker(window.wallet.network)
        self.layout_.addWidget(self.picker)
        self.add_text(
            "All the blocks since then are searched again. This can take several "
            "minutes, and continues the next time if you close the program.",
            "muted",
        )
        search = button("Search", self.accept, primary=True)
        search.setDefault(True)
        search.setEnabled(False)
        self.picker.choice.currentIndexChanged.connect(lambda: search.setEnabled(True))
        self.add_buttons(None, button("Cancel", self.reject), search)
