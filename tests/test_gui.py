"""Tests of the graphical interface, without any screen."""

import os
import subprocess
import sys
import threading
import time

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("qrcode")
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QEventLoop, QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QMessageBox, QPushButton
from test_regtest import BITCOIND, Node
from test_wallet import (
    OTHER_ADDRESS,
    OTHER_SCRIPT,
    PHRASE,
    add_headers,
    fund,
    my_script,
)

from sieve.gui import pages
from sieve.gui.app import Application
from sieve.gui.backend import PeerInfo, State, Status
from sieve.gui.dialogs import (
    AddressDialog,
    NodesDialog,
    PaymentDialog,
    RescanDialog,
    SeedPasswordDialog,
    TransactionDialog,
)
from sieve.gui.main_window import MainWindow
from sieve.gui.theme import DARK, LIGHT, Theme, colors
from sieve.gui.welcome import Welcome
from sieve.keys import Seed
from sieve.params import MAINNET, REGTEST
from sieve.primitives import TxOutput
from sieve.serialize import hash_to_hex
from sieve.text import format_birthday
from sieve.wallet import Wallet

PEER = PeerInfo("127.0.0.1:18444", "/Bitcoin ABC/")


@pytest.fixture(scope="session")
def app():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    return app


@pytest.fixture(autouse=True)
def no_error(monkeypatch):
    """Fail if there is an exception in a slot, as Qt ignores them."""
    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *e: errors.append(e))
    yield
    assert errors == []


@pytest.fixture
def messages(monkeypatch):
    """The message boxes that would be shown"""
    shown = []
    for name in ("warning", "information", "critical"):
        monkeypatch.setattr(
            QMessageBox, name, lambda parent, title, text: shown.append(text)
        )
    return shown


def process_events(duration):
    """Like QTest.qWait, which does not let the other threads run."""
    loop = QEventLoop()
    QTimer.singleShot(int(1000 * duration), loop.quit)
    loop.exec()


def wait_until(condition, timeout=30):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timeout"
        process_events(0.01)


def texts(widget):
    return "\n".join(w.text() for w in widget.findChildren(QLabel))


def choose(table, text):
    """Use an item of the context menu of the current row."""
    menu = table.make_menu(table.current_row())
    action = next(a for a in menu.actions() if a.text() == text)
    assert action.isEnabled()
    action.trigger()


def click(widget, text):
    button = next(b for b in widget.findChildren(QPushButton) if b.text() == text)
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


def set_status(window, *args, **kwargs):
    window.backend.status = Status(*args, **kwargs)
    window.backend.status_changed.emit(window.backend.status)


@pytest.fixture
def window(app, tmp_path):
    """A wallet with a few transactions, and without any connection"""
    path = tmp_path / "test.sieve"
    wallet = Wallet.create(path, REGTEST, Seed(PHRASE), "pw", birthday_height=1)
    add_headers(wallet, 0, 200)
    fund(wallet, 1_000_000, height=100)
    fund(wallet, 500_000, height=198, script=my_script(wallet, 0, 1))
    token = TxOutput(0, b"\x6a\x04SLP\x00")
    fund(wallet, 546, height=199, script=my_script(wallet, 0, 2), extra_outputs=[token])
    payment = wallet.build_payment(OTHER_ADDRESS, 300_000, 1.0)
    wallet.add_unconfirmed_tx(wallet.sign(payment, "pw"))
    wallet.close()
    settings = QSettings(str(tmp_path / "gui.ini"), QSettings.Format.IniFormat)
    window = MainWindow(path, tmp_path, settings, [], lambda: None, lambda: None)
    window.show()
    yield window
    window.close()


