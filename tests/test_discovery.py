"""Search of peers in a simulated network."""

import asyncio
from typing import ClassVar

from sieve.discovery import MAX_ADDRESSES_PER_SOURCE, find_peers
from sieve.p2p import (
    NODE_COMPACT_FILTERS,
    NODE_NETWORK,
    NodeAddress,
    NotAvailable,
    Peer,
    PeerError,
)
from sieve.params import MAINNET, REGTEST


class FakePeer(Peer):
    """A node of a simulated network: {host: (services, hosts that it knows)}"""

    nodes: ClassVar[dict] = {}
    log: ClassVar[list] = []
    other_chain: ClassVar[tuple] = ()

    async def connect(self):
        self.log.append(self.host)
        await asyncio.sleep(0)
        if self.host not in self.nodes:
            raise PeerError("unreachable")
        self.services = self.nodes[self.host][0]
        self.is_open = True

    async def get_header(self, block_hash):
        assert block_hash == self._network.checkpoints[-1].block_hash
        if self.host in self.other_chain:
            raise NotAvailable("no such block")

    async def get_addresses(self):
        await asyncio.sleep(0)
        return [
            NodeAddress(host, 8333, self.nodes.get(host, (FILTERS,))[0])
            for host in self.nodes[self.host][1]
        ]

    async def close(self):
        self.is_open = False


FILTERS = NODE_NETWORK | NODE_COMPACT_FILTERS


def search(monkeypatch, nodes, seeds, wanted=3, network=MAINNET, exclude=()):
    """Return the hosts that were found, and all those that were tried"""
    created = []

    def create(*args):
        created.append(FakePeer(*args))
        return created[-1]

    monkeypatch.setattr("sieve.discovery.Peer", create)
    monkeypatch.setattr(FakePeer, "nodes", nodes)
    monkeypatch.setattr(FakePeer, "log", [])
    addresses = [(host, 8333) for host in seeds]
    excluded = {(host, 8333) for host in exclude}
    result = asyncio.run(find_peers(addresses, network, wanted, exclude=excluded))
    still_open = {p.host for p in created if getattr(p, "is_open", False)}
    assert still_open == {p.host for p in result.peers}
    assert result.tried == len(FakePeer.log) == len(set(FakePeer.log))
    return sorted(still_open), set(FakePeer.log)


def test_find_peers_from_others(monkeypatch):
    nodes = {
        "5.1.0.1": (NODE_NETWORK, ["5.1.0.2", "5.2.0.1", "5.9.9.9"]),
        "5.1.0.2": (NODE_NETWORK, []),
        # It is only known by another one that we did not know either
        "5.2.0.1": (FILTERS, ["2a01:4f8::1", "5.2.0.1", "5.1.0.1"]),
        "2a01:4f8::1": (FILTERS, []),
    }
    found, tried = search(monkeypatch, nodes, ["5.1.0.1", "5.1.0.3"])
    assert found == ["2a01:4f8::1", "5.2.0.1"]
    # The other one does not say that it serves filters
    assert "5.1.0.2" not in tried
    assert "5.9.9.9" in tried

    excluded = ["5.1.0.3", "2a01:4f8::1"]
    found, tried = search(monkeypatch, nodes, ["5.1.0.1", "5.1.0.3"], exclude=excluded)
    assert found == ["5.2.0.1"]
    assert not tried & set(excluded)


def test_find_peers_is_not_fooled(monkeypatch):
    """A node can't choose all our peers, or make us scan a local network"""
    local = ["192.168.1.1", "127.0.0.1", "10.0.0.1", "::1", "fe80::1"]
    evil = [f"6.6.{i}.1" for i in range(200)]
    nodes = {
        "5.1.0.1": (FILTERS, [*evil, *local]),
        "5.2.0.1": (NODE_NETWORK, ["5.3.0.1"]),
        "5.3.0.1": (FILTERS, []),
    } | {host: (FILTERS, []) for host in evil + local}
    seeds = ["5.1.0.1", "5.2.0.1"]
    for _ in range(10):
        found, tried = search(monkeypatch, nodes, seeds)
        assert found[:2] == ["5.1.0.1", "5.3.0.1"]
        assert found[2] in evil
        assert len(tried & set(evil)) <= MAX_ADDRESSES_PER_SOURCE
        assert not tried & set(local)
    # But two in the same range are better than one
    nodes = {host: (FILTERS, []) for host in evil}
    assert len(search(monkeypatch, nodes, evil[:4])[0]) == 3
    nodes = {"127.0.0.1": (FILTERS, ["127.0.0.2"]), "127.0.0.2": (FILTERS, [])}
    found, _ = search(monkeypatch, nodes, ["127.0.0.1"], network=REGTEST)
    assert found == ["127.0.0.1", "127.0.0.2"]


def test_nodes_of_other_networks(monkeypatch):
    foreign = [f"7.{i // 200}.{i % 200}.1" for i in range(2000)]
    segwit = FILTERS | 1 << 3
    sources = [f"5.{i}.0.1" for i in range(100)]
    nodes = {
        host: (NODE_NETWORK, foreign[i * 20 : i * 20 + 20])
        for i, host in enumerate(sources)
    }
    nodes |= {host: (segwit, []) for host in foreign}
    nodes |= {"8.8.0.1": (FILTERS, []), "8.9.0.1": (FILTERS, [])}
    monkeypatch.setattr(FakePeer, "other_chain", ("8.8.0.1",))
    found, tried = search(monkeypatch, nodes, [*sources, "8.8.0.1", "8.9.0.1"])
    assert found == ["8.9.0.1"]
    assert not tried & set(foreign)

    # Dead addresses that look right don't prevent from trying the others
    monkeypatch.setattr("sieve.discovery.MAX_TRIES", 250)
    for host in foreign:
        del nodes[host]
    found, tried = search(monkeypatch, nodes, [*sources, "8.8.0.1", "8.9.0.1"])
    assert found == ["8.9.0.1"]
    assert len(tried) == 250
