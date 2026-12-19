"""Tests of the wallet with made-up transactions."""

import itertools
import stat
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from sieve import cli, secp256k1
from sieve.keys import (
    DEFAULT_ACCOUNT_PATH,
    InvalidSeedPhrase,
    Seed,
    WrongPassword,
    encrypt,
)
from sieve.params import MAINNET, REGTEST
from sieve.paths import default_data_dir
from sieve.primitives import (
    NULL_HASH,
    OutPoint,
    Transaction,
    TxInput,
    TxOutput,
)
from sieve.script import decode_address, encode_address, p2pkh_script
from sieve.store import StoreError
from sieve.text import (
    PaymentRequest,
    format_payment_request,
    parse_payment_request,
)
from sieve.wallet import (
    DUST_SATS,
    GAP_LIMIT,
    SEARCH_AHEAD,
    PaymentError,
    Wallet,
)

PHRASE = "abandon " * 11 + "about"
OTHER_SCRIPT = p2pkh_script(b"\x02" * 33)
OTHER_ADDRESS = encode_address("ecregtest", OTHER_SCRIPT)
_counter = itertools.count(1)


@pytest.fixture
def wallet(tmp_path):
    wallet = Wallet.create(
        tmp_path / "w", REGTEST, Seed(PHRASE), "pw", birthday_height=1
    )
    add_headers(wallet, 0, 200)
    yield wallet
    # What is updated with each transaction must be the same as when it is loaded
    state = wallet_state(wallet)
    wallet.reload()
    assert wallet_state(wallet) == state
    wallet.close()


def wallet_state(wallet):
    return (
        dict(wallet._paths),
        dict(wallet._txs),
        dict(wallet._spent_by),
        dict(wallet._first_unused),
    )


def add_headers(wallet, first, count):
    blocks = [(next(_counter).to_bytes(32), None) for _ in range(count)]
    wallet.store.add_recent_blocks(first, blocks)


def my_script(wallet, chain=0, index=0):
    return next(s for s, c, i, _ in wallet.store.scripts() if (c, i) == (chain, index))


def fund(wallet, sats, height=100, script=None, extra_outputs=()):
    tx = Transaction(
        (TxInput(OutPoint(next(_counter).to_bytes(32), 0)),),
        (TxOutput(sats, script or my_script(wallet)), *extra_outputs),
    )
    if height is None:
        wallet.add_unconfirmed_tx(tx)
    else:
        wallet.add_block_txs([tx], height)
    return tx


def pay(wallet, sats, fee_rate=1.0):
    payment = wallet.build_payment(OTHER_ADDRESS, sats, fee_rate)
    return payment, wallet.sign(payment, "pw")


def check_signatures(payment, tx):
    for i, coin in enumerate(payment.coins):
        script = tx.inputs[i].script
        sig, hash_type, pubkey = script[1:65], script[65], script[67:]
        assert (script[0], hash_type, script[66], len(pubkey)) == (65, 0x41, 33, 33)
        assert p2pkh_script(pubkey) == coin.output.script
        msg_hash = tx.signature_hash(i, coin.output.script, coin.output.sats)
        assert secp256k1.schnorr_verify(pubkey, sig, msg_hash)


def test_file(tmp_path):
    path = tmp_path / "w"
    Wallet.create(path, REGTEST, Seed(PHRASE), "pw").close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert b"abandon" not in path.read_bytes()
    with pytest.raises(StoreError, match="already exists"):
        Wallet.create(path, REGTEST, Seed(PHRASE), "pw")
    wallet = Wallet.open(path)
    assert wallet.seed("pw") == Seed(PHRASE)
    with pytest.raises(WrongPassword):
        wallet.seed("PW")
    wallet.close()
    with pytest.raises(StoreError, match="no wallet"):
        Wallet.open(tmp_path / "missing")
    (tmp_path / "junk").write_bytes(b"not a database" * 100)
    with pytest.raises(StoreError, match="not a sieve file"):
        Wallet.open(tmp_path / "junk")


def test_seed_phrase():
    text = "  ABANDON " + "abandon\n" * 10 + "about "
    assert Seed.from_phrase(text) == Seed(PHRASE)
    assert "abandon" not in repr(Seed(PHRASE))
    for bad in ("abandon " * 12, "abandon", "", "sieve " * 12):
        with pytest.raises(InvalidSeedPhrase):
            Seed.from_phrase(bad)


