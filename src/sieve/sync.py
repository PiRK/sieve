"""Find the wallet's transactions in the block chain.

 1. Download the block headers, and check their proof of work.
 2. Download the filter of each block since the wallet's birthday. Filters are not
    covered by the proof of work. Those before the last checkpoint are proved by its
    filter header. For the others, all the peers must agree. If they don't, the block
    shows who lies.
 3. Search our scripts in the filters, and download the blocks that match.

If all the peers lie, they can only hide transactions, by serving wrong filters. They
can't invent any: transactions are only taken from blocks with a valid proof of work.
"""

from __future__ import annotations

import asyncio
import bisect
import logging
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial
from typing import TypeVar

from .chain import ChainStore
from .discovery import Address
from .evidence import plausible_filters
from .gcs import ScriptMatcher, filter_header
from .p2p import (
    MAX_FILTERS,
    MAX_HEADERS,
    FilterHeaders,
    NotAvailable,
    Peer,
    PeerError,
)
from .params import Checkpoint
from .pow import bits_to_target, expected_bits, work
from .primitives import Block, BlockHeader, Transaction
from .serialize import DeserializationError, hash256, hash_to_hex
from .store import RECENT_BLOCKS
from .wallet import Wallet

log = logging.getLogger(__name__)

T = TypeVar("T")

MAX_FUTURE_BLOCK_TIME = 2 * 3600
MEDIAN_TIME_SPAN = 11

# The time in block headers is not accurate, so start searching a bit earlier than
# the wallet's creation.
BIRTHDAY_MARGIN = 2 * 24 * 3600

# How often a search can be interrupted, in blocks
YIELD_INTERVAL = 50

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
    """Peers disagree about a filter, and we can't tell which one is right."""


class FalseFilter(PeerError):
    """The peer lied about a filter, so it may be hiding transactions."""

    def __init__(self, peer: Peer, height: int):
        super().__init__(
            f"{peer} served a false filter for block {height}, so it may be trying to "
            "hide transactions. It is not used anymore"
        )


class InvalidHeader(PeerError):
    pass