def test_history(window, monkeypatch):
    table = window.history.table
    rows = table.visible_rows()
    # The last one is first
    assert [r.entry.height for r in rows] == [None, 199, 198, 100]
    assert rows[-1].balance == 1_000_000
    balance = window.wallet.balance()
    assert rows[0].balance == (
        balance.confirmed + balance.unconfirmed + balance.token_locked
    )
    status = [table.proxy.index(i, 0).data() for i in range(4)]
    assert status == ["Pending", "1 block", "2 blocks", "Confirmed"]
    assert table.proxy.index(3, 3).data() == "+10,000.00"

    # The label is saved, and can be searched
    table.selectRow(3)
    index = table.proxy.index(3, 2)
    assert table.model().setData(index, " First one ")
    assert window.wallet.tx_label(rows[3].entry.txid) == "First one"
    assert index.data() == "First one"
    for text, count in {
        "first": 1,
        "ONE first": 1,
        "first two": 0,
        "5,000.00": 1,
        "5000": 1,
        OTHER_ADDRESS: 1,
        rows[1].txid[:20]: 1,
        "": 4,
    }.items():
        window.history.search.setText(text)
        assert table.count() == count, text

    table.selectRow(3)
    clipboard = QApplication.clipboard()
    choose(table, "Copy transaction ID")
    assert clipboard.text() == rows[3].txid
    choose(table, "Copy amount")
    assert clipboard.text() == "10000.00"
    choose(table, "Copy raw transaction")
    tx = window.wallet.tx_details(rows[3].entry.txid).tx
    assert clipboard.text() == tx.serialize().hex()
    QTest.keyClick(table, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    assert clipboard.text() == rows[3].txid

    opened = []
    monkeypatch.setattr(TransactionDialog, "exec", lambda d: opened.append(texts(d)))
    choose(table, "Details…")
    QTest.keyClick(table, Qt.Key.Key_Return)
    assert len(opened) == 2
    assert rows[3].txid in opened[0] and "First one" in opened[0]
    table.selectRow(0)
    choose(table, "Details…")
    assert OTHER_ADDRESS in opened[2] and "Pending" in opened[2]
    assert "sat/byte" in opened[2]

    # There is no explorer for this network
    menu = table.make_menu(rows[0])
    assert not menu.actions()[-1].isEnabled()


def test_explorer(window, monkeypatch):
    urls = []
    monkeypatch.setattr(pages, "can_explore", lambda _: True)
    monkeypatch.setattr(
        "sieve.gui.widgets.QDesktopServices.openUrl", lambda u: urls.append(u.url())
    )
    for page in (window.history, window.addresses, window.coins):
        page.table.selectRow(0)
        choose(page.table, "View on explorer.e.cash")
    assert urls == [
        f"https://explorer.e.cash/tx/{window.history.table.current_row().txid}",
        "https://explorer.e.cash/address/"
        + window.addresses.table.current_row().address,
        f"https://explorer.e.cash/tx/{window.coins.table.current_row().txid}",
    ]


def test_addresses(window, monkeypatch):
    page, table = window.addresses, window.addresses.table
    window.show_page(page)
    counts = []
    for i in range(len(page.FILTERS)):
        page.filter.setCurrentIndex(i)
        counts.append(table.count())
    total, with_coins, unused, receiving, change = counts
    assert total == with_coins + unused == receiving + change
    # One of those that received something was spent, and there is the change
    assert with_coins == 3
    page.filter.setCurrentIndex(0)

    # The one that was spent is hidden, unless we want to see it
    retired = next(a for a in window.wallet.addresses() if a.tx_count and not a.sats)
    assert retired not in table.visible_rows()
    assert page.show_retired.text() == "Show retired (1)"
    page.show_retired.setChecked(True)
    assert table.count() == total + 1
    page.show_retired.setChecked(False)
    assert table.count() == total
    page.search.setText(retired.address)
    assert table.visible_rows() == [retired]
    page.search.clear()
    assert table.count() == total
    window.show_address_row(retired.address)
    assert page.show_retired.isChecked() and table.current_row() == retired
    first = table.visible_rows()[0]
    assert first == retired
    assert (first.key_path.chain, first.key_path.index) == (0, 0)

    table.selectRow(0)
    choose(table, "Copy address")
    assert QApplication.clipboard().text() == first.address
    window.wallet.set_address_label(first.address, "Shop")
    page.search.setText("shop")
    assert table.visible_rows() == [first]
    opened = []
    monkeypatch.setattr(AddressDialog, "exec", lambda d: opened.append(texts(d)))
    choose(table, "Show QR code…")
    assert first.address in opened[0] and "already used" in opened[0]
    choose(table, "Show transactions")
    assert window._stack.currentWidget() is window.history
    heights = {r.entry.height for r in window.history.table.visible_rows()}
    assert heights <= {100, None} and 100 in heights


def test_coins(window):
    table = window.coins.table
    rows = table.visible_rows()
    assert [r.coin.output.sats for r in rows] == sorted(
        (r.coin.output.sats for r in rows), reverse=True
    )
    status = {table.proxy.index(i, 0).data() for i in range(len(rows))}
    assert status == {"Confirmed", "Pending", "Locked"}
    table.selectRow(0)
    choose(table, "Copy outpoint")
    coin = rows[0].coin
    assert QApplication.clipboard().text() == (
        f"{hash_to_hex(coin.outpoint.txid)}:{coin.outpoint.index}"
    )
    choose(table, "Show address")
    assert window._stack.currentWidget() is window.addresses
    assert window.addresses.table.current_row().address == rows[0].address


def test_refresh_keeps_selection_and_edition(window):
    table = window.history.table
    table.selectRow(2)
    txid = table.current_row().entry.txid
    other = Wallet.open(window.wallet.store.path)
    fund(other, 700_000, height=199, script=my_script(other, 0, 3))
    window.backend.wallet_changed.emit()
    assert table.count() == 5
    assert table.current_row().entry.txid == txid

    # Nothing is lost if a block comes while a label is written
    table.edit_current()
    fund(other, 800_000, height=199, script=my_script(other, 0, 4))
    other.close()
    window.backend.wallet_changed.emit()
    assert table.state() == table.State.EditingState
    editor = table.findChild(QLineEdit)
    editor.setText("Still here")
    QTest.keyClick(editor, Qt.Key.Key_Return)
    wait_until(lambda: table.count() == 6)
    assert window.wallet.tx_label(txid) == "Still here"


def test_receive(window):
    page = window.receive
    address = page.address.text()
    assert address == window.wallet.address()
    page.label_.setText("Rent")
    page.label_.editingFinished.emit()
    assert window.wallet.address_label(address) == "Rent"
    click(page, "Copy address")
    assert QApplication.clipboard().text() == address
    # It changes when it is used
    script = next(
        s
        for s in map(bytes, window.wallet._paths)
        if window.wallet.address_of(s) == address
    )
    fund(window.wallet, 10_000, height=199, script=script)
    window.refresh()
    assert page.address.text() == window.wallet.address() != address
    assert page.label_.text() == ""


def test_send_form(window, monkeypatch):
    page = window.send
    window.show_page(page)
    assert not page.send_button.isEnabled()
    page.address.setText(f"{OTHER_ADDRESS}?amount=1234.5&label=Alice")
    assert page.address.text() == OTHER_ADDRESS
    assert (page.amount.text(), page.label_.text()) == ("1234.50", "Alice")
    assert page.message.text().startswith("Fee: ")
    # Not until it is synced
    assert not page.send_button.isEnabled()
    set_status(window, State.SYNCED, peers=(PEER,))
    assert page.send_button.isEnabled()

    for address, amount, error in (
        ("ecregtest:qqqq", "10", "address"),
        (OTHER_ADDRESS, "abc", "amount"),
        (OTHER_ADDRESS, "1e99999999", "amount"),
        (OTHER_ADDRESS, "0.01", ""),
        (OTHER_ADDRESS, "99999999", ""),
    ):
        page.address.setText(address)
        page.amount.setText(amount)
        assert not page.send_button.isEnabled()
        assert error in page.message.text().lower()
        assert page.message.objectName() == "error"

    page.send_all.setChecked(True)
    assert page.send_button.isEnabled() and not page.amount.isEnabled()
    payment = page._payment
    assert "will be received" in page.message.text()

    shown, sent = [], []

    def confirm(dialog):
        shown.append(texts(dialog))
        dialog.password.setText("pw")
        return True

    monkeypatch.setattr(PaymentDialog, "exec", confirm)
    monkeypatch.setattr(window.backend, "send", lambda *args: sent.append(args))
    click(page, "Review and send")
    assert OTHER_ADDRESS in shown[0] and "Alice" in shown[0]
    assert sent[0][1:] == ("pw", "Alice")
    assert [o.script for o in sent[0][0].tx.outputs] == [OTHER_SCRIPT]
    assert sent[0][0].fee == payment.fee
    # It can't be sent twice
    assert not page.send_button.isEnabled()


def test_status(window, monkeypatch):
    assert window.banner.isHidden()
    retried = []
    monkeypatch.setattr(window.backend, "retry", lambda: retried.append(1))
    set_status(window, State.OFFLINE, message="No node could be reached")
    assert window.banner.text == "No node could be reached"
    click(window.banner, "Try again")
    assert retried
    # More than what Qt can count
    set_status(window, State.SYNCING, "filters", 3 << 32, 6 << 32, peers=(PEER,))
    assert window.banner.isHidden()
    assert window._step.text() == "Downloading filters: 50%"
    assert window._progress.value() == 50
    set_status(window, State.SYNCED, peers=(PEER,))
    assert window._step.text() == "Block 199\n1 node"


def test_theme(window):
    for theme, expected in ((Theme.DARK, DARK), (Theme.LIGHT, LIGHT)):
        window._set_theme(theme)
        assert colors() is expected
        assert window._settings.value("theme") == theme.value
        background = window.grab().toImage().pixelColor(600, window.height() - 5)
        assert background.name() == expected.window


def test_nodes_dialog(window, monkeypatch):
    dialog = NodesDialog(window, [])
    assert dialog.automatic.isChecked() and not dialog.text.isEnabled()
    dialog.chosen.setChecked(True)
    for text in ("", "host:port", "a b:99999"):
        dialog.text.setPlainText(text)
        dialog.accept()
        assert dialog.error.text() and not dialog.result(), text
    dialog.text.setPlainText("my.node, [::1]:1234\n")
    dialog.accept()
    assert dialog.result() and dialog.nodes == ["my.node", "[::1]:1234"]

    nodes = []
    monkeypatch.setattr(window.backend, "set_nodes", nodes.append)
    window.set_nodes(dialog.nodes)
    assert nodes == [[("my.node", REGTEST.port), ("::1", 1234)]]
    assert window._settings.value("nodes/regtest") == "my.node [::1]:1234"
    dialog = NodesDialog(window, dialog.nodes)
    dialog.automatic.setChecked(True)
    dialog.accept()
    assert dialog.nodes == []


def test_localhost_node(window):
    dialog = NodesDialog(window, [])
    assert dialog.port.value() == REGTEST.port and not dialog.port.isEnabled()
    dialog.local.setChecked(True)
    assert dialog.port.isEnabled() and not dialog.text.isEnabled()
    dialog.accept()
    assert dialog.result() and dialog.nodes == [f"127.0.0.1:{REGTEST.port}"]

    dialog = NodesDialog(window, dialog.nodes)
    assert dialog.local.isChecked() and dialog.port.isEnabled()
    dialog.port.setValue(1234)
    dialog.accept()
    assert dialog.nodes == ["127.0.0.1:1234"]
    assert NodesDialog(window, dialog.nodes).port.value() == 1234

    # With other nodes, the list is needed
    nodes = ["127.0.0.1:1234", "my.node"]
    dialog = NodesDialog(window, nodes)
    assert dialog.chosen.isChecked() and not dialog.port.isEnabled()
    dialog.accept()
    assert dialog.nodes == nodes


def test_seed_password(window):
    dialog = SeedPasswordDialog(window)
    dialog.password.setText("wrong")
    dialog.accept()
    assert dialog.seed is None and not dialog.result()
    assert dialog.error.text() == "Wrong password"
    dialog.password.setText("pw")
    dialog.accept()
    assert dialog.seed.phrase == PHRASE


def test_create(app, tmp_path):
    path = tmp_path / "data" / "wallet.sieve"
    dialog = Welcome(None, path, MAINNET, can_open=True)
    click(dialog, "Create a new wallet")
    words = dialog._seed.phrase.split()
    assert f"12.  {words[11]}" in texts(dialog.phrase)
    dialog._go_next()
    for _, _, field in dialog.answers:
        field.setText("wrong")
    dialog._go_next()
    assert "is not right" in dialog.error.text()
    for number, _, field in dialog.answers:
        field.setText(f" {words[number].upper()} ")
    dialog._go_next()
    dialog._go_next()
    assert "empty" in dialog.error.text()
    dialog.password_1.setText("pw")
    dialog._go_next()
    assert "different" in dialog.error.text()
    dialog.password_2.setText("pw")
    assert not path.exists()
    dialog._go_next()
    assert dialog.result()
    wallet = Wallet.open(path)
    assert wallet.seed("pw").phrase == " ".join(words)
    wallet.close()

    # An existing file is never replaced
    dialog = Welcome(None, path, MAINNET, can_open=True)
    dialog._ask_password()
    assert dialog.path == path.with_name("wallet-2.sieve")


def test_restore(app, tmp_path):
    path = tmp_path / "wallet.sieve"
    dialog = Welcome(None, path, MAINNET, can_open=False)
    click(dialog, "Restore from a seed phrase")
    dialog.phrase_text.setPlainText("abandon " * 12)
    dialog._go_next()
    assert dialog._steps.currentWidget() is dialog.restore and dialog.error.text()
    # It has to be chosen
    dialog.phrase_text.setPlainText(PHRASE + "\n")
    dialog._go_next()
    assert "first used" in dialog.error.text()
    dialog.birthday.choice.setCurrentIndex(0)
    small = dialog.birthday.note.text()
    dialog.birthday.choice.setCurrentIndex(3)
    assert "2,4" in dialog.birthday.note.text() and "2,4" not in small
    dialog.birthday.choice.setCurrentIndex(1)
    dialog.advanced.setChecked(True)
    dialog.passphrase.setText("extra")
    dialog.account_path.setText("m/44'/145'/0'")
    dialog._go_next()
    dialog.password_1.setText("pw")
    dialog.password_2.setText("pw")
    dialog._go_next()
    wallet = Wallet.open(path)
    assert wallet.seed("pw") == Seed.from_phrase(PHRASE, "extra")
    assert wallet.account_path == "m/44'/145'/0'"
    assert format_birthday(wallet) == "478559"
    wallet.close()


def test_missing_qt():
    code = "import sys; sys.modules['PySide6'] = None; import sieve.gui as g; g.main()"
    env = {**os.environ, "PYTHONPATH": "src"}
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env
    )
    assert result.returncode == 1
    assert "pip install" in result.stderr and "Traceback" not in result.stderr