def test_wallet_without_path_or_passphrase(tmp_path):
    """Files from before these were supported"""
    path = tmp_path / "w"
    wallet = Wallet.create(path, REGTEST, Seed(PHRASE), "pw")
    address = wallet.address()
    with wallet.store.transaction():
        wallet.store.set("account_path", None)
        wallet.store.set("encrypted_seed", encrypt(PHRASE, "pw"))
    wallet.close()
    wallet = Wallet.open(path)
    assert wallet.seed("pw") == Seed(PHRASE)
    assert wallet.account_path == DEFAULT_ACCOUNT_PATH
    assert wallet.address() == address
    wallet.close()


def test_switch_account(wallet):
    seed = wallet.seed("pw")
    path = "m/44'/899'/0'"
    first_address = wallet.address()
    _, pending = (fund(wallet, 100_000), pay(wallet, 1000)[1])
    wallet.add_unconfirmed_tx(pending)
    with pytest.raises(PaymentError, match="pending"):
        wallet.switch_account(seed, path)
    wallet.add_block_txs([pending], 150)

    wallet.switch_account(seed, "m/44h/899h/0h/")
    assert wallet.account_path == path
    assert wallet.history() == []
    script = p2pkh_script(seed.account(path).derive((0, 0)).pubkey)
    assert wallet.address() == encode_address("ecregtest", script) != first_address
    # The payments are signed with the keys of the new path
    fund(wallet, 50_000)
    check_signatures(*pay(wallet, 1000))

    wallet.switch_account(seed, DEFAULT_ACCOUNT_PATH)
    assert wallet.address() == first_address


def test_address_changes_after_use(wallet):
    first = wallet.address()
    assert decode_address("ecregtest", first) == my_script(wallet)
    fund(wallet, 1000)
    assert wallet.address() != first
    assert decode_address("ecregtest", wallet.address()) == my_script(wallet, 0, 1)


def test_gap_limit(wallet):
    def count(chain):
        return sum(c == chain for _, c, _, _ in wallet.store.scripts())

    assert count(0) == count(1) == SEARCH_AHEAD
    for index in (5, 25, 45):
        fund(wallet, 1000, script=my_script(wallet, 0, index))
        assert count(0) >= index + 1 + GAP_LIMIT
    assert count(1) == SEARCH_AHEAD


def test_payment_with_change(wallet):
    fund(wallet, 100_000)
    fund(wallet, 50_000)
    payment, tx = pay(wallet, 20_000)
    check_signatures(payment, tx)
    # Only the largest coin is needed
    assert len(tx.inputs) == 1
    assert payment.fee == len(tx.serialize())
    assert sorted(o.sats for o in tx.outputs) == [20_000, 80_000 - payment.fee]
    change = next(o for o in tx.outputs if o.script != OTHER_SCRIPT)
    assert change.script == my_script(wallet, 1, 0)

    wallet.add_unconfirmed_tx(tx)
    # Our own change can be spent immediately
    assert wallet.balance().unconfirmed == change.sats
    assert wallet.balance().confirmed == 50_000
    assert wallet.history()[-1].delta_sats == -20_000 - payment.fee
    second, tx2 = pay(wallet, 60_000)
    check_signatures(second, tx2)
    assert tx2.inputs[0].prevout.txid == tx.txid

    wallet.add_block_txs([tx], 150)
    assert wallet.balance().unconfirmed == 0


def test_payment_amounts(wallet):
    fund(wallet, 10_000)
    payment, tx = pay(wallet, None)
    assert payment.fee == len(tx.serialize())
    assert [o.sats for o in tx.outputs] == [10_000 - payment.fee]
    everything = tx.outputs[0].sats
    pay(wallet, everything)
    with pytest.raises(PaymentError, match="not enough"):
        pay(wallet, everything + 1)
    with pytest.raises(PaymentError, match="minimum"):
        pay(wallet, DUST_SATS - 1)
    # Change below the dust limit goes to the fee
    payment, tx = pay(wallet, everything - 100)
    assert len(tx.outputs) == 1
    assert payment.fee == 10_000 - (everything - 100)
    for rate in (0, 0.5, 1000, float("nan")):
        with pytest.raises(PaymentError, match="fee rate"):
            pay(wallet, 1000, rate)
    payment, tx = pay(wallet, 1000, 2.5)
    assert payment.fee >= 2.5 * len(tx.serialize())


def test_payment_size_limit(wallet):
    for _ in range(750):
        wallet._add_tx(
            Transaction(
                (TxInput(OutPoint(next(_counter).to_bytes(32), 0)),),
                (TxOutput(1000, my_script(wallet)),),
            ),
            100,
        )
    with pytest.raises(PaymentError, match="too large"):
        pay(wallet, None)


