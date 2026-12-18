"""Find the wallet's transactions in the block chain.

 1. Download the block headers, and check their proof of work.
 2. Download the filter of each block since the wallet's birthday. Filters are not
    covered by the proof of work, so all the peers must agree about their hashes.
 3. Search our scripts in the filters, and download the blocks that match.

A peer that lies can only hide transactions, by serving wrong filters. It can't
invent any: transactions are only taken from blocks with a valid proof of work.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import suppress
from functools import partial
from typing import TypeVar

from .gcs import filter_header, match_any
from .p2p import (
    MAX_FILTERS,
    MAX_HEADERS,
    FilterHeaders,
    NotAvailable,
    Peer,
    PeerError,
)
from .pow import bits_to_target, expected_bits, work
from .primitives import Block, BlockHeader, Transaction
from .serialize import DeserializationError, hash256, hash_to_hex
from .wallet import Wallet

log = logging.getLogger(__name__)

T = TypeVar("T")

MAX_FUTURE_BLOCK_TIME = 2 * 3600
MEDIAN_TIME_SPAN = 11

# The time in block headers is not accurate, so start searching a bit earlier than
# the wallet's creation.
BIRTHDAY_MARGIN = 2 * 24 * 3600

# How long to wait before asking again for the filters of a block, in seconds. A new
# block takes some time to reach all the peers, and then to have its filter computed.
FILTER_RETRY_DELAYS = (0.2, 0.5, 1, 2, 4)

# How long to wait for a new block before checking that there is none, in seconds
MAX_WAIT_FOR_BLOCK = 20 * 60

# Called with a description, the number of blocks done and the total
Progress = Callable[[str, int, int], None]


class SyncError(Exception):
    pass


class NoPeers(SyncError):
    def __init__(self) -> None:
        super().__init__("no usable peer")


class FilterConflict(SyncError):
    """Peers disagree about a filter, so at least one is hiding transactions."""


class InvalidHeader(PeerError):
    pass


class Synchronizer:
    def __init__(
        self, wallet: Wallet, peers: Sequence[Peer], progress: Progress | None = None
    ):
        self.peers = list(peers)
        self._wallet = wallet
        self._store = wallet.store
        self._network = wallet.network
        self._progress = progress or (lambda *_: None)

    async def sync(self) -> None:
        # Ask every peer, because some can be late or on a chain with less work.
        for peer in list(self.peers):
            try:
                await self._sync_headers(peer)
            except PeerError as e:
                await self._drop(peer, e)
        if not self.peers:
            raise NoPeers
        self._init_start_height()
        await self._sync_filters()
        await self._scan()

    async def count_payments(self, scripts: Sequence[bytes]) -> Counter[bytes]:
        """Search scripts that are not in the wallet, after a sync.

        Return the number of outputs of each one.
        """
        start = self._store.get_int("start_height")
        assert start is not None
        tip = self._tip()
        counts: Counter[bytes] = Counter()
        for first in range(start, tip + 1, MAX_FILTERS):
            self._progress("blocks", first - start, tip - start + 1)
            last = min(first + MAX_FILTERS - 1, tip)
            async for _, block in self._matching_blocks(scripts, first, last):
                counts.update(o.script for tx in block.txs for o in tx.outputs)
        return Counter({script: counts[script] for script in scripts})

    async def wait_for_block(self) -> None:
        """Wait until a peer announces a block, or until there is no peer left.

        Also return after a while without any announcement, so that we check whether
        we missed something.
        """
        with suppress(TimeoutError):
            async with asyncio.timeout(MAX_WAIT_FOR_BLOCK):
                while self.peers and not await self._wait_for_any_peer():
                    pass

    async def _wait_for_any_peer(self) -> bool:
        """Return False if a peer was dropped instead of announcing a block."""
        tasks = {asyncio.create_task(p.wait_for_block()): p for p in self.peers}
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
        for peer, result in zip(tasks.values(), results, strict=True):
            if isinstance(result, PeerError):
                await self._drop(peer, result)
            elif isinstance(result, Exception):
                raise result
        return None in results

    async def broadcast(self, tx: Transaction) -> int:
        """Return the number of peers that received the transaction."""
        count = 0
        for peer in list(self.peers):
            try:
                await peer.send_transaction(tx)
                count += 1
            except PeerError as e:
                await self._drop(peer, e)
        return count

    async def close(self) -> None:
        await asyncio.gather(*(peer.close() for peer in self.peers))

    # Peers

    async def _drop(self, peer: Peer, reason: PeerError) -> None:
        log.warning("%s", reason)
        self.peers.remove(peer)
        await peer.close()

    async def _ask_any(self, request: Callable[[Peer], Awaitable[T]]) -> T:
        """Return the answer of the first peer that gives a valid one."""
        while self.peers:
            peer = self.peers[0]
            try:
                return await request(peer)
            except PeerError as e:
                await self._drop(peer, e)
        raise NoPeers

    # Headers

    def _tip(self) -> int:
        heights = self._store.header_range()
        assert heights is not None
        return heights[1]

    async def _sync_headers(self, peer: Peer) -> None:
        if self._store.header_range() is None:
            await self._add_checkpoint(peer)
        while True:
            tip = self._tip()
            self._progress("headers", tip, max(tip, peer.start_height))
            headers = await peer.get_headers(self._locator())
            if not headers:
                return
            fork = self._store.height_of(headers[0].prev_hash)
            if fork is None:
                raise PeerError(f"{peer} does not follow our block chain")
            is_last = len(headers) < MAX_HEADERS
            if fork == tip:
                self._check_headers(peer, fork, headers)
                with self._store.transaction():
                    self._store.add_headers(fork + 1, headers)
            else:
                # Get the whole branch, to know if it has more work than ours
                while not is_last:
                    more = await peer.get_headers([headers[-1].hash])
                    if more and more[0].prev_hash != headers[-1].hash:
                        raise PeerError(f"{peer} sent headers that don't connect")
                    headers += more
                    is_last = len(more) < MAX_HEADERS
                self._check_headers(peer, fork, headers)
                self._maybe_reorganize(fork, headers)
            if is_last:
                return

    async def _add_checkpoint(self, peer: Peer) -> None:
        """Start the chain at the last checkpoint before the wallet's birthday."""
        birthday_height = self._store.get_int("birthday_height")
        birthday_time = self._store.get_int("birthday_time")
        checkpoints = self._network.checkpoints
        for checkpoint in reversed(checkpoints):
            is_first = checkpoint == checkpoints[0]
            if (
                birthday_height is not None
                and checkpoint.height >= birthday_height
                and not is_first
            ):
                continue
            header = await peer.get_header(checkpoint.block_hash)
            if (
                birthday_time is None
                or header.time < birthday_time - BIRTHDAY_MARGIN
                or is_first
            ):
                with self._store.transaction():
                    self._store.add_headers(checkpoint.height, [header])
                return

    def _locator(self) -> list[bytes]:
        """Hashes of our chain, from the tip and with increasing gaps."""
        heights = self._store.header_range()
        assert heights is not None
        first, height = heights
        locator = []
        step = 1
        while height > first:
            locator += self._store.block_hashes(height, height)
            if len(locator) >= 10:
                step *= 2
            height -= step
        return locator + self._store.block_hashes(first, first)

    def _check_headers(
        self, peer: Peer, fork: int, headers: Sequence[BlockHeader]
    ) -> None:
        """Check headers that come after the block at height fork."""
        previous = self._store.headers(fork - MEDIAN_TIME_SPAN + 1, fork)
        times = [h.time for h in previous]
        parent = previous[-1]
        max_time = int(time.time()) + MAX_FUTURE_BLOCK_TIME
        for height, header in enumerate(headers, fork + 1):
            error = None
            if header.prev_hash != parent.hash:
                error = "does not connect to the previous one"
            elif header.bits != expected_bits(
                self._network, height, parent, header.time
            ):
                error = "has the wrong difficulty"
            elif int.from_bytes(header.hash, "little") > bits_to_target(header.bits):
                error = "has no valid proof of work"
            elif header.time > max_time:
                error = "is from the future"
            elif (
                # We may not know enough blocks just after the checkpoint
                len(times) == MEDIAN_TIME_SPAN
                and header.time <= sorted(times)[MEDIAN_TIME_SPAN // 2]
            ):
                error = "is too old"
            if error:
                raise InvalidHeader(f"{peer} sent an invalid header: {height} {error}")
            times = [*times, header.time][-MEDIAN_TIME_SPAN:]
            parent = header

    def _maybe_reorganize(self, fork: int, headers: Sequence[BlockHeader]) -> None:
        ours = self._store.headers(fork + 1, self._tip())
        if sum(work(h.bits) for h in headers) <= sum(work(h.bits) for h in ours):
            return
        log.warning(
            "Chain reorganization: %d blocks replaced after height %d, new tip %s",
            len(ours),
            fork,
            hash_to_hex(headers[-1].hash),
        )
        with self._store.transaction():
            self._wallet.disconnect_blocks(fork)
            self._store.add_headers(fork + 1, headers)
            start = self._store.get_int("start_height")
            if start is not None:
                self._store.set_int("start_height", min(start, fork + 1))

    # Filters

    def _init_start_height(self) -> None:
        """Choose the first block to search, the first time that we sync."""
        if self._store.get_int("start_height") is not None:
            return
        heights = self._store.header_range()
        assert heights is not None
        first, tip = heights
        # The block of the checkpoint itself is before the birthday
        start = first + 1
        birthday_height = self._store.get_int("birthday_height")
        birthday_time = self._store.get_int("birthday_time")
        if birthday_height is not None:
            start = max(start, birthday_height)
        elif birthday_time is not None:
            oldest = birthday_time - BIRTHDAY_MARGIN
            while start <= tip and self._store.header(start).time < oldest:
                start += 1
        with self._store.transaction():
            self._store.set_int("start_height", start)

    async def _sync_filters(self) -> None:
        start = self._store.get_int("start_height")
        assert start is not None
        tip = self._tip()
        last = self._store.last_filter()
        height, prev_header = (last[0] + 1, last[1]) if last else (start, None)
        first = height
        while height <= tip:
            self._progress("filters", height - first, tip - first + 1)
            hashes = self._store.block_hashes(
                height, min(height + MAX_FILTERS - 1, tip)
            )
            base, filter_hashes = await self._agreed_filter_hashes(height, hashes)
            if prev_header is None:
                prev_header = base
            elif prev_header != base:
                raise FilterConflict(
                    f"the filters before block {height} are not the ones that were "
                    "received earlier"
                )
            filters = await self._get_filters(height, hashes, filter_hashes)
            rows = []
            for filter_, filter_hash in zip(filters, filter_hashes, strict=True):
                prev_header = filter_header(filter_hash, prev_header)
                rows.append((prev_header, filter_))
            with self._store.transaction():
                self._store.add_filters(height, rows)
            height += len(hashes)

    async def _agreed_filter_hashes(
        self, height: int, hashes: Sequence[bytes]
    ) -> tuple[bytes, list[bytes]]:
        peers = list(self.peers)
        results = await asyncio.gather(
            *(self._get_filter_headers(peer, height, hashes) for peer in peers),
            return_exceptions=True,
        )
        answers = []
        for peer, result in zip(peers, results, strict=True):
            if isinstance(result, PeerError):
                await self._drop(peer, result)
            elif isinstance(result, BaseException):
                raise result
            else:
                answers.append(result)
        if not answers:
            raise NoPeers
        if any(answer != answers[0] for answer in answers):
            raise FilterConflict(
                f"the peers disagree about the filters of blocks {height} to "
                f"{height + len(hashes) - 1}: {', '.join(map(str, self.peers))}"
            )
        return answers[0].prev_header, answers[0].hashes

    async def _get_filter_headers(
        self, peer: Peer, height: int, hashes: Sequence[bytes]
    ) -> FilterHeaders:
        async def request() -> FilterHeaders:
            # Nodes disconnect us if we ask for the filter of a block that they don't
            # know, so check this first.
            await peer.get_header(hashes[-1])
            return await peer.get_filter_headers(height, hashes)

        for delay in FILTER_RETRY_DELAYS:
            with suppress(NotAvailable):
                return await request()
            await asyncio.sleep(delay)
        return await request()

    async def _get_filters(
        self, height: int, hashes: Sequence[bytes], filter_hashes: Sequence[bytes]
    ) -> list[bytes]:
        async def request(peer: Peer) -> list[bytes]:
            filters = await peer.get_filters(height, hashes)
            if [hash256(f) for f in filters] != list(filter_hashes):
                raise PeerError(f"{peer} sent filters that don't match their hashes")
            return filters

        return await self._ask_any(request)

    # Search

    async def _scan(self) -> None:
        start = self._store.get_int("start_height")
        assert start is not None
        tip = self._tip()
        while True:
            # Each address remembers how far it was searched. The ones that are added
            # when a payment is found start from the birthday, and then join the
            # others.
            groups: dict[int, list[bytes]] = {}
            for script, _, _, scanned in self._store.scripts():
                groups.setdefault(start - 1 if scanned is None else scanned, []).append(
                    script
                )
            scanned_heights = sorted(groups)
            lowest = scanned_heights[0]
            if lowest >= tip:
                return
            last = min([*scanned_heights[1:2], tip, lowest + MAX_FILTERS])
            self._progress("blocks", lowest - start + 1, tip - start + 1)
            await self._scan_blocks(groups[lowest], lowest + 1, last)

    async def _matching_blocks(
        self, scripts: Sequence[bytes], first: int, last: int
    ) -> AsyncIterator[tuple[int, Block]]:
        """Download the blocks of this range that may involve these scripts."""
        rows = list(self._store.filters(first, last))
        if len(rows) != last - first + 1:
            raise SyncError("some block filters are missing from the wallet file")
        for height, block_hash, filter_ in rows:
            try:
                if not match_any(filter_, block_hash, scripts):
                    continue
            except DeserializationError as e:
                # The peers agreed about this filter, so there is no better one.
                raise FilterConflict(f"block {height} has an invalid filter") from e
            header = self._store.header(height)
            yield height, await self._ask_any(partial(Peer.get_block, header=header))

    async def _scan_blocks(self, scripts: list[bytes], first: int, last: int) -> None:
        """Search scripts in a range of blocks. Stop early if there are new ones."""
        async for height, block in self._matching_blocks(scripts, first, last):
            known_scripts = len(self._store.scripts())
            try:
                with self._store.transaction():
                    self._wallet.add_block_txs(block.txs, height)
                    self._store.set_scanned(scripts, height)
            except BaseException:
                self._wallet.reload()
                raise
            if len(self._store.scripts()) != known_scripts:
                return
        with self._store.transaction():
            self._store.set_scanned(scripts, last)