# With a node


@pytest.fixture(scope="module")
def node(tmp_path_factory):
    if not BITCOIND:
        pytest.skip("BITCOIND is not set")
    node = Node(
        tmp_path_factory.mktemp("gui") / "node",
        "-blockfilterindex=1",
        "-peerblockfilters=1",
    )
    node.rpc("createwallet", "w")
    node.generate(110)
    yield node
    node.stop()


@pytest.fixture
def application(app, tmp_path, node, messages):
    path = tmp_path / "gui.sieve"
    Wallet.create(path, REGTEST, Seed.generate(), "pw", birthday_height=1).close()
    application = Application(app, tmp_path, REGTEST, [f"127.0.0.1:{node.port}"])
    assert application.start(path)
    yield application
    application.window.close()
    assert not [t for t in threading.enumerate() if t.name == "sieve-network"]


def is_synced(window, height):
    return (
        window.backend.status.state is State.SYNCED
        and window.tip_height == height
        and window.send._can_send
    )


@pytest.mark.regtest
def test_receive_and_send(application, node, messages, monkeypatch):
    window = application.window
    wait_until(lambda: is_synced(window, 110))
    assert window.banner.isHidden()
    txid = node.rpc("sendtoaddress", window.receive.address.text(), 5000)
    node.generate(1)
    wait_until(lambda: window.history.table.count() == 1)
    wait_until(lambda: is_synced(window, 111))
    assert window._balance.text() == "5,000.00"
    row = window.history.table.visible_rows()[0]
    assert row.txid == txid
    # The time of the block, not the one when we found it
    assert row.time == node.rpc("getblockheader", node.rpc("getbestblockhash"))["time"]

    passwords = ["wrong", "pw"]

    def confirm(dialog):
        dialog.password.setText(passwords.pop(0))
        return True

    monkeypatch.setattr(PaymentDialog, "exec", confirm)
    address = node.rpc("getnewaddress")
    window.show_page(window.send)
    window.send.address.setText(address)
    window.send.amount.setText("1,000")
    window.send.label_.setText("Alice")
    click(window.send, "Review and send")
    wait_until(lambda: messages)
    assert "Wrong password" in messages.pop()
    # The form can be used again
    assert window.send.amount.text() == "1,000"
    wait_until(window.send.send_button.isEnabled)
    click(window.send, "Review and send")
    wait_until(lambda: window.history.table.count() == 2)
    wait_until(lambda: window._stack.currentWidget() is window.history)
    assert not messages
    sent = window.history.table.current_row()
    assert window.wallet.tx_label(sent.entry.txid) == "Alice"
    assert window.send.address.text() == ""
    wait_until(lambda: sent.txid in node.rpc("getrawmempool"))
    node.generate(1)
    wait_until(lambda: is_synced(window, 112))
    assert node.rpc("getreceivedbyaddress", address) == 1000
    assert window.history.table.current_row().entry.height == 112