def test_unspendable_coins(wallet):
    with pytest.raises(PaymentError, match="not enough"):
        pay(wallet, 1000)
    # Received, but could still be double spent
    fund(wallet, 10_000, height=None)
    # May carry tokens
    fund(wallet, 20_000, extra_outputs=[TxOutput(0, b"\x6a\x04SLP\x00\x01\x01")])
    balance = wallet.balance()
    assert (balance.confirmed, balance.unconfirmed, balance.token_locked) == (
        0,
        10_000,
        20_000,
    )
    with pytest.raises(PaymentError, match="not enough"):
        pay(wallet, 1000)


def test_coinbase_maturity(wallet):
    coinbase = Transaction(
        (TxInput(OutPoint(NULL_HASH, 0xFFFFFFFF), b"\x01\x65"),),
        (TxOutput(5000, my_script(wallet)),),
    )
    # The tip is at height 199, so the next block is at 200
    wallet.add_block_txs([coinbase], 101)
    assert wallet.balance().immature == 5000
    add_headers(wallet, 200, 1)
    assert wallet.balance().confirmed == 5000
    pay(wallet, 1000)
    # It can't be in another block
    wallet.disconnect_blocks(100)
    assert wallet.balance().confirmed == wallet.balance().immature == 0
    assert wallet.history() == []


def test_several_coinbases(wallet):
    """They all have the same null input, but this is not a double spend."""
    coinbases = [
        Transaction(
            (TxInput(OutPoint(NULL_HASH, 0xFFFFFFFF), bytes([1, height])),),
            (TxOutput(5000, my_script(wallet)),),
        )
        for height in (50, 51, 52)
    ]
    for height, tx in enumerate(coinbases, 50):
        wallet.add_block_txs([tx], height)
    assert [e.txid for e in wallet.history()] == [tx.txid for tx in coinbases]
    assert wallet.balance().confirmed == 15_000
    # Spending one must not affect the others
    spend = Transaction(
        (TxInput(OutPoint(coinbases[0].txid, 0)),), (TxOutput(4000, OTHER_SCRIPT),)
    )
    wallet.add_block_txs([spend], 190)
    assert len(wallet.history()) == 4
    assert wallet.balance().confirmed == 10_000


def test_block_order_is_not_chronological(wallet):
    """A child can come before its parent in a block."""
    parent = Transaction(
        (TxInput(OutPoint(b"\x07" * 32, 0)),), (TxOutput(9000, my_script(wallet)),)
    )
    child = Transaction(
        (TxInput(OutPoint(parent.txid, 0)),), (TxOutput(8000, OTHER_SCRIPT),)
    )
    unrelated = Transaction(
        (TxInput(OutPoint(b"\x08" * 32, 0)),), (TxOutput(1, OTHER_SCRIPT),)
    )
    wallet.add_block_txs([child, unrelated, parent], 100)
    assert wallet.coins() == []
    assert [e.delta_sats for e in wallet.history()] == [9000, -9000]


def test_double_spend(wallet):
    """A pending payment and its descendants are dropped if its coin is spent."""
    funding = fund(wallet, 100_000)
    _, tx = pay(wallet, 20_000)
    wallet.add_unconfirmed_tx(tx)
    _, child = pay(wallet, 30_000)
    wallet.add_unconfirmed_tx(child)
    other = Transaction(
        (TxInput(OutPoint(funding.txid, 0)),), (TxOutput(90_000, OTHER_SCRIPT),)
    )
    with pytest.raises(PaymentError, match="already spent"):
        wallet.add_unconfirmed_tx(other)
    wallet.add_block_txs([other], 150)
    assert {e.txid for e in wallet.history()} == {funding.txid, other.txid}
    wallet.reload()
    assert wallet.coins() == []


def test_dropped_payment_frees_its_addresses_and_coins(wallet):
    first = fund(wallet, 100_000)
    second = fund(wallet, 90_000)
    # Both coins are spent by the payment, then only one by the other transaction
    _, tx = pay(wallet, 150_000)
    wallet.add_unconfirmed_tx(tx)
    _, child = pay(wallet, 30_000)
    wallet.add_unconfirmed_tx(child)
    assert wallet._first_unused[1] == 2
    other = Transaction(
        (TxInput(OutPoint(first.txid, 0)),), (TxOutput(90_000, OTHER_SCRIPT),)
    )
    wallet.add_block_txs([other], 150)
    assert [c.outpoint.txid for c in wallet.coins()] == [second.txid]
    assert wallet._first_unused[1] == 0
    pay(wallet, 80_000)


