"""End-to-end tests with a Bitcoin ABC node.

Run with BITCOIND=/path/to/bitcoind. bitcoin-cli must be in the same directory.
"""

import asyncio
import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import ClassVar

import pytest
from mnemonic import Mnemonic

from sieve.chain import ChainStore
from sieve.discovery import find_peers
from sieve.gcs import build_filter, filter_header
from sieve.keys import DEFAULT_ACCOUNT_PATH, Seed
from sieve.p2p import NODE_NETWORK, FilterHeaders, NotAvailable, Peer, PeerError
from sieve.params import REGTEST, Checkpoint
from sieve.primitives import BlockHeader, Transaction, TxOutput
from sieve.script import encode_address, p2pkh_script
from sieve.serialize import hash256, hash_from_hex, hash_to_hex, ser_vector
from sieve.store import StoreError
from sieve.sync import FilterConflict, NotReady, SyncError, Synchronizer
from sieve.wallet import Wallet

BITCOIND = os.environ.get("BITCOIND")
pytestmark = [
    pytest.mark.regtest,
    pytest.mark.skipif(not BITCOIND, reason="BITCOIND is not set"),
]

PHRASE = "abandon " * 11 + "about"
SATS = 100


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Node:
    def __init__(self, datadir, *extra_args):
        self.port, self.rpc_port = free_port(), free_port()
        self.datadir = datadir
        self.extra_args = extra_args
        datadir.mkdir()
        self.start()

    def start(self):
        self.process = subprocess.Popen(
            [
                BITCOIND,
                "-regtest",
                f"-datadir={self.datadir}",
                f"-bind=127.0.0.1:{self.port}",
                f"-rpcport={self.rpc_port}",
                "-listenonion=0",
                "-avalanche=0",
                "-fallbackfee=10",
                "-printtoconsole=0",
                *self.extra_args,
            ]
        )

    def rpc(self, *args):
        result = subprocess.run(
            [
                Path(BITCOIND).with_name("bitcoin-cli"),
                "-regtest",
                f"-datadir={self.datadir}",
                f"-rpcport={self.rpc_port}",
                "-rpcwait",
                "-rpcwaittimeout=60",
                *map(str, args),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, (args, result.stderr)
        try:
            return json.loads(result.stdout)
        except ValueError:
            return result.stdout.strip()

    def generate(self, count, address=None):
        hashes = self.rpc(
            "generatetoaddress", count, address or self.rpc("getnewaddress")
        )
        self.wait_for_filters()
        return hashes

    def wait_for_filters(self):
        deadline = time.monotonic() + 30
        tip = self.rpc("getblockcount")
        while True:
            index = self.rpc("getindexinfo").get("basic block filter index")
            if index is None or index["best_block_height"] == tip:
                return
            assert time.monotonic() < deadline
            time.sleep(0.05)

    def stop(self):
        self.process.terminate()
        self.process.wait(60)


@pytest.fixture(scope="module")
def node(tmp_path_factory):
    node = Node(
        tmp_path_factory.mktemp("node") / "data",
        "-blockfilterindex=1",
        "-peerblockfilters=1",
    )
    try:
        node.rpc("createwallet", "w")
        node.generate(110)
        yield node
    finally:
        node.stop()


@pytest.fixture
def wallet(tmp_path, node):
    wallet = new_wallet(tmp_path / "w", os.urandom(16))
    yield wallet
    wallet.close()


def new_wallet(path, entropy=None, height=1):
    phrase = Mnemonic("english").to_mnemonic(entropy) if entropy else PHRASE
    return Wallet.create(path, REGTEST, Seed(phrase), "pw", birthday_height=height)


def open_chain(wallet):
    """The wallets that are in the same directory share their blocks"""
    return ChainStore.open(wallet.store.path.parent / "blocks", wallet.network)


def run_sync(wallet, *nodes, broadcast=None, peer_class=Peer):
    """Return the number of peers that are still connected at the end"""
    chain = open_chain(wallet)

    async def run():
        peers = [
            (peer_class if i == 0 else Peer)("127.0.0.1", n.port, REGTEST)
            for i, n in enumerate(nodes)
        ]
        for peer in peers:
            await peer.connect()
        synchronizer = Synchronizer(wallet, chain, peers)
        try:
            await synchronizer.sync()
            if broadcast:
                assert await synchronizer.broadcast(broadcast) == len(nodes)
            return len(synchronizer.peers)
        finally:
            await synchronizer.close()

    with closing(chain):
        return asyncio.run(run())


def wait_for_mempool(node, txid):
    deadline = time.monotonic() + 10
    while hash_to_hex(txid) not in node.rpc("getrawmempool"):
        assert time.monotonic() < deadline, "the node did not accept the transaction"
        time.sleep(0.05)


def pay(wallet, node, address, sats):
    payment = wallet.build_payment(address, sats)
    tx = wallet.sign(payment, "pw")
    with wallet.store.transaction():
        wallet.add_unconfirmed_tx(tx)
    run_sync(wallet, node, broadcast=tx)
    wait_for_mempool(node, tx.txid)
    return payment, tx


def test_receive_and_send(node, wallet, tmp_path):
    run_sync(wallet, node)
    assert wallet.balance().confirmed == 0

    node.rpc("sendtoaddress", wallet.address(), 1000)
    node.rpc("sendtoaddress", wallet.address(), 500)
    node.generate(1)
    run_sync(wallet, node)
    assert wallet.balance().confirmed == 1500 * SATS

    # The node checks our signatures
    destination = node.rpc("getnewaddress")
    payment, tx = pay(wallet, node, destination, 1200 * SATS)
    assert len(tx.inputs) == 2
    assert wallet.balance().confirmed + wallet.balance().unconfirmed == (
        300 * SATS - payment.fee
    )
    # Spend our own unconfirmed change, and everything else
    sweep, sweep_tx = pay(wallet, node, destination, None)
    assert wallet.coins() == []
    node.generate(1)
    run_sync(wallet, node)
    assert wallet.unconfirmed_txs() == []
    assert node.rpc("getreceivedbyaddress", destination) == pytest.approx(
        1500 - (payment.fee + sweep.fee) / SATS
    )
    history = wallet.history()
    assert len(history) == 4
    assert sum(entry.delta_sats for entry in history) == 0
    assert {sweep_tx.txid, tx.txid} < {entry.txid for entry in history}


def test_restore(node, wallet, tmp_path):
    """Payments are found from the seed, past the first batch of addresses."""
    scripts = {(c, i): s for s, c, i, _ in wallet.store.scripts()}
    for index in (39, 19, 0):
        address = encode_address(REGTEST.address_prefix, scripts[0, index])
        node.rpc("sendtoaddress", address, 100)
        node.generate(1)
    run_sync(wallet, node)
    # This one is in an address that is only known after the others are found
    late = next(s for s, c, i, _ in wallet.store.scripts() if (c, i) == (0, 45))
    node.rpc("sendtoaddress", encode_address(REGTEST.address_prefix, late), 7)
    node.generate(1)
    run_sync(wallet, node)
    assert wallet.balance().confirmed == 307 * SATS

    seed = wallet.seed("pw")
    restored = Wallet.create(
        tmp_path / "restored", REGTEST, seed, "other", birthday_height=1
    )
    run_sync(restored, node)
    assert restored.balance() == wallet.balance()
    assert [(e.txid, e.height) for e in restored.history()] == [
        (e.txid, e.height) for e in wallet.history()
    ]
    restored.close()


def test_back_scan(node, wallet):
    """New addresses are searched in the blocks that were already scanned."""
    # Both are unknown until the payment to the address 39 is found
    account = wallet.seed("pw").account(DEFAULT_ACCOUNT_PATH)
    far = [p2pkh_script(account.derive((0, i)).pubkey) for i in (50, 39)]
    for script in far:
        node.rpc("sendtoaddress", encode_address("ecregtest", script), 10)
        node.generate(1)
    run_sync(wallet, node)
    assert wallet.balance().confirmed == 20 * SATS


def test_reorg(node, wallet):
    node.rpc("sendtoaddress", wallet.address(), 1000)
    (block,) = node.generate(1)
    coinbase_script = wallet.address()
    node.generate(1, coinbase_script)
    run_sync(wallet, node)
    assert wallet.balance().confirmed == 1000 * SATS
    assert wallet.balance().immature > 0
    old_tip = wallet.tip_height

    # The payment is mined again in another block, the coinbase is gone
    node.rpc("invalidateblock", block)
    node.generate(4)
    run_sync(wallet, node)
    height, block_hash, _ = wallet.store.recent_blocks()[-1]
    assert height == wallet.tip_height == old_tip + 2
    assert hash_to_hex(block_hash) == node.rpc("getbestblockhash")
    assert wallet.balance().confirmed == 1000 * SATS
    assert wallet.balance().immature == 0
    assert len(wallet.history()) == 1


class CountingPeer(Peer):
    """Remembers which filters and headers were downloaded"""

    filters: ClassVar[list[int]] = []
    headers = 0

    async def get_filters(self, start_height, block_hashes):
        self.filters.extend(range(start_height, start_height + len(block_hashes)))
        return await super().get_filters(start_height, block_hashes)

    async def get_headers(self, locator):
        headers = await super().get_headers(locator)
        CountingPeer.headers += len(headers)
        return headers


@pytest.fixture
def counter():
    CountingPeer.filters.clear()
    CountingPeer.headers = 0
    return CountingPeer


def test_shared_blocks(node, tmp_path, counter):
    """A wallet only downloads what the others did not need"""
    tip = node.rpc("getblockcount")
    checkpoint = tip - 10
    network = with_checkpoints(node, 0, checkpoint)
    recent = new_wallet(tmp_path / "recent", os.urandom(16), height=tip - 4)
    recent.network = network
    node.rpc("sendtoaddress", recent.address(), 10)
    node.generate(1)
    tip += 1
    run_sync(recent, node, peer_class=counter)
    assert counter.filters == list(range(checkpoint + 1, tip + 1))
    assert counter.headers == tip - checkpoint
    assert recent.balance().confirmed == 10 * SATS

    # This one needs older filters
    counter.filters.clear()
    counter.headers = 0
    old = new_wallet(tmp_path / "old", height=2)
    old.network = network
    run_sync(old, node, peer_class=counter)
    assert sorted(counter.filters) == list(range(2, checkpoint + 1))
    # Nodes send all the headers that follow, up to 2000
    assert counter.headers == tip

    # And this one needs nothing but the block
    counter.filters.clear()
    copy = Wallet.create(
        tmp_path / "copy", REGTEST, recent.seed("pw"), "pw", birthday_height=1
    )
    copy.network = network
    run_sync(copy, node, peer_class=counter)
    assert counter.filters == [1]
    assert copy.balance() == recent.balance()

    # The file can be deleted
    history = recent.history()
    (tmp_path / "blocks/regtest.chain").unlink()
    run_sync(recent, node)
    assert recent.history() == history
    for wallet in (recent, old, copy):
        wallet.close()


@pytest.mark.parametrize("recent_blocks", [100, 2])
def test_reorg_while_closed(node, tmp_path, monkeypatch, recent_blocks):
    """The blocks of a wallet are replaced when another one is synced"""
    monkeypatch.setattr("sieve.store.RECENT_BLOCKS", recent_blocks)
    monkeypatch.setattr("sieve.sync.RECENT_BLOCKS", recent_blocks)
    start = node.rpc("getblockcount") - 5
    wallet = new_wallet(tmp_path / "w", os.urandom(16), height=start)
    other = new_wallet(tmp_path / "other", os.urandom(16), height=start)
    node.rpc("sendtoaddress", wallet.address(), 30)
    node.generate(1)
    node.rpc("sendtoaddress", wallet.address(), 1000)
    (block,) = node.generate(1)
    node.generate(2, wallet.address())
    run_sync(wallet, node)
    assert wallet.balance().confirmed == 1030 * SATS
    assert wallet.balance().immature > 0
    wallet.close()

    node.rpc("invalidateblock", block)
    node.generate(1)
    # Their chain is longer, and the payment is in a later block
    node.generate(4)
    run_sync(other, node)
    other.close()

    wallet = Wallet.open(tmp_path / "w")
    old_tip = wallet.tip_height
    run_sync(wallet, node)
    assert wallet.tip_height == old_tip + 2
    assert len(wallet.store.recent_blocks()) <= recent_blocks
    assert wallet.balance().confirmed == 1030 * SATS
    assert wallet.balance().immature == 0
    assert len(wallet.history()) == 2
    for entry in wallet.history():
        confirmed = node.rpc("gettransaction", hash_to_hex(entry.txid))
        assert entry.height == confirmed["blockheight"]
    wallet.close()


def test_rescan(node, tmp_path, counter):
    """Searching older blocks later gives the same result as a full restore"""
    seed = Seed(Mnemonic("english").generate())
    old_tip = node.rpc("getblockcount")
    full = Wallet.create(
        tmp_path / "full", REGTEST, seed, "pw", birthday_height=old_tip
    )
    addresses = [full.address()]
    for amount in (70, 30):
        node.rpc("sendtoaddress", addresses[0], amount)
        node.generate(1)
        run_sync(full, node)
    start = full.tip_height + 1
    node.rpc("sendtoaddress", full.address(), 500)
    node.generate(1)
    run_sync(full, node)
    # This one spends coins from before the birthday, and its change comes back to us
    pay(full, node, node.rpc("getnewaddress"), 550 * SATS)
    node.generate(1)
    run_sync(full, node)

    wallet = Wallet.create(tmp_path / "w", REGTEST, seed, "pw", birthday_height=start)
    counter.filters.clear()

    def rescan(time_=None, height=None):
        async def run():
            peer = counter("127.0.0.1", node.port, REGTEST)
            await peer.connect()
            with closing(open_chain(wallet)) as chain:
                synchronizer = Synchronizer(wallet, chain, [peer])
                try:
                    await synchronizer.set_birthday(time_, height)
                    await synchronizer.sync()
                finally:
                    await synchronizer.close()

        asyncio.run(run())

    run_sync(wallet, node)
    assert len(wallet.history()) < len(full.history())
    for height in (start, start + 1):
        with pytest.raises(SyncError, match=f"already searches .* since {start} "):
            rescan(height=height)
    with pytest.raises(SyncError, match="already searches"):
        rescan(time_=int(time.time()) + 10 * 24 * 3600)
    rescan(height=old_tip)
    assert wallet.history() == full.history()
    assert wallet.balance() == full.balance()
    assert set(wallet.coins()) == set(full.coins())
    assert wallet.store.scripts() == full.store.scripts()
    assert counter.filters == []

    # The blocks that were already searched are still checked after a reorganization
    wallet.set_birthday(None, 1)
    block = node.rpc("getblockhash", wallet.tip_height)
    node.rpc("invalidateblock", block)
    node.generate(2)
    run_sync(wallet, node)
    run_sync(full, node)
    assert wallet.history() == full.history()
    assert wallet.tip_height == full.tip_height == node.rpc("getblockcount")
    wallet.close()
    full.close()


def test_simultaneous_syncs(node, tmp_path):
    wallets = [new_wallet(tmp_path / f"w{i}", os.urandom(16)) for i in range(3)]
    for wallet in wallets:
        node.rpc("sendtoaddress", wallet.address(), 10)
        wallet.close()
    node.generate(1)
    processes = [
        subprocess.Popen(
            [
                *(sys.executable, "-m", "sieve", "-w", tmp_path / f"w{i}"),
                *("sync", f"--peer=127.0.0.1:{node.port}"),
            ],
            stdout=subprocess.PIPE,
            text=True,
            env=os.environ | {"PYTHONPATH": str(Path(__file__).parents[1] / "src")},
        )
        for i in range(3)
    ]
    for process in processes:
        assert "10.00 XEC" in process.communicate(timeout=60)[0]


def with_checkpoints(node, *heights):
    """Our network, with these blocks as checkpoints"""
    return replace(
        REGTEST,
        checkpoints=tuple(
            Checkpoint(h, hash_from_hex(node.rpc("getblockhash", h))) for h in heights
        ),
        last_filter_header=hash_from_hex(
            node.rpc("getblockfilter", node.rpc("getblockhash", heights[-1]))["header"]
        ),
    )


def test_old_headers(node, tmp_path, counter):
    """The headers before the last checkpoint are only downloaded when needed"""
    network = with_checkpoints(node, 0, 40, 80)
    tip = node.rpc("getblockcount")

    def sync(name, height, peer_class=counter):
        counter.headers = 0
        wallet = new_wallet(tmp_path / name, os.urandom(16), height=height)
        wallet.network = network
        try:
            run_sync(wallet, node, peer_class=peer_class)
        finally:
            with closing(open_chain(wallet)) as chain:
                heights = chain.header_range()
                hashes = chain.block_hashes(*heights)
            wallet.close()
        assert len(hashes) == heights[1] - heights[0] + 1
        assert hash_to_hex(hashes[0]) == node.rpc("getblockhash", heights[0])
        return heights

    assert sync("recent", 81) == (80, tip)
    assert counter.headers == tip - 80

    class OtherChainPeer(Peer):
        """Serves old headers of another chain, which are not ours"""

        async def get_headers(self, locator):
            headers = await super().get_headers(locator)
            if not headers or len(locator) > 1:
                return headers
            previous = headers[0].prev_hash
            result = []
            for header in headers:
                result.append(replace(header, prev_hash=previous, time=header.time + 1))
                previous = result[-1].hash
            return result

    with pytest.raises(SyncError, match="no usable peer"):
        sync("lied", 50, OtherChainPeer)
    assert sync("middle", 80) == (40, tip)
    assert sync("old", 1) == (0, tip)


def test_fork_before_checkpoint(node, wallet, tmp_path):
    """A chain without the last checkpoint is refused, even if it has more work"""
    run_sync(wallet, node)
    tip = wallet.tip_height
    wallet.network = with_checkpoints(node, 0, tip - 1)
    block = node.rpc("getblockhash", tip - 1)
    node.rpc("invalidateblock", block)
    try:
        node.generate(5)
        with pytest.raises(SyncError, match="no usable peer"):
            run_sync(wallet, node)
        assert wallet.tip_height == tip
        # The same when we did not know the checkpoint
        other = new_wallet(tmp_path / "other")
        real, other.network = wallet.network, replace(REGTEST)
        (tmp_path / "blocks/regtest.chain").unlink()
        run_sync(other, node)
        assert other.tip_height == tip + 3
        other.network = real
        with pytest.raises(SyncError, match="no usable peer"):
            run_sync(other, node)
        other.close()
    finally:
        node.rpc("reconsiderblock", block)
        bad = node.rpc("getblockhash", tip - 1)
        if bad != block:
            node.rpc("invalidateblock", bad)
        node.generate(1)


class LyingPeer(Peer):
    """Serves false filters, with the filter headers that match them"""

    node = None
    lies: ClassVar[dict[int, bytes]] = {}
    base = None

    async def get_filter_headers(self, start_height, block_hashes):
        last = start_height + len(block_hashes) - 1
        hashes = [
            hash_from_hex(self.node.rpc("getblockhash", h)) for h in range(1, last)
        ]
        real = await super().get_filter_headers(1, [*hashes, block_hashes[-1]])
        header = self.base or real.prev_header
        result = []
        for height, real_hash in enumerate(real.hashes, 1):
            lie = self.lies.get(height)
            filter_hash = hash256(lie) if lie is not None else real_hash
            if height < start_height:
                header = filter_header(filter_hash, header)
            else:
                result.append(filter_hash)
        return FilterHeaders(header, result)

    async def get_filters(self, start_height, block_hashes):
        filters = await super().get_filters(start_height, block_hashes)
        return [self.lies.get(h, f) for h, f in enumerate(filters, start_height)]


def filter_without(node, height, script, extra=()):
    """The filter of a block, if it did not have this script"""
    block_hash = node.rpc("getblockhash", height)
    scripts = {bytes.fromhex(s["hex"]) for s in block_script_infos(node, block_hash)}
    scripts = {s for s in scripts if s[:1] != b"\x6a"}
    real = build_filter(hash_from_hex(block_hash), scripts)
    assert real.hex() == node.rpc("getblockfilter", block_hash)["filter"]
    assert script is None or script in scripts
    return build_filter(hash_from_hex(block_hash), scripts - {script} | set(extra))


def block_script_infos(node, block_hash):
    for tx in node.rpc("getblock", block_hash, 3)["tx"]:
        yield from (output["scriptPubKey"] for output in tx["vout"])
        yield from (i["prevout"]["scriptPubKey"] for i in tx["vin"] if "prevout" in i)


@pytest.fixture
def liar(node, monkeypatch):
    monkeypatch.setattr(LyingPeer, "node", node)
    monkeypatch.setattr(LyingPeer, "lies", {})
    monkeypatch.setattr(LyingPeer, "base", None)
    return LyingPeer


def first_script(wallet):
    return next(s for s, c, i, _ in wallet.store.scripts() if (c, i) == (0, 0))


@pytest.mark.parametrize("lie", ["payment", "spending", "extra", "base", "junk"])
def test_liar_is_found(node, wallet, tmp_path, liar, caplog, lie):
    node.rpc("sendtoaddress", wallet.address(), 1000)
    node.generate(1)
    run_sync(wallet, node)
    height = wallet.tip_height
    script = first_script(wallet)
    pay(wallet, node, node.rpc("getnewaddress"), None)
    node.generate(3)
    run_sync(wallet, node)
    assert wallet.balance().confirmed == 0
    liar.lies = {
        "payment": {height: filter_without(node, height, script)},
        "spending": {height + 1: filter_without(node, height + 1, script)},
        # These blocks are empty
        "extra": {height + 3: filter_without(node, height + 3, None, [b"extra"])},
        "base": {},
        "junk": {height: b"\x05junk"},
    }[lie]
    if lie == "base":
        liar.base = b"\x01" * 32

    (tmp_path / "new").mkdir()
    restored = Wallet.create(
        tmp_path / "new/w", REGTEST, wallet.seed("pw"), "pw", birthday_height=1
    )
    assert run_sync(restored, node, node, peer_class=liar) == 1
    assert "served a false filter for block" in caplog.text
    if lie != "base":
        assert f"for block {next(iter(liar.lies))}," in caplog.text
    assert restored.history() == wallet.history()
    with closing(open_chain(restored)) as chain:
        last_header = chain.filter(height + 3)[0]
    block_hash = node.rpc("getblockhash", height + 3)
    real = node.rpc("getblockfilter", block_hash)["header"]
    assert hash_to_hex(last_header) == real
    restored.close()


def test_false_filters_are_replaced(node, wallet, tmp_path, liar, caplog):
    """An honest peer is only found after a sync with one that lies"""
    other = Wallet.create(
        tmp_path / "other", REGTEST, wallet.seed("pw"), "pw", birthday_height=1
    )
    node.rpc("sendtoaddress", wallet.address(), 1000)
    node.generate(3)
    height = node.rpc("getblockcount") - 2
    lie = filter_without(node, height, first_script(wallet))
    liar.lies = {height: lie}
    for victim in (wallet, other):
        run_sync(victim, node, peer_class=liar)
        assert victim.history() == []
    assert "false" not in caplog.text

    run_sync(wallet, node)
    assert f"The filters from block {height} were false" in caplog.text
    assert wallet.balance().confirmed == 1000 * SATS
    # The shared filters are right now, so this one has to notice it by itself
    run_sync(other, node)
    assert other.history() == wallet.history()
    other.close()

    # And the liar can't replace them again, with or without new blocks
    for _ in range(2):
        caplog.clear()
        with pytest.raises(SyncError, match="no usable peer"):
            run_sync(wallet, node, peer_class=liar)
        assert f"served a false filter for block {height}," in caplog.text
        assert run_sync(wallet, node, node, peer_class=liar) == 1
        assert wallet.balance().confirmed == 1000 * SATS
        node.generate(1)


def test_old_filters_are_proved(node, wallet, liar, caplog):
    """A single peer can't lie about the filters before the last checkpoint"""
    node.rpc("sendtoaddress", wallet.address(), 1000)
    node.generate(3)
    tip = node.rpc("getblockcount")
    wallet.network = with_checkpoints(node, 0, tip - 1)
    liar.lies = {tip - 2: filter_without(node, tip - 2, first_script(wallet))}
    with pytest.raises(SyncError, match="no usable peer"):
        run_sync(wallet, node, peer_class=liar)
    assert "served a false filter" in caplog.text
    # It looks honest if it forgets to change the filter headers of the next blocks
    caplog.clear()
    lie_about_headers = LyingPeer.get_filter_headers

    class SmarterPeer(liar):
        async def get_filter_headers(self, start_height, block_hashes):
            if start_height + len(block_hashes) - 1 >= tip:
                return await Peer.get_filter_headers(self, start_height, block_hashes)
            return await lie_about_headers(self, start_height, block_hashes)

    with pytest.raises(SyncError, match="no usable peer"):
        run_sync(wallet, node, peer_class=SmarterPeer)
    assert "served a false filter" in caplog.text
    run_sync(wallet, node, node, peer_class=SmarterPeer)
    assert wallet.balance().confirmed == 1000 * SATS


def test_unclear_conflict(node, wallet, liar, monkeypatch):
    """Stop if the block does not tell who is right"""
    tip = node.rpc("getblockcount")
    liar.lies = {tip: filter_without(node, tip, None, [b"extra"])}
    with monkeypatch.context() as m:
        m.setattr("sieve.sync.plausible_filters", lambda _, filters: set(filters))
        with pytest.raises(FilterConflict, match=f"disagree .* block {tip},"):
            run_sync(wallet, node, node, peer_class=liar)
        with closing(open_chain(wallet)) as chain:
            assert chain.filter_range() is None
        run_sync(wallet, node)
        with pytest.raises(FilterConflict, match=f"another filter for block {tip} "):
            run_sync(wallet, node, peer_class=liar)

    # Without this, we can't know who is right about the older filters either
    wallet.network = replace(REGTEST, last_filter_header=None)
    liar.base = b"\x01" * 32
    with pytest.raises(FilterConflict, match="other filters before block 1"):
        run_sync(wallet, node, peer_class=liar)
    (wallet.store.path.parent / "blocks/regtest.chain").unlink()
    with pytest.raises(FilterConflict, match=r"disagree .* before block 1:"):
        run_sync(wallet, node, node, peer_class=liar)


def test_lying_peers(node, wallet, tmp_path):
    """Other ways to be dishonest"""

    class BrokenPeer(Peer):
        """Serves filters that don't match their hashes"""

        async def get_filters(self, start_height, block_hashes):
            filters = await super().get_filters(start_height, block_hashes)
            return [b"\x00", *filters[1:]]

    with pytest.raises(SyncError, match="no usable peer"):
        run_sync(wallet, node, peer_class=BrokenPeer)
    # The honest peer is used instead
    run_sync(wallet, node, node, peer_class=BrokenPeer)

    class CheatingPeer(Peer):
        """Serves headers without proof of work"""

        async def get_headers(self, locator):
            headers = await super().get_headers(locator)
            return [replace(h, nonce=h.nonce ^ 1) for h in headers[:1]]

    (tmp_path / "new").mkdir()
    other = new_wallet(tmp_path / "new/other")
    with pytest.raises(SyncError, match="no usable peer"):
        run_sync(other, node, peer_class=CheatingPeer)
    other.close()


def test_late_peer(node, wallet, tmp_path, monkeypatch):
    """A peer that receives a block a bit later than the others is not dropped."""
    other = Node(tmp_path / "data", "-blockfilterindex=1", "-peerblockfilters=1")
    try:
        address = f"127.0.0.1:{node.port}"
        other.rpc("addnode", address, "onetry")
        deadline = time.monotonic() + 30
        while other.rpc("getbestblockhash") != node.rpc("getbestblockhash"):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        other.rpc("disconnectnode", address)
        other.wait_for_filters()
        assert run_sync(wallet, node, other) == 2

        (block_hash,) = node.generate(1)
        block = node.rpc("getblock", block_hash, 0)
        timer = threading.Timer(1, other.rpc, ("submitblock", block))
        timer.start()
        assert run_sync(wallet, node, other) == 2
        timer.join()

        # Even if it takes longer, in which case the others are enough for now
        monkeypatch.setattr("sieve.sync.FILTER_RETRY_DELAYS", (0.1,))
        node.generate(1)
        for nodes in ((node, other), (other, node)):
            node.rpc("sendtoaddress", wallet.address(), 10)
            node.generate(1)
            assert run_sync(wallet, *nodes) == 2
            assert wallet.tip_height == node.rpc("getblockcount")
        assert wallet.balance().confirmed == 20 * SATS
        # But it is if it never receives it
        monkeypatch.setattr("sieve.sync.MAX_LATENESS", -1)
        assert run_sync(wallet, node, other) == 1
    finally:
        other.stop()


def test_filter_index_is_late(node, wallet):
    """Nodes announce blocks before their filters are available"""
    failures = 3

    class IndexingPeer(Peer):
        async def get_filter_headers(self, start_height, block_hashes):
            nonlocal failures
            if failures:
                failures -= 1
                raise NotAvailable("not indexed yet")
            return await super().get_filter_headers(start_height, block_hashes)

    assert run_sync(wallet, node, peer_class=IndexingPeer) == 1
    assert failures == 0


def test_all_filters_are_late(node, wallet, monkeypatch):
    """The only peer is kept, and asked again soon"""
    monkeypatch.setattr("sieve.sync.FILTER_RETRY_DELAYS", (0.01,))
    monkeypatch.setattr("sieve.sync.LATE_CHECK_INTERVAL", 0.05)

    class IndexingPeer(Peer):
        is_ready = False

        async def get_filter_headers(self, start_height, block_hashes):
            if not self.is_ready:
                raise NotAvailable("not indexed yet")
            return await super().get_filter_headers(start_height, block_hashes)

    async def run():
        peer = IndexingPeer("127.0.0.1", node.port, REGTEST)
        await peer.connect()
        with closing(open_chain(wallet)) as chain:
            synchronizer = Synchronizer(wallet, chain, [peer])
            try:
                with pytest.raises(NotReady, match="don't have the filters"):
                    await synchronizer.sync()
                assert synchronizer.peers == [peer] and not synchronizer.liars
                await asyncio.wait_for(synchronizer.wait_for_block(), 5)
                peer.is_ready = True
                await synchronizer.sync()
                assert wallet.tip_height == node.rpc("getblockcount")
                # There is no need to hurry anymore
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(synchronizer.wait_for_block(), 0.5)
            finally:
                await synchronizer.close()

    asyncio.run(run())


def test_relays(node, wallet, monkeypatch):
    """The peers that serve filters don't know our blocks and transactions"""
    monkeypatch.setattr("sieve.sync.BLOCK_RETRY_DELAYS", (0.01, 0.01))
    asked = []

    class RecordingPeer(Peer):
        name = "filters"
        error = None

        async def get_block(self, header):
            asked.append(self.name)
            if self.error:
                raise self.error
            return await super().get_block(header)

        async def send_transaction(self, tx):
            asked.append(self.name)
            if self.error:
                raise self.error
            await super().send_transaction(tx)

    async def connect(name):
        peer = RecordingPeer("127.0.0.1", node.port, REGTEST)
        peer.name = name
        await peer.connect()
        return peer

    def receive():
        asked.clear()
        node.rpc("sendtoaddress", wallet.address(), 1000)
        node.generate(1)

    async def run():
        relays = []
        searches = 0

        async def find_relays(current):
            nonlocal searches
            searches += 1
            assert peer in current
            relays[:] = [await connect("relay") for _ in range(2)]
            return list(relays)

        peer = await connect("filters")
        with closing(open_chain(wallet)) as chain:
            synchronizer = Synchronizer(wallet, chain, [peer], find_relays=find_relays)
            try:
                # They are only connected when they are needed
                await synchronizer.sync()
                assert (asked, searches) == ([], 0)
                receive()
                await synchronizer.sync()
                assert (asked, searches) == (["relay"], 1)
                assert wallet.balance().confirmed == 1000 * SATS
                asked.clear()
                tx = wallet.sign(wallet.build_payment(wallet.address(), 10000), "pw")
                assert await synchronizer.broadcast(tx) == 2
                assert (asked, searches) == (["relay"] * 2, 1)
                wait_for_mempool(node, tx.txid)

                # Those that don't have a block yet are kept
                receive()
                for relay in relays:
                    relay.error = NotAvailable("no such block")
                await synchronizer.sync()
                assert asked == ["relay"] * 4 + ["filters"]
                assert (searches, synchronizer._relays) == (1, relays)

                # Nobody has it: no peer is dropped, and it is found later
                receive()
                peer.error = NotAvailable("no such block")
                with pytest.raises(NotReady, match="no node has the block"):
                    await synchronizer.sync()
                assert synchronizer.peers == [peer]
                peer.error = None
                for relay in relays:
                    relay.error = None
                await synchronizer.sync()
                assert asked[-1] == "relay"
                assert wallet.tip_height == node.rpc("getblockcount")

                # The ones that fail are replaced
                receive()
                old = list(relays)
                for relay in old:
                    relay.error = PeerError("broken")
                await synchronizer.sync()
                assert asked == ["relay"] * 3 and searches == 2
                assert not set(old) & set(synchronizer._relays)

                # They are closed when we wait for blocks
                await asyncio.wait_for(synchronizer.wait_for_block(), 5)
                assert synchronizer._relays == []
                assert all(relay._writer is None for relay in relays)

                # Without any of them, the peer is used
                async def find_nothing(_):
                    return []

                synchronizer._find_relays = find_nothing
                receive()
                await synchronizer.sync()
                assert asked == ["filters"]
                assert await synchronizer.broadcast(tx) == 1
            finally:
                await synchronizer.close()

    asyncio.run(run())


def test_missing_data_fails_quickly(node):
    async def run():
        peer = Peer("127.0.0.1", node.port, REGTEST)
        await peer.connect()
        start = time.monotonic()
        with pytest.raises(PeerError, match="does not have"):
            await peer.get_header(b"\x01" * 32)
        unknown = BlockHeader(1, bytes(32), bytes(32), 0, 0, 0)
        with pytest.raises(PeerError, match="does not have"):
            await peer.get_block(unknown)
        # Nodes disconnect the peers that make an invalid filter request
        with pytest.raises(PeerError, match="closed the connection"):
            await peer.get_filters(1, [unknown.hash])
        assert time.monotonic() - start < 5
        await peer.close()

    asyncio.run(run())


def test_cli(node, tmp_path):
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
        "SIEVE_PASSWORD": "pw",
    }

    def sieve(*args, error=None, wallet="cli", **extra_env):
        result = subprocess.run(
            [sys.executable, "-m", "sieve", "-w", tmp_path / wallet, *args],
            capture_output=True,
            text=True,
            env=env | extra_env,
            check=False,
        )
        if error:
            assert result.returncode == 1
            assert "Traceback" not in result.stderr
            assert error in result.stderr
        else:
            assert result.returncode == 0, result.stderr
        return result.stdout

    peer = f"--peer=127.0.0.1:{node.port}"
    created = sieve("create", "--network=regtest")
    phrase = created.split("Seed phrase:")[1].splitlines()[0].strip()
    address = sieve("address").strip()
    assert address in created
    sieve("create", "--network=regtest", error="already exists")

    node.rpc("sendtoaddress", address, 1234.56)
    node.generate(1)
    assert "1,234.56 XEC" in sieve("sync", peer)
    assert "1,234.56 XEC" in sieve("balance")
    destination = node.rpc("getnewaddress")
    sieve("send", destination, "5000", peer, "--yes", error="not enough funds")
    sieve("send", destination, "1.001", peer, "--yes", error="at most 2 decimals")
    sieve("send", destination[:-1], "10", peer, "--yes", error="checksum")
    wrong = {"SIEVE_PASSWORD": "wrong"}
    sieve("send", destination, "10", peer, "--yes", error="wrong password", **wrong)
    assert "pending" not in sieve("history")

    txid = sieve("send", destination, "1000", peer, "--yes").split()[-1]
    wait_for_mempool(node, hash_from_hex(txid))
    assert f"{txid}" in sieve("history")
    assert "pending" in sieve("history")
    node.generate(1)
    sieve("sync", peer)
    assert "pending" not in sieve("history")

    options = ("--network=regtest", "--birthday=1")
    sieve("restore", *options, wallet="restored", SIEVE_SEED_PHRASE=phrase)
    sieve("sync", peer, wallet="restored")
    assert sieve("history", wallet="restored") == sieve("history")
    assert "1 with block filters" in sieve("peers", "--network=regtest", peer)
    sieve("sync", "--peer=127.0.0.1:1", error="none of the 1 nodes")

    options = ("--network=regtest", f"--birthday={node.rpc('getblockcount')}")
    sieve("restore", *options, wallet="recent", SIEVE_SEED_PHRASE=phrase)
    sieve("sync", peer, wallet="recent")
    assert sieve("history", wallet="recent") != sieve("history")
    assert "Birthday:     2" in sieve("rescan", "--birthday=2", peer, wallet="recent")
    assert sieve("history", wallet="recent") == sieve("history")
    sieve("rescan", "--birthday=3", peer, wallet="recent", error="already searches")

    # The node is remembered
    assert "Block height" in sieve("sync")
    assert "1 with block filters" in sieve("peers", "--network=regtest")


def test_find_path(node, tmp_path):
    """Coins of other wallets are found and can be spent"""
    seed = Seed(Mnemonic("spanish").generate(), "passphrase")

    def sieve(*args, answer=None):
        result = subprocess.run(
            [sys.executable, "-m", "sieve", "-w", tmp_path / "w", *args],
            input=answer,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
                "SIEVE_PASSWORD": "pw",
                "SIEVE_SEED_PHRASE": seed.phrase,
                "SIEVE_PASSPHRASE": seed.passphrase,
            },
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    peer = f"--peer=127.0.0.1:{node.port}"
    restored = sieve("restore", "--network=regtest", "--passphrase", answer="\n")
    assert "Warning" not in restored
    assert "No payment was found" in sieve("find-path", peer)

    for path, index, amount in (
        ("m/44'/899'/0'", 19, 700),
        ("m/44'/899'/0'", 2, 300),
        ("m/0'", 0, 50),
    ):
        script = p2pkh_script(seed.account(path).derive((0, index)).pubkey)
        node.rpc("sendtoaddress", encode_address("ecregtest", script), amount)
    node.generate(1)
    # Keep the current path
    output = sieve("find-path", peer, answer="\n")
    assert "1. m/44'/899'/0'      2 payments" in output
    assert "2. m/0'               1 payments" in output
    assert "The wallet uses m/44'/1899'/0'" in output
    assert "Balance:      0.00 XEC" in sieve("balance")

    assert "1,000.00 XEC" in sieve("find-path", peer, answer="1\n")
    destination = node.rpc("getnewaddress")
    txid = sieve("send", destination, "max", peer, "--yes").split()[-1]
    wait_for_mempool(node, hash_from_hex(txid))
    node.generate(1)
    assert "50.00 XEC" in sieve("find-path", peer, answer="2\n")
    assert "Path:        m/0'" in sieve("seed")


class Watcher:
    """Runs the watch command, and reads its output"""

    def __init__(self, env, *args):
        self.process = subprocess.Popen(
            [sys.executable, "-m", "sieve", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        self.lines = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line.strip())
        self.lines.put(None)

    def wait_for(self, *texts):
        """Wait for a line with all these texts"""
        deadline = time.monotonic() + 30
        seen = []
        while True:
            try:
                line = self.lines.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                pytest.fail(f"{texts} not found in {seen}")
            assert line is not None, (seen, self.process.stderr.read())
            if all(text in line for text in texts):
                return line
            seen.append(line)

    def interrupt(self):
        self.process.send_signal(signal.SIGINT)
        assert self.process.wait(10) == 0, self.process.stderr.read()


def test_watch(tmp_path):
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
        "SIEVE_PASSWORD": "pw",
    }
    node = Node(tmp_path / "data", "-blockfilterindex=1", "-peerblockfilters=1")
    path = tmp_path / "w"
    wallet = new_wallet(path)
    address = wallet.address()
    wallet.close()
    peer = f"--peer=127.0.0.1:{node.port}"
    watcher = None
    try:
        node.rpc("createwallet", "w")
        node.generate(110)
        watcher = Watcher(env, "-w", path, "watch", peer)
        watcher.wait_for("Waiting for new blocks")

        # This does not wait for the filters, like on a real node
        txid = node.rpc("sendtoaddress", address, 1000)
        node.rpc("generatetoaddress", 1, node.rpc("getnewaddress"))
        watcher.wait_for("Block height: 111")
        watcher.wait_for("111", "1,000.00 XEC", txid)

        # Other commands can use the same wallet
        destination = node.rpc("getnewaddress")
        output = subprocess.run(
            [
                *(sys.executable, "-m", "sieve", "-w", path),
                *("send", destination, "600", peer, "--yes"),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        sent = output.split()[-1]
        wait_for_mempool(node, hash_from_hex(sent))
        node.generate(1)
        watcher.wait_for("112", "-60", sent)

        # The blocks mined while it is disconnected are found
        node.stop()
        watcher.wait_for("connections are lost")
        node.start()
        node.rpc("loadwallet", "w")
        txid = node.rpc("sendtoaddress", address, 50)
        node.generate(1)
        watcher.wait_for("113", "50.00 XEC", txid)
        # And it is notified again of the next ones
        node.generate(1)
        watcher.wait_for("Block height: 114")
        watcher.interrupt()
    finally:
        if watcher and watcher.process.poll() is None:
            watcher.process.kill()
        node.stop()


def test_lock(node, wallet, tmp_path):
    """Two commands can't change the wallet at the same time"""

    async def run():
        other = Wallet.open(tmp_path / "w")
        async with wallet.exclusive():
            with pytest.raises(StoreError, match="another sieve command"):
                async with other.exclusive(timeout=0.2):
                    pass
            with wallet.store.transaction():
                tx = Transaction((), (TxOutput(1000, p2pkh_script(b"\x02" * 33)),))
                wallet.add_unconfirmed_tx(tx)
        assert other.history() == []
        async with other.exclusive(timeout=0):
            assert [e.txid for e in other.history()] == [tx.txid]
        other.close()

    asyncio.run(run())


def test_interrupted_message(node):
    """Cancelling the wait in the middle of a message does not lose its start"""

    genesis = REGTEST.checkpoints[0].block_hash

    async def run():
        peer = Peer("127.0.0.1", node.port, REGTEST)
        await peer.connect()
        # The end of the handshake is received here, before the messages below
        await peer.get_headers([genesis])
        real, peer._reader = peer._reader, asyncio.StreamReader()
        inventory = (2).to_bytes(4, "little") + bytes(32)
        payload = ser_vector([inventory])
        message = (
            REGTEST.magic
            + b"inv".ljust(12, b"\x00")
            + len(payload).to_bytes(4, "little")
            + hash256(payload)[:4]
            + payload
        )
        for part in (message[:10], message[10:30]):
            peer._reader.feed_data(part)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(peer.wait_for_block(), 0.05)
        peer._reader.feed_data(message[30:])
        await asyncio.wait_for(peer.wait_for_block(), 1)
        # Each block is only announced once
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(peer.wait_for_block(), 0.05)
        peer._reader = real
        assert await peer.get_headers([genesis])
        await peer.close()

    asyncio.run(run())


def test_node_without_filters(tmp_path):
    node = Node(tmp_path / "data")
    try:
        node.rpc("getblockcount")

        # Each node is only asked for a part of the addresses that it knows
        for i in range(100):
            node.rpc("addpeeraddress", f"1.{i}.3.4", 1000 + i)
        address = ("127.0.0.1", node.port)

        async def get_addresses():
            peer = Peer(*address, REGTEST)
            await peer.connect()
            # The pong of this request may come after the next one is sent
            await peer.get_headers([REGTEST.checkpoints[0].block_hash])
            try:
                return await peer.get_addresses()
            finally:
                await peer.close()

        result = asyncio.run(find_peers([address], REGTEST, ask_others=False))
        assert (result.peers, result.tried, result.reachable) == ([], 1, 1)
        addresses = asyncio.run(get_addresses())
        assert len(addresses) > 5
        for host, port, services in addresses:
            assert host == f"1.{port - 1000}.3.4"
            assert services & NODE_NETWORK
    finally:
        node.stop()
        shutil.rmtree(node.datadir)
