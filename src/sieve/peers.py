"""Choose the nodes to connect to, and remember the good ones."""

from __future__ import annotations

import os
import random
import time
from collections.abc import Callable, Collection, Iterable, Sequence
from pathlib import Path

from .database import Database
from .discovery import Address, SearchResult, find_peers, resolve_seeds
from .p2p import NODE_NETWORK, Peer
from .params import Network

# Enough to notice a peer that lies about filters
WANTED_PEERS = 3
# Ordinary nodes, see PeerSource.connect_relays
WANTED_RELAYS = 3

# The nodes that fail this many times in a row are forgotten
MAX_FAILURES = 10
# How many of the known nodes are tried each time
MAX_CANDIDATES = 10
# Addresses can be given to other people
BAN_DURATION = 90 * 24 * 3600
# When too few nodes were found. This takes a while, and there may be no others.
SEARCH_INTERVAL = 6 * 3600


class PeerBook(Database):
    """The nodes that served block filters, and those that lied about them."""

    VERSION = 1
    SCHEMA = (
        """CREATE TABLE peers (
            host TEXT NOT NULL,
            port INTEGER NOT NULL,
            failures INTEGER NOT NULL DEFAULT 0,
            banned_at INTEGER,
            PRIMARY KEY (host, port)
        ) WITHOUT ROWID""",
        "CREATE TABLE searches (time INTEGER NOT NULL)",
    )

    @classmethod
    def open(cls, data_dir: Path, network: Network) -> PeerBook:
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = data_dir / f"{network.name}.peers"
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        book = cls(path)
        if book.version() == 0:
            book.create_tables()
        book.check_version()
        return book

    def candidates(self) -> list[Address]:
        """The nodes to try, the most reliable first."""
        return self._db.execute(
            "SELECT host, port FROM peers WHERE banned_at IS NULL "
            "ORDER BY failures, RANDOM() LIMIT ?",
            (MAX_CANDIDATES,),
        ).fetchall()

    def add_results(
        self, good: Collection[Address], failed: Iterable[Address] = ()
    ) -> None:
        with self.transaction():
            self._db.executemany(
                "INSERT INTO peers (host, port) VALUES (?, ?) "
                "ON CONFLICT DO UPDATE SET failures = 0",
                good,
            )
            # Otherwise it is likely that we are offline
            if good:
                self._db.executemany(
                    "UPDATE peers SET failures = failures + 1 "
                    "WHERE host = ? AND port = ?",
                    failed,
                )
            self._db.execute(
                "DELETE FROM peers WHERE banned_at IS NULL AND failures >= ?",
                (MAX_FAILURES,),
            )

    def banned(self) -> set[Address]:
        with self.transaction():
            self._db.execute(
                "DELETE FROM peers WHERE banned_at < ?",
                (int(time.time()) - BAN_DURATION,),
            )
        return set(
            self._db.execute("SELECT host, port FROM peers WHERE banned_at IS NOT NULL")
        )

    def ban(self, addresses: Iterable[Address]) -> None:
        now = int(time.time())
        with self.transaction():
            self._db.executemany(
                "INSERT INTO peers (host, port, banned_at) VALUES (?, ?, ?) "
                "ON CONFLICT DO UPDATE SET banned_at = excluded.banned_at",
                ((host, port, now) for host, port in addresses),
            )

    def last_search(self) -> int:
        (last,) = self._db.execute("SELECT MAX(time) FROM searches").fetchone()
        return last or 0

    def set_last_search(self, time_: int) -> None:
        with self.transaction():
            self._db.execute("DELETE FROM searches")
            self._db.execute("INSERT INTO searches VALUES (?)", (time_,))


class PeerSource:
    """Connects to the nodes chosen by the user, or else to the ones that it finds."""

    def __init__(
        self,
        network: Network,
        book: PeerBook,
        chosen: Sequence[Address] = (),
        on_search: Callable[[], None] = lambda: None,
    ):
        self._network = network
        self._book = book
        self._chosen = tuple(chosen)
        self._on_search = on_search
        # Those of the current session. The nodes chosen by the user are tried again the
        # next time, even if they are banned.
        self._liars: set[Address] = set()
        self.last_result = SearchResult()

    def ban(self, liars: Iterable[Address]) -> None:
        if new := set(liars) - self._liars:
            self._liars |= new
            self._book.ban(new)

    @property
    def has_only_liars(self) -> bool:
        """Whether all the nodes chosen by the user lied."""
        return bool(self._chosen) and self._liars.issuperset(self._chosen)

    async def connect(self, current: Sequence[Peer] = ()) -> list[Peer]:
        """Return new peers, if there are not enough of them yet.

        Nodes that serve filters are rare, so fewer than wanted can be found.
        """
        connected = {(p.host, p.port) for p in current}
        if self._chosen:
            addresses = [a for a in self._chosen if a not in connected | self._liars]
            self.last_result = await find_peers(
                addresses, self._network, ask_others=False
            )
            self._save(addresses)
            return self.last_result.peers

        wanted = WANTED_PEERS - len(connected)
        if wanted <= 0:
            return []
        banned = self._book.banned() | self._liars
        known = [a for a in self._book.candidates() if a not in connected]
        self.last_result = result = await find_peers(
            known, self._network, wanted, ask_others=False, exclude=banned
        )
        self._save(known)
        wanted -= len(result.peers)
        if wanted <= 0 or (
            (connected or result.peers)
            and 0 <= time.time() - self._book.last_search() < SEARCH_INTERVAL
        ):
            return result.peers

        peers = result.peers
        try:
            self._on_search()
            result = await find_peers(
                await resolve_seeds(self._network),
                self._network,
                wanted,
                exclude=banned | connected | set(known),
            )
        except BaseException:
            for peer in peers:
                await peer.close()
            raise
        self._book.set_last_search(int(time.time()))
        tried = self.last_result.tried + result.tried
        reachable = self.last_result.reachable + result.reachable
        self.last_result = SearchResult(peers + result.peers, tried, reachable)
        self._save()
        return self.last_result.peers

    async def connect_relays(self, current: Sequence[Peer] = ()) -> list[Peer]:
        """Return some ordinary nodes, to get blocks and to send transactions.

        The nodes that serve filters don't need to know which blocks we are interested
        in. But if the user chose the nodes, no other is used.
        """
        if self._chosen:
            return []
        connected = {(p.host, p.port) for p in current}
        seeds = await resolve_seeds(self._network)
        random.shuffle(seeds)
        result = await find_peers(
            seeds,
            self._network,
            WANTED_RELAYS,
            ask_others=False,
            exclude=self._book.banned() | self._liars | connected,
            services=NODE_NETWORK,
            others=connected,
        )
        return result.peers

    def _save(self, tried: Iterable[Address] = ()) -> None:
        good = {(p.host, p.port) for p in self.last_result.peers}
        # With enough peers, the others were not given the time to answer
        failed = set(tried) - good if len(good) < WANTED_PEERS else set()
        self._book.add_results(good, failed)