def test_state_survives_reload(wallet):
    fund(wallet, 100_000)
    _, tx = pay(wallet, 20_000)
    wallet.add_unconfirmed_tx(tx)
    _, child = pay(wallet, 30_000)
    wallet.add_unconfirmed_tx(child)
    before = wallet.balance(), wallet.history(), wallet.address()
    wallet.reload()
    assert (wallet.balance(), wallet.history(), wallet.address()) == before
    # Parents are broadcast first
    assert wallet.unconfirmed_txs() == [tx, child]


def run_cli(monkeypatch, capsys, path, *args, answers=(), **env):
    answers = iter(answers)
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    for name, value in {"SIEVE_PASSWORD": "pw", **env}.items():
        monkeypatch.setenv(name, value)
    wallet_option = ["-w", str(path)] if path else []
    monkeypatch.setattr("sys.argv", ["sieve", *wallet_option, *args])
    cli.main()
    return capsys.readouterr().out


def backup(output):
    lines = [line.strip().partition(":") for line in output.splitlines()]
    fields = {name: value.strip() for name, _, value in lines}
    return fields["Seed phrase"], fields["Birthday"]


def test_seed_command(tmp_path, monkeypatch, capsys):
    def sieve(name, *args, **env):
        return run_cli(monkeypatch, capsys, tmp_path / name, *args, **env)

    before = datetime.now(UTC).date()
    created = sieve("w", "create")
    phrase, birthday = backup(created)
    assert before <= date.fromisoformat(birthday) <= datetime.now(UTC).date()
    assert Seed.from_phrase(phrase).phrase == phrase
    assert backup(sieve("w", "seed")) == (phrase, birthday)
    with pytest.raises(SystemExit, match="wrong password"):
        sieve("w", "seed", SIEVE_PASSWORD="wrong")
    assert phrase not in capsys.readouterr().out

    # The path and the passphrase are needed too
    options = ("--path", "m/44h/899h/0h", "--passphrase", "--birthday", "661649")
    env = {"SIEVE_SEED_PHRASE": phrase, "SIEVE_PASSPHRASE": "a  b "}
    restored = sieve("p", "restore", *options, **env)
    assert "First address (m/44'/899'/0'/0/0): ecash:" in restored
    assert "Warning: the coins received before block 661649" in restored
    shown = sieve("p", "seed")
    assert "Passphrase:  a  b \n" in shown
    assert "Path:        m/44'/899'/0'\n" in shown
    assert sieve("p", "address") != sieve("w", "address")
    with pytest.raises(SystemExit, match="not a valid derivation path"):
        sieve(
            *("bad", "restore", "--path", "m/x", "--birthday", "700000"),
            SIEVE_SEED_PHRASE=phrase,
        )
    assert not (tmp_path / "bad").exists()

    # It is asked when it is not given
    env = {"SIEVE_SEED_PHRASE": phrase}
    restored = sieve("d", "restore", answers=[""], **env)
    assert "since September 2013  2,4" in restored
    assert "Warning: the coins received before block 661649" in restored
    assert backup(sieve("d", "seed")) == (phrase, "661649")
    answers = ["last year", "250000", "2999-01-01", "2014-02-03"]
    restored = sieve("q", "restore", answers=answers, **env)
    assert restored.count("Sorry") == 3
    assert "Warning" not in restored
    assert backup(sieve("q", "seed")) == (phrase, "2014-02-03")

    # The birthday is shown in a format that the restore command accepts
    for i, value in enumerate((birthday, "800000", "250001", "2013-09-01")):
        sieve(f"r{i}", "restore", "--birthday", value, SIEVE_SEED_PHRASE=phrase)
        assert backup(sieve(f"r{i}", "seed")) == (phrase, value)
        assert sieve(f"r{i}", "address") == sieve("w", "address")


def test_default_paths(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)

    def data_dir(platform, **env):
        with monkeypatch.context() as m:
            m.setattr("sys.platform", platform)
            for name in ("XDG_DATA_HOME", "LOCALAPPDATA"):
                m.delenv(name, raising=False)
            for name, value in env.items():
                m.setenv(name, str(value))
            return default_data_dir()

    other = tmp_path / "other"
    assert data_dir("linux") == home / ".local/share/sieve"
    assert data_dir("linux", XDG_DATA_HOME=other) == other / "sieve"
    assert data_dir("linux", XDG_DATA_HOME="relative") == home / ".local/share/sieve"
    assert data_dir("darwin") == home / "Library/Application Support/Sieve"
    assert data_dir("win32") == home / "AppData/Local/Sieve"
    assert data_dir("win32", LOCALAPPDATA=other) == other / "Sieve"

    # The wallet does not depend on the current directory
    directory = default_data_dir()
    assert tmp_path in directory.parents
    created = run_cli(monkeypatch, capsys, None, "create")
    path = directory / "wallet.sieve"
    assert f"Created {path}" in created
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    (tmp_path / "cwd").mkdir()
    monkeypatch.chdir(tmp_path / "cwd")
    address = run_cli(monkeypatch, capsys, None, "address")
    assert address == run_cli(monkeypatch, capsys, path, "address")
    with pytest.raises(SystemExit, match="already exists"):
        run_cli(monkeypatch, capsys, None, "create")
    # Another data directory has its own default wallet
    created = run_cli(monkeypatch, capsys, None, "--data-dir", str(other), "create")
    assert f"Created {other / 'wallet.sieve'}" in created