@pytest.mark.regtest
def test_spent_meanwhile(application, node, messages):
    """The same seed is used somewhere else."""
    window = application.window
    wait_until(lambda: is_synced(window, node.rpc("getblockcount")))
    node.rpc("sendtoaddress", window.receive.address.text(), 5000)
    node.generate(1)
    wait_until(lambda: window.history.table.count() == 1)
    payment = window.wallet.build_payment(node.rpc("getnewaddress"), 100_000, 1.0)
    other = window.wallet.build_payment(node.rpc("getnewaddress"), 200_000, 1.0)
    tx = window.wallet.sign(other, "pw")
    node.rpc("sendrawtransaction", tx.serialize().hex())
    node.generate(1)
    window.backend.send(payment, "pw", "")
    wait_until(lambda: messages)
    assert "spent in the meantime" in messages[0]
    assert window.history.table.count() == 2


@pytest.mark.regtest
def test_lost_node(application, node, messages):
    window = application.window
    wait_until(lambda: is_synced(window, node.rpc("getblockcount")))
    window.set_nodes(["127.0.0.1:1"])
    wait_until(lambda: window.backend.status.state is State.OFFLINE)
    wait_until(lambda: window.banner.text == "No node could be reached")
    assert not window.send.send_button.isEnabled()
    window.set_nodes([f"127.0.0.1:{node.port}"])
    wait_until(lambda: is_synced(window, node.rpc("getblockcount")))
    assert window.banner.isHidden()
    node.stop()
    try:
        wait_until(lambda: window.banner.text)
    finally:
        node.start()
    node.rpc("loadwallet", "w")
    height = node.rpc("getblockcount") + 1
    node.generate(1)
    window.backend.retry()
    wait_until(lambda: is_synced(window, height))


