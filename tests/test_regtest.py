"""End-to-end tests with a Bitcoin ABC node.

Run with BITCOIND=/path/to/bitcoind. bitcoin-cli must be in the same directory.
"""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from mnemonic import Mnemonic

from sieve.keys import account_key
from sieve.p2p import NotAvailable, Peer, PeerError, probe
from sieve.params import REGTEST
from sieve.primitives import BlockHeader
from sieve.script import encode_address, p2pkh_script
from sieve.serialize import hash_from_hex, hash_to_hex
from sieve.sync import FilterConflict, SyncError, Synchronizer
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
        datadir.mkdir()
        self.process = subprocess.Popen(
            [
                BITCOIND,
                "-regtest",
                f"-datadir={datadir}",
                f"-bind=127.0.0.1:{self.port}",
                f"-rpcport={self.rpc_port}",
                "-listenonion=0",
                "-avalanche=0",
                "-fallbackfee=10",
                "-printtoconsole=0",
                *extra_args,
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
    return Wallet.create(path, REGTEST, phrase, "pw", birthday_height=height)


def run_sync(wallet, *nodes, broadcast=None, peer_class=Peer):
    """Return the number of peers that are still connected at the end"""

    async def run():
        peers = [
            (peer_class if i == 0 else Peer)("127.0.0.1", n.port, REGTEST)
            for i, n in enumerate(nodes)
        ]
        for peer in peers:
            await peer.connect()
        synchronizer = Synchronizer(wallet, peers)
        try:
            await synchronizer.sync()
            if broadcast:
                assert await synchronizer.broadcast(broadcast) == len(nodes)
            return len(synchronizer.peers)
        finally:
            await synchronizer.close()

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

    phrase = wallet.seed_phrase("pw")
    restored = Wallet.create(
        tmp_path / "restored", REGTEST, phrase, "other", birthday_height=1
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
    account = account_key(wallet.seed_phrase("pw"))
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
    old_tip = wallet.store.header_range()[1]

    # The payment is mined again in another block, the coinbase is gone
    node.rpc("invalidateblock", block)
    node.generate(4)
    run_sync(wallet, node)
    assert wallet.store.header_range()[1] == old_tip + 2
    assert hash_to_hex(wallet.store.header(old_tip + 2).hash) == node.rpc(
        "getbestblockhash"
    )
    assert wallet.balance().confirmed == 1000 * SATS
    assert wallet.balance().immature == 0
    assert len(wallet.history()) == 1


def test_lying_peers(node, wallet, tmp_path):
    """Payments can't be hidden as long as one peer is honest."""

    class HidingPeer(Peer):
        """Serves consistent, but wrong filters"""

        async def get_filter_headers(self, start_height, block_hashes):
            answer = await super().get_filter_headers(start_height, block_hashes)
            return replace(answer, hashes=[bytes(32), *answer.hashes[1:]])

    with pytest.raises(FilterConflict, match="disagree"):
        run_sync(wallet, node, node, peer_class=HidingPeer)
    assert wallet.store.last_filter() is None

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

    other = new_wallet(tmp_path / "other")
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

        # But it is if it never receives it
        monkeypatch.setattr("sieve.sync.FILTER_RETRY_DELAYS", (0.1,))
        node.generate(1)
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

    sieve("restore", "--network=regtest", wallet="restored", SIEVE_SEED_PHRASE=phrase)
    sieve("sync", peer, wallet="restored")
    assert sieve("history", wallet="restored") == sieve("history")
    assert "1 with block filters" in sieve("peers", "--network=regtest", peer)
    sieve("sync", "--peer=127.0.0.1:1", error="none of the 1 nodes")


def test_node_without_filters(tmp_path):
    node = Node(tmp_path / "data")
    try:
        node.rpc("getblockcount")

        async def run():
            return await probe([("127.0.0.1", node.port)], REGTEST)

        suitable, unsuitable = asyncio.run(run())
        assert not suitable
        assert len(unsuitable) == 1
    finally:
        node.stop()
        shutil.rmtree(node.datadir)