class Synchronizer:
    def __init__(
        self,
        wallet: Wallet,
        chain: ChainStore,
        peers: Sequence[Peer],
        progress: Progress | None = None,
        lock_timeout: float | None = None,
    ):
        self.peers = list(peers)
        # Those that lied. Don't connect to them again.
        self.liars: set[Address] = set()
        self._wallet = wallet
        self._store = wallet.store
        self._chain = chain
        self._lock_timeout = lock_timeout
        self._network = wallet.network
        self._progress = progress or (lambda *_: None)

    async def sync(self) -> None:
        async with self._chain.lock(self._lock_timeout):
            await self._sync_all_headers()
            await self._sync_filters()
            # Some filters may have been replaced
            self._follow_chain()
            await self._scan()

    async def update(self) -> None:
        """Sync, and send our pending payments again.

        The nodes may have forgotten them, or never received them.
        """
        await self.sync()
        for tx in self._wallet.unconfirmed_txs():
            await self.broadcast(tx)

    async def set_birthday(self, time_: int | None, height: int | None) -> None:
        """Make the next sync search older blocks."""
        async with self._chain.lock(self._lock_timeout):
            await self._sync_all_headers()
            start = self._start()
            header = self._chain.header(start - 1)
            if (height is not None and height >= start) or (
                time_ is not None and time_ - BIRTHDAY_MARGIN >= header.time
            ):
                date = datetime.fromtimestamp(header.time, UTC)
                raise SyncError(
                    f"the wallet already searches all the blocks since {start} "
                    f"({date:%Y-%m-%d})"
                )
            self._wallet.set_birthday(time_, height)

    async def _sync_all_headers(self) -> None:
        await self._init_chain()
        # Ask every peer, because some can be late or on a chain with less work.
        for peer in list(self.peers):
            try:
                await self._sync_headers(peer)
            except PeerError as e:
                await self._drop(peer, e)
        if not self.peers:
            raise NoPeers
        await self._get_old_headers()
        self._init_start_height()
        self._follow_chain()

    async def count_payments(self, scripts: Sequence[bytes]) -> Counter[bytes]:
        """Search scripts that are not in the wallet, after a sync.

        Return the number of outputs of each one.
        """
        counts: Counter[bytes] = Counter()
        async with self._chain.lock(self._lock_timeout):
            start, tip = self._start(), self._tip()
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
        if peer not in self.peers:
            return
        log.warning("%s", reason)
        if isinstance(reason, FalseFilter):
            self.liars.add((peer.host, peer.port))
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
        heights = self._chain.header_range()
        assert heights is not None
        return heights[1]

    def _first_header(self) -> int:
        heights = self._chain.header_range()
        assert heights is not None
        return heights[0]

    async def _init_chain(self) -> None:
        """Start the chain at the last checkpoint.

        The headers that come after it are fully checked. The ones before don't need to
        be, because they are proved by its hash.
        """
        checkpoint = self._network.checkpoints[-1]
        heights = self._chain.header_range()
        if heights is None:
            header = await self._ask_any(
                partial(Peer.get_header, block_hash=checkpoint.block_hash)
            )
            with self._chain.transaction():
                self._chain.add_headers(checkpoint.height, [header])
        elif heights[0] < checkpoint.height <= heights[1] and (
            self._chain.header(checkpoint.height).hash != checkpoint.block_hash
        ):
            # The checkpoint is new, and we were on another chain
            with self._chain.transaction():
                self._chain.disconnect_blocks(checkpoint.height - 1)

    async def _get_old_headers(self) -> None:
        """Extend the chain back to the last checkpoint before the birthday."""
        for checkpoint in reversed(self._network.checkpoints):
            first = self._first_header()
            if self._is_before_birthday(first):
                return
            if checkpoint.height < first:
                rows = await self._ask_any(
                    partial(self._get_headers_between, checkpoint, first)
                )
                with self._chain.transaction():
                    self._chain.add_raw_headers(checkpoint.height, rows)

    async def _get_headers_between(
        self, checkpoint: Checkpoint, end: int, peer: Peer
    ) -> list[tuple[bytes, bytes]]:
        """Return the headers from a checkpoint to a block that we know, excluded."""
        header = await peer.get_header(checkpoint.block_hash)
        rows: list[tuple[bytes, bytes]] = []
        count = end - checkpoint.height
        while len(rows) < count:
            self._progress("old headers", len(rows), count)
            batch = await peer.get_headers([header.hash])
            if not batch:
                raise PeerError(f"{peer} does not have all the headers")
            for following in batch[: count - len(rows)]:
                if following.prev_hash != header.hash:
                    raise PeerError(f"{peer} sent headers that don't connect")
                rows.append((header.hash, header.serialize()))
                header = following
        if [header.hash] != self._chain.block_hashes(end, end):
            raise PeerError(f"{peer} sent headers that don't lead to our chain")
        return rows

    def _is_before_birthday(self, height: int) -> bool:
        if (start := self._store.get_int("start_height")) is not None:
            return height < start
        if (birthday := self._store.get_int("birthday_height")) is not None:
            return height < birthday
        if (birthday := self._store.get_int("birthday_time")) is not None:
            return self._chain.header(height).time < birthday - BIRTHDAY_MARGIN
        return True

    async def _sync_headers(self, peer: Peer) -> None:
        checkpoint = self._network.checkpoints[-1]
        while True:
            tip = self._tip()
            self._progress("headers", tip, max(tip, peer.start_height))
            headers = await peer.get_headers(self._locator())
            if not headers:
                return
            fork = self._chain.height_of(headers[0].prev_hash)
            if fork is None:
                raise PeerError(f"{peer} does not follow our block chain")
            if fork < checkpoint.height <= tip:
                raise PeerError(f"{peer} does not follow the last checkpoint")
            is_last = len(headers) < MAX_HEADERS
            if fork == tip:
                self._check_headers(peer, fork, headers)
                with self._chain.transaction():
                    self._chain.add_headers(fork + 1, headers)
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

    def _locator(self) -> list[bytes]:
        """Hashes of our chain, from the tip and with increasing gaps."""
        height = self._tip()
        first = min(height, self._network.checkpoints[-1].height)
        locator = []
        step = 1
        while height > first:
            locator += self._chain.block_hashes(height, height)
            if len(locator) >= 10:
                step *= 2
            height -= step
        return locator + self._chain.block_hashes(first, first)

    def _check_headers(
        self, peer: Peer, fork: int, headers: Sequence[BlockHeader]
    ) -> None:
        """Check headers that come after the block at height fork."""
        previous = self._chain.headers(fork - MEDIAN_TIME_SPAN + 1, fork)
        times = [h.time for h in previous]
        parent = previous[-1]
        max_time = int(time.time()) + MAX_FUTURE_BLOCK_TIME
        checkpoint = self._network.checkpoints[-1]
        for height, header in enumerate(headers, fork + 1):
            error = None
            if header.prev_hash != parent.hash:
                error = "does not connect to the previous one"
            elif height == checkpoint.height and header.hash != checkpoint.block_hash:
                error = "is not the one of the checkpoint"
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
        ours = self._chain.headers(fork + 1, self._tip())
        if sum(work(h.bits) for h in headers) <= sum(work(h.bits) for h in ours):
            return
        log.warning(
            "Chain reorganization: %d blocks replaced after height %d, new tip %s",
            len(ours),
            fork,
            hash_to_hex(headers[-1].hash),
        )
        with self._chain.transaction():
            self._chain.disconnect_blocks(fork)
            self._chain.add_headers(fork + 1, headers)

    def _follow_chain(self) -> None:
        """Undo the blocks that were replaced since the wallet was last synced.

        Do the same with those whose filter was false: they must be searched again.
        """
        blocks = self._store.recent_blocks()
        if not blocks:
            return
        for height, *state in reversed(blocks):
            current = self._chain.block_states(height, height)
            # Either filter header can be unknown
            if current and all(
                ours == theirs or None in (ours, theirs)
                for ours, theirs in zip(state, current[0], strict=True)
            ):
                fork = height
                break
        else:
            # Too many were replaced to know where the chains split
            fork = min(self._start(), blocks[0][0]) - 1
        if fork == blocks[-1][0]:
            return
        try:
            with self._store.transaction():
                self._wallet.disconnect_blocks(fork)
        except BaseException:
            self._wallet.reload()
            raise

    def _remember_blocks(self, height: int) -> None:
        """Save the blocks on which the state of the wallet depends."""
        blocks = self._store.recent_blocks()
        first = max(height - RECENT_BLOCKS + 1, blocks[-1][0] + 1 if blocks else 0)
        if first <= height:
            first = max(first, self._first_header())
            start = self._start()
            self._store.add_recent_blocks(
                first,
                [
                    # The filters before the birthday don't matter
                    (block_hash, filter_header_ if i >= start else None)
                    for i, (block_hash, filter_header_) in enumerate(
                        self._chain.block_states(first, height), first
                    )
                ],
            )

    # Filters

    def _start(self) -> int:
        """The first block to search"""
        start = self._store.get_int("start_height")
        assert start is not None
        return start

    def _init_start_height(self) -> None:
        """Choose the first block to search, the first time that we sync."""
        if self._store.get_int("start_height") is not None:
            return
        first, tip = self._first_header(), self._tip()
        # There is nothing to find in the block of the first checkpoint. The times are
        # not always increasing, but the difference is far below our margin.
        heights = range(first + 1, tip + 1)
        start = heights.start + bisect.bisect_left(
            heights, True, key=lambda height: not self._is_before_birthday(height)
        )
        with self._store.transaction():
            self._store.set_int("start_height", start)
            self._remember_blocks(start - 1)

    async def _sync_filters(self) -> None:
        """Download the filters from the birthday to the tip, if we don't have them."""
        await self._check_stored_filters()
        checkpoint = self._network.checkpoints[-1].height
        start, tip = self._start(), self._tip()
        # Always get all those that come after the checkpoint, to be able to check them
        first, last = self._chain.filter_range() or (checkpoint + 1, checkpoint)
        total = max(0, tip - last) + max(0, first - start)
        done = 0
        size = self._network.estimate_filters(
            last + 1, tip
        ) + self._network.estimate_filters(start, first - 1)
        step = f"filters (about {size / 1e6:,.0f} MB)" if size >= 1e6 else "filters"
        while last < tip:
            self._progress(step, done, total)
            heights = range(last + 1, min(last + MAX_FILTERS, tip) + 1)
            rows = await self._get_agreed_filters(heights, self._filter_header(last))
            with self._chain.transaction():
                self._chain.add_filters(last + 1, rows)
            last += len(rows)
            done += len(rows)
        while start < first:
            self._progress(step, done, total)
            heights = range(max(start, first - MAX_FILTERS), first)
            rows = await self._ask_any(partial(self._get_proved_filters, heights))
            first -= len(rows)
            with self._chain.transaction():
                self._chain.add_filters(first, rows)
            done += len(rows)

    def _filter_header(self, height: int) -> bytes | None:
        """The filter header of a block. We must have its filter, or the next one."""
        if self._chain.block_states(height, height)[0][1] is not None:
            return self._chain.filter(height)[0]
        assert height == self._network.checkpoints[-1].height
        return self._network.last_filter_header

    async def _check_stored_filters(self) -> None:
        """Replace the stored filters if they are false.

        This is possible if all the peers lied when they were downloaded.
        """
        checkpoint = self._network.checkpoints[-1].height
        while heights := self._chain.filter_range():
            first, last = heights
            proof = self._network.last_filter_header
            if first <= checkpoint <= last and self._filter_header(checkpoint) != (
                proof or self._filter_header(checkpoint)
            ):
                # The checkpoint is new
                self._remove_filters(first)
                return
            if last <= checkpoint:
                return
            for peer in list(self.peers):
                try:
                    false_height = await self._compare_filters(peer, checkpoint, last)
                except PeerError as e:
                    await self._drop(peer, e)
                    continue
                if false_height is not None:
                    self._remove_filters(false_height)
                    # Compare the others with what is left
                    break
            else:
                break
        if not self.peers:
            raise NoPeers

    def _remove_filters(self, first: int) -> None:
        log.warning(
            "The filters from block %d were false. The blocks are searched again", first
        )
        with self._chain.transaction():
            self._chain.remove_filters(first)

    async def _compare_filters(
        self, peer: Peer, checkpoint: int, last: int
    ) -> int | None:
        """Compare the filters of a peer with the ones that we have.

        Return the height of the first one that is false in ours, if any.
        """

        async def ask(height: int) -> tuple[bytes, bytes]:
            """The filter header before this block, and the filter hash"""
            hashes = self._chain.block_hashes(height, height)
            answer = await self._get_filter_headers(peer, height, hashes)
            return answer.prev_header, answer.hashes[0]

        # Each header depends on all the filters before it, so we can search the first
        # difference by bisection.
        same, different = checkpoint, last + 1
        height = last
        while different - same > 1:
            prev_header, filter_hash = await ask(height)
            if filter_header(filter_hash, prev_header) == self._filter_header(height):
                same = height
            else:
                different = height
            height = (same + different) // 2
        if different > last:
            return None
        prev_header, filter_hash = await ask(different)
        if prev_header != (self._filter_header(same) or prev_header):
            raise FalseFilter(peer, same)
        ours = self._chain.filter(different)[1]
        if filter_hash == hash256(ours):
            # Only possible if we don't know the filter header of the checkpoint
            raise FilterConflict(f"{peer} has other filters before block {different}")
        plausible = await self._judge(
            different, {filter_hash: [peer]}, {hash256(ours): ours}
        )
        if filter_hash not in plausible:
            raise FalseFilter(peer, different)
        if hash256(ours) in plausible:
            raise FilterConflict(
                f"{peer} has another filter for block {different} than the one that "
                "was received earlier"
            )
        return different

    async def _get_agreed_filters(
        self, heights: range, base: bytes | None
    ) -> list[tuple[bytes, bytes]]:
        """Return the filter headers and filters of blocks after the checkpoint.

        All the peers must agree about them. The base is the filter header before them.
        """
        hashes = self._chain.block_hashes(heights[0], heights[-1])
        base, filter_hashes = await self._agreed_filter_hashes(heights, hashes, base)

        async def request(peer: Peer) -> list[bytes]:
            return await self._get_filters(peer, heights[0], hashes, filter_hashes)

        return _with_headers(await self._ask_any(request), base)

    async def _get_proved_filters(
        self, heights: range, peer: Peer
    ) -> list[tuple[bytes, bytes]]:
        """Return the filter headers and filters of blocks before those that we have."""
        hashes = self._chain.block_hashes(heights[0], heights[-1])
        answer = await self._get_filter_headers(peer, heights[0], hashes)
        header = answer.prev_header
        for filter_hash in answer.hashes:
            header = filter_header(filter_hash, header)
        # They must lead to the ones that we know
        if heights.stop <= self._tip():
            next_header, next_filter = self._chain.filter(heights.stop)
            is_proved = filter_header(hash256(next_filter), header) == next_header
        else:
            is_proved = header == (self._network.last_filter_header or header)
        if not is_proved:
            raise FalseFilter(peer, heights[-1])
        filters = await self._get_filters(peer, heights[0], hashes, answer.hashes)
        return _with_headers(filters, answer.prev_header)

    async def _agreed_filter_hashes(
        self, heights: range, hashes: Sequence[bytes], base: bytes | None
    ) -> tuple[bytes, list[bytes]]:
        peers = list(self.peers)
        results = await asyncio.gather(
            *(self._get_filter_headers(peer, heights[0], hashes) for peer in peers),
            return_exceptions=True,
        )
        answers: dict[Peer, FilterHeaders] = {}
        for peer, result in zip(peers, results, strict=True):
            if isinstance(result, PeerError):
                await self._drop(peer, result)
            elif isinstance(result, BaseException):
                raise result
            elif base is not None and result.prev_header != base:
                await self._drop(peer, FalseFilter(peer, heights[0] - 1))
            else:
                answers[peer] = result
        while answers:
            first = next(iter(answers.values()))
            if all(answer == first for answer in answers.values()):
                return first.prev_header, first.hashes
            if any(a.prev_header != first.prev_header for a in answers.values()):
                raise FilterConflict(
                    f"the peers disagree about the filters before block {heights[0]}: "
                    + ", ".join(map(str, answers))
                )
            await self._resolve_conflict(heights, answers)
            answers = {p: a for p, a in answers.items() if p in self.peers}
        raise NoPeers

    async def _resolve_conflict(
        self, heights: range, answers: dict[Peer, FilterHeaders]
    ) -> None:
        """Drop the peers that lie about the first filter on which they disagree."""
        columns = list(zip(*(a.hashes for a in answers.values()), strict=True))
        index = next(i for i, hashes in enumerate(columns) if len(set(hashes)) > 1)
        height, filter_hashes = heights[index], columns[index]
        sources: dict[bytes, list[Peer]] = {}
        for peer, filter_hash in zip(answers, filter_hashes, strict=True):
            sources.setdefault(filter_hash, []).append(peer)
        plausible = await self._judge(height, sources, {})
        for filter_hash, peers in sources.items():
            if filter_hash not in plausible:
                for peer in peers:
                    await self._drop(peer, FalseFilter(peer, height))
        if len(plausible) > 1:
            raise FilterConflict(
                f"the peers disagree about the filter of block {height}, and the block "
                f"does not tell which one is right: {', '.join(map(str, self.peers))}"
            )

    async def _judge(
        self, height: int, sources: dict[bytes, list[Peer]], known: dict[bytes, bytes]
    ) -> set[bytes]:
        """Download a block, and return the hashes of the filters that can be right.

        Each filter is either known, or comes from the peers that gave its hash.
        """
        header = self._chain.header(height)
        filters = dict(known)
        for filter_hash, peers in sources.items():
            for peer in peers:
                try:
                    (filters[filter_hash],) = await self._get_filters(
                        peer, height, [header.hash], [filter_hash]
                    )
                    break
                except PeerError as e:
                    await self._drop(peer, e)
        block = await self._ask_any(partial(Peer.get_block, header=header))
        return plausible_filters(block, filters)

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
        self,
        peer: Peer,
        height: int,
        hashes: Sequence[bytes],
        filter_hashes: Sequence[bytes],
    ) -> list[bytes]:
        filters = await peer.get_filters(height, hashes)
        if [hash256(f) for f in filters] != list(filter_hashes):
            raise PeerError(f"{peer} sent filters that don't match their hashes")
        return filters

    # Search

    async def _scan(self) -> None:
        start, tip = self._start(), self._tip()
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
        rows = list(self._chain.filters(first, last))
        if len(rows) != last - first + 1:
            raise SyncError(f"some filters are missing from {self._chain.path}")
        matcher = ScriptMatcher(scripts)
        for height, block_hash, filter_ in rows:
            # This takes a while, so allow to cancel it
            if height % YIELD_INTERVAL == 0:
                await asyncio.sleep(0)
            try:
                if not matcher.match(filter_, block_hash):
                    continue
            except DeserializationError as e:
                # The peers agree about this filter, so there is no better one.
                raise FilterConflict(f"block {height} has an invalid filter") from e
            header = self._chain.header(height)
            yield height, await self._ask_any(partial(Peer.get_block, header=header))

    async def _scan_blocks(self, scripts: list[bytes], first: int, last: int) -> None:
        """Search scripts in a range of blocks. Stop early if there are new ones."""
        async for height, block in self._matching_blocks(scripts, first, last):
            known_scripts = len(self._store.scripts())
            try:
                with self._store.transaction():
                    self._wallet.add_block_txs(block.txs, height)
                    self._store.set_scanned(scripts, height)
                    self._remember_blocks(height)
            except BaseException:
                self._wallet.reload()
                raise
            if len(self._store.scripts()) != known_scripts:
                return
        with self._store.transaction():
            self._store.set_scanned(scripts, last)
            self._remember_blocks(last)


def _with_headers(filters: Sequence[bytes], base: bytes) -> list[tuple[bytes, bytes]]:
    """Add the filter header of each filter. The base is the one before them."""
    rows = []
    header = base
    for filter_ in filters:
        header = filter_header(hash256(filter_), header)
        rows.append((header, filter_))
    return rows