@pytest.mark.regtest
def test_rescan(app, node, tmp_path, messages, monkeypatch):
    seed = Seed.generate()
    path = tmp_path / "new.sieve"
    wallet = Wallet.create(path, REGTEST, seed, "pw", birthday_height=1)
    node.rpc("sendtoaddress", wallet.address(), 5000)
    wallet.close()
    node.generate(5)
    height = node.rpc("getblockcount")
    path.unlink()
    Wallet.create(path, REGTEST, seed, "pw", birthday_height=height).close()
    application = Application(app, tmp_path, REGTEST, [f"127.0.0.1:{node.port}"])
    assert application.start(path)
    window = application.window
    wait_until(lambda: is_synced(window, height))
    assert window.history.table.count() == 0

    def choose_first(dialog):
        dialog.picker.choice.setCurrentIndex(0)
        return True

    monkeypatch.setattr(RescanDialog, "exec", choose_first)
    window.rescan()
    wait_until(lambda: window.history.table.count() == 1)
    wait_until(lambda: is_synced(window, height))
    window.rescan()
    wait_until(lambda: messages)
    assert "already searches" in messages[0]
    window.close()


@pytest.mark.regtest
def test_close_and_switch(app, node, tmp_path, messages):
    """The windows can be closed at any time."""
    paths = [tmp_path / f"{i}.sieve" for i in range(2)]
    for path in paths:
        Wallet.create(path, REGTEST, Seed.generate(), "pw", birthday_height=1).close()
    application = Application(app, tmp_path, REGTEST, [f"127.0.0.1:{node.port}"])
    start = time.monotonic()
    for i in range(12):
        assert application.open(paths[i % 2])
        process_events(0.005 * i)
    assert time.monotonic() - start < 20
    window = application.window
    wait_until(lambda: is_synced(window, node.rpc("getblockcount")))
    window.close()
    # The last one is opened by default
    application = Application(app, tmp_path, REGTEST, [f"127.0.0.1:{node.port}"])
    assert application.start(None)
    assert application.window.windowTitle().startswith("1 - Sieve")
    application.window.close()
    assert messages == []