def test_estimate_filters():
    estimate = MAINNET.estimate_filters
    assert estimate(980_001, 981_000) == 95 * 1000
    assert estimate(661_648, 661_649) == 1700 + 95
    parts = [(250_001, 400_000), (400_001, 1_000_000)]
    assert sum(estimate(*part) for part in parts) == estimate(250_001, 1_000_000)
    assert estimate(5, 4) == 0
    assert REGTEST.estimate_filters(1, 100) == 0


def test_labels(wallet):
    address = wallet.address()
    wallet.set_address_label(address, "Rent é")
    tx = fund(wallet, 1000)
    other = fund(wallet, 2000, script=my_script(wallet, index=3))
    assert wallet.tx_label(tx.txid) == "Rent é"
    assert wallet.tx_label(other.txid) == ""
    wallet.set_tx_label(tx.txid, "January")
    for _ in range(2):
        assert wallet.tx_label(tx.txid) == "January"
        assert wallet.address_label(address) == "Rent é"
        wallet.reload()
    wallet.set_tx_label(tx.txid, "")
    wallet.set_address_label(address, "")
    assert wallet.tx_label(tx.txid) == wallet.address_label(address) == ""
    wallet.reload()
    assert not wallet._labels


def test_address_list_and_details(wallet):
    first = fund(wallet, 5000, height=10)
    fund(wallet, 700, height=20)
    tx = wallet.sign(wallet.build_payment(OTHER_ADDRESS, 5200), "pw")
    wallet.add_unconfirmed_tx(tx)
    infos = wallet.addresses()
    # The used one, and the next ones that are not used
    assert len(infos) == 1 + 2 * GAP_LIMIT
    assert len(wallet._paths) == 2 * SEARCH_AHEAD
    receive, change = infos[0], infos[40]
    assert (receive.tx_count, receive.sats) == (3, 0)
    assert infos[1].tx_count == 0
    details = wallet.tx_details(tx.txid)
    assert details.fee == 5700 - sum(o.sats for o in tx.outputs) > 0
    assert (change.key_path.chain, change.tx_count) == (1, int(len(tx.outputs) == 2))
    assert sum(i.sats for i in infos) == sum(c.output.sats for c in wallet.coins())
    assert all(p.is_mine and p.address == receive.address for p in details.inputs)
    paid = next(p for p in details.outputs if not p.is_mine)
    assert (paid.address, paid.output.sats) == (OTHER_ADDRESS, 5200)
    assert details.entry == wallet.history()[-1]

    received = wallet.tx_details(first.txid)
    assert received.fee is None
    assert received.inputs[0].output is None
    assert received.entry.delta_sats == 5000
    assert wallet.tx_details(b"unknown") is None


def test_payment_requests():
    def parse(text):
        return parse_payment_request(text, REGTEST)

    assert parse(f" {OTHER_ADDRESS}\n") == PaymentRequest(OTHER_ADDRESS)
    request = PaymentRequest(OTHER_ADDRESS, 123456, "Tea & cake 100%")
    uri = format_payment_request(request)
    assert uri == f"{OTHER_ADDRESS}?amount=1234.56&label=Tea%20%26%20cake%20100%25"
    assert parse(uri) == request
    assert parse(f"{OTHER_ADDRESS}?amount=100").sats == 10000
    for query, error in {
        "amount=1&op_return_raw=04": "not supported .op_return_raw",
        "amount=1&addr=x&amount=2": "not supported",
        "amount=1&amount=2": "several recipients",
        "amount=0": "must be positive",
        "amount=1.001": "2 decimals",
        "amount=1e99999999": "amount",
        "amount=1e99999": "not that many",
        "amount=nan": "must be positive",
        "amount": "not valid",
    }.items():
        with pytest.raises(ValueError, match=error):
            parse(f"{OTHER_ADDRESS}?{query}")
    with pytest.raises(ValueError, match="ecregtest"):
        parse("ecash:qzedhq7ktcsvqmgc2q58t97n3c28k762ky5ryvphuu")
