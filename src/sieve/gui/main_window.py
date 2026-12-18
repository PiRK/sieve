"""The main window, for one wallet."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, QSettings, QSize, Qt
from PySide6.QtGui import QAction, QActionGroup, QCloseEvent, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..chain import ChainStore
from ..text import format_amount, format_xec, parse_peer
from ..wallet import UnsignedPayment, Wallet
from .backend import Backend, State, Status
from .dialogs import (
    AddressDialog,
    NodesDialog,
    PaymentDialog,
    RescanDialog,
    SeedDialog,
    SeedPasswordDialog,
    TransactionDialog,
)
from .pages import AddressesPage, CoinsPage, HistoryPage, Page, ReceivePage, SendPage
from .theme import Theme, apply_theme, colors, icon, logo
from .widgets import Banner, card, label

# The blocks below this depth are not expected to be replaced
SAFE_DEPTH = 100


class MainWindow(QMainWindow):
    def __init__(
        self,
        path: Path,
        data_dir: Path,
        settings: QSettings,
        nodes: list[str],
        on_new: Callable[[], object],
        on_open: Callable[[], object],
    ):
        super().__init__()
        self._settings = settings
        self.wallet = Wallet.open(path)
        self.tip_height = 0
        self._nodes = nodes
        self._chain = ChainStore.open(data_dir, self.wallet.network)
        self._block_times: dict[int, float] = {}
        self.backend = Backend(path, data_dir, self._parse_nodes(nodes))
        self.backend.status_changed.connect(self._show_status)
        self.backend.wallet_changed.connect(self._reload)
        self.backend.payment_sent.connect(self._payment_sent)
        self.backend.payment_failed.connect(self._payment_failed)
        self.backend.rescan_failed.connect(self._rescan_failed)

        network = self.wallet.network.name
        suffix = "" if network == "mainnet" else f" ({network})"
        self.setWindowTitle(f"{path.stem} - Sieve{suffix}")
        self.setWindowIcon(logo())
        self.resize(1180, 740)
        self.setMinimumSize(820, 520)

        self.history = HistoryPage(self)
        self.send = SendPage(self)
        self.receive = ReceivePage(self)
        self.addresses = AddressesPage(self)
        self.coins = CoinsPage(self)
        self.pages: list[Page] = [
            self.history,
            self.send,
            self.receive,
            self.addresses,
            self.coins,
        ]
        self._make_layout(path.stem + suffix)
        self._make_menus(on_new, on_open)
        if geometry := settings.value("geometry"):
            self.restoreGeometry(geometry)
        self._reload()
        self._show_status(self.backend.status)
        self.show_page(self.history)

    # Layout

    def _make_layout(self, name: str) -> None:
        central = QWidget()
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._make_sidebar(name))

        content = QVBoxLayout()
        content.setContentsMargins(24, 20, 24, 20)
        content.setSpacing(16)
        content.addWidget(self._make_header())
        self.banner = Banner()
        content.addWidget(self.banner)
        self._stack = QStackedWidget()
        for page in self.pages:
            self._stack.addWidget(page)
        content.addWidget(self._stack, 1)
        layout.addLayout(content, 1)
        self.setCentralWidget(central)

    def _make_sidebar(self, name: str) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(196)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(12, 18, 12, 14)
        layout.setSpacing(4)

        top = QHBoxLayout()
        picture = QLabel()
        picture.setPixmap(logo().pixmap(30, 30))
        top.addWidget(picture)
        wallet_name = label(name, "walletName", wrap=True)
        top.addWidget(wallet_name, 1)
        layout.addLayout(top)
        layout.addSpacing(16)

        self._buttons: dict[Page, QToolButton] = {}
        group = QButtonGroup(self)
        for i, page in enumerate(self.pages, 1):
            item = QToolButton()
            item.setText("  " + page.title)
            item.setIconSize(QSize(20, 20))
            item.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            item.setCheckable(True)
            item.setFixedWidth(172)
            item.setCursor(Qt.CursorShape.PointingHandCursor)
            item.setShortcut(QKeySequence(f"Alt+{i}"))
            item.setToolTip(f"{page.title} (Alt+{i})")
            item.clicked.connect(lambda _=False, page=page: self.show_page(page))
            group.addButton(item)
            layout.addWidget(item)
            self._buttons[page] = item
        layout.addStretch()

        self._step = label(name="muted", wrap=True)
        self._progress = QProgressBar()
        self._progress.setTextVisible(False)
        self._status = QToolButton()
        self._status.setIconSize(QSize(18, 18))
        self._status.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._status.setFixedWidth(172)
        self._status.setCursor(Qt.CursorShape.PointingHandCursor)
        self._status.clicked.connect(self.choose_nodes)
        layout.addWidget(self._status)
        details = QVBoxLayout()
        details.setContentsMargins(12, 0, 12, 4)
        details.addWidget(self._progress)
        details.addWidget(self._step)
        layout.addLayout(details)
        return sidebar

    def _make_header(self) -> QFrame:
        frame, layout = card(spacing=2, margin=18)
        line = QHBoxLayout()
        line.setSpacing(8)
        self._balance = label(name="balance")
        self._balance.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        unit = label("XEC", "unit")
        line.addWidget(self._balance)
        line.addWidget(unit, 0, Qt.AlignmentFlag.AlignBaseline)
        line.addStretch()
        layout.addWidget(label("Balance", "muted"))
        layout.addLayout(line)
        self._details = label(name="muted", wrap=True)
        layout.addWidget(self._details)
        return frame

    def _make_menus(
        self, on_new: Callable[[], object], on_open: Callable[[], object]
    ) -> None:
        def add(
            menu: str, *items: tuple[str, Callable[[], object], str | None] | None
        ) -> None:
            target = self.menuBar().addMenu(menu)
            for item in items:
                if item is None:
                    target.addSeparator()
                    continue
                text, function, shortcut = item
                action = QAction(text, self)
                action.triggered.connect(lambda _=False, f=function: f())
                if shortcut:
                    action.setShortcut(QKeySequence(shortcut))
                target.addAction(action)

        add(
            "&File",
            ("&New or restore…", on_new, "Ctrl+N"),
            ("&Open…", on_open, "Ctrl+O"),
            None,
            ("&Quit", self.close, "Ctrl+Q"),
        )
        add(
            "&Wallet",
            ("&Seed phrase…", self.show_seed, None),
            ("Search &older blocks…", self.rescan, None),
            None,
            ("&Find", self._find, "Ctrl+F"),
        )
        add("&Network", ("&Nodes…", self.choose_nodes, None))
        view = self.menuBar().addMenu("&View")
        group = QActionGroup(self)
        for theme, text in (
            (Theme.SYSTEM, "Same theme as the &system"),
            (Theme.LIGHT, "&Light theme"),
            (Theme.DARK, "&Dark theme"),
        ):
            action = QAction(text, self, checkable=True)
            action.setChecked(self._settings.value("theme", "system") == theme.value)
            action.triggered.connect(lambda _=False, t=theme: self._set_theme(t))
            group.addAction(action)
            view.addAction(action)
        add("&Help", ("&About Sieve", self._about, None))

    def _set_theme(self, theme: Theme) -> None:
        self._settings.setValue("theme", theme.value)
        app = QApplication.instance()
        assert isinstance(app, QApplication)
        apply_theme(app, theme)
        self.update_theme()

    def update_theme(self) -> None:
        """Draw the icons again, after the colors changed."""
        self._color_buttons()
        self._show_status(self.backend.status)
        self.refresh()

    # Pages

    def show_page(self, page: Page) -> None:
        self._stack.setCurrentWidget(page)
        self._buttons[page].setChecked(True)
        self._color_buttons()
        page.focus()

    def _color_buttons(self) -> None:
        current = self._stack.currentWidget()
        for page, item in self._buttons.items():
            color = colors().accent if page is current else colors().muted
            item.setIcon(icon(page.icon_name, color))

    def search_history(self, text: str) -> None:
        self.history.search.setText(text)
        self.show_page(self.history)

    def show_address_row(self, address: str) -> None:
        self.addresses.filter.setCurrentIndex(0)
        self.addresses.search.clear()
        self.show_page(self.addresses)
        self.addresses.table.select(address)

    def _find(self) -> None:
        page = self._stack.currentWidget()
        if isinstance(page, HistoryPage | AddressesPage | CoinsPage):
            page.search.setFocus()
            page.search.selectAll()
        else:
            self.show_page(self.history)
            self.history.search.setFocus()

    # State of the wallet

    def _reload(self) -> None:
        """Read the wallet again, as it was changed by the network thread."""
        self.wallet.reload()
        self.refresh()

    def refresh(self) -> None:
        self.tip_height = self.wallet.tip_height
        balance = self.wallet.balance()
        self._balance.setText(format_amount(balance.confirmed + balance.unconfirmed))
        details = [
            f"{format_xec(sats)} {text}"
            for sats, text in (
                (balance.unconfirmed, "not in a block yet"),
                (balance.immature, "mined recently, can't be spent yet"),
                (balance.token_locked, "locked, as they may carry eTokens"),
            )
            if sats
        ]
        self._details.setText("  ·  ".join(details))
        self._details.setVisible(bool(details))
        for page in self.pages:
            page.refresh()

    def block_time(self, height: int) -> float | None:
        if height in self._block_times:
            return self._block_times[height]
        headers = self._chain.headers(height, height)
        if not headers:
            return None
        if height < self.tip_height - SAFE_DEPTH:
            self._block_times[height] = headers[0].time
        return headers[0].time

    # Network

    def _parse_nodes(self, nodes: list[str]) -> list[tuple[str, int]]:
        return [parse_peer(node, self.wallet.network) for node in nodes]

    def _show_status(self, status: Status) -> None:
        count = len(status.peers)
        text, color = {
            State.CONNECTING: ("Connecting…", "warning"),
            State.SEARCHING: ("Looking for nodes…", "warning"),
            State.SYNCING: ("Syncing…", "warning"),
            State.SYNCED: ("Synced", "positive"),
            State.OFFLINE: ("Not connected", "negative"),
            State.ERROR: ("Problem", "negative"),
        }[status.state]
        self._status.setIcon(icon("node", getattr(colors(), color)))
        self._status.setText("  " + text)
        nodes = "\n".join(p.address for p in status.peers) or "No connection"
        self._status.setToolTip(f"{nodes}\n\nClick to choose the nodes")

        is_syncing = status.state is State.SYNCING
        self._progress.setVisible(is_syncing and status.total > 0)
        if is_syncing:
            step = {"blocks": "Searching the blocks"}.get(
                status.step, f"Downloading {status.step}"
            )
            percent = 100 * status.done // max(1, status.total)
            # The totals can be too large for Qt
            self._progress.setRange(0, 100)
            self._progress.setValue(percent)
            self._step.setText(f"{step}: {percent}%")
        elif status.state is State.SYNCED:
            plural = "s" * (count != 1)
            self._step.setText(f"Block {self.tip_height:,}\n{count} node{plural}")
        else:
            self._step.clear()
        self._step.setVisible(bool(self._step.text()))

        if status.state is State.OFFLINE:
            self.banner.show_message(
                status.message,
                ("Choose a node…", self.choose_nodes),
                ("Try again", self.backend.retry),
            )
        elif status.state is State.ERROR:
            self.banner.show_message(
                status.message[:1].upper() + status.message[1:],
                ("Nodes…", self.choose_nodes),
                ("Try again", self.backend.retry),
            )
        else:
            self.banner.hide()
        self.send.set_can_send(status.state is State.SYNCED)

    def choose_nodes(self) -> None:
        dialog = NodesDialog(self, self._nodes)
        if dialog.exec() and dialog.nodes != self._nodes:
            self.set_nodes(dialog.nodes)

    def set_nodes(self, nodes: list[str]) -> None:
        self._nodes = nodes
        self._settings.setValue(nodes_key(self.wallet), " ".join(nodes))
        self.backend.set_nodes(self._parse_nodes(nodes))

    def rescan(self) -> None:
        dialog = RescanDialog(self)
        if dialog.exec():
            self.backend.rescan(dialog.picker.birthday())

    def _rescan_failed(self, message: str) -> None:
        QMessageBox.information(
            self, "Search older blocks", message[:1].upper() + message[1:] + "."
        )

    # Payments

    def confirm_payment(
        self, payment: UnsignedPayment, address: str, text: str
    ) -> None:
        dialog = PaymentDialog(self, payment, address, text)
        if dialog.exec():
            self.send.set_sending(True)
            self.backend.send(payment, dialog.password.text(), text)

    def _payment_sent(self, txid: bytes, count: int) -> None:
        self.send.set_sending(False)
        self.send.clear()
        self._reload()
        self.history.search.clear()
        self.show_page(self.history)
        self.history.table.select(txid)
        if not count:
            QMessageBox.warning(
                self,
                "Payment not sent yet",
                "The connection was lost. The payment is saved, and will be sent at "
                "the next connection.",
            )

    def _payment_failed(self, message: str) -> None:
        self.send.set_sending(False)
        QMessageBox.warning(
            self, "Payment not sent", message[:1].upper() + message[1:] + "."
        )

    # Dialogs

    def show_transaction(self, txid: bytes) -> None:
        TransactionDialog(self, txid).exec()

    def show_address(self, address: str) -> None:
        AddressDialog(self, address).exec()

    def show_seed(self) -> None:
        dialog = SeedPasswordDialog(self)
        if dialog.exec() and dialog.seed:
            SeedDialog(self, dialog.seed).exec()

    def _about(self) -> None:
        QMessageBox.about(
            self,
            "About Sieve",
            f"<h3>Sieve {__version__}</h3><p>A compact block filter wallet for eCash."
            "</p><p>This is an early version. Don't use it with money that you can't "
            "afford to lose.</p>",
        )

    def closeEvent(self, event: QCloseEvent) -> None:
        self._settings.setValue("geometry", self.saveGeometry())
        self.backend.stop()
        # Its last signals would be received after we closed the files
        QCoreApplication.removePostedEvents(self, QEvent.Type.MetaCall)
        self._chain.close()
        self.wallet.close()
        event.accept()


def nodes_key(wallet: Wallet) -> str:
    """Where the nodes chosen for this network are saved in the settings."""
    return f"nodes/{wallet.network.name}"
