"""A client for the Bitcoin P2P protocol, limited to what a light wallet needs.

The messages follow the same formats as Bitcoin ABC's functional test framework
(test/functional/test_framework/{messages,p2p}.py). Unlike a test, a wallet can't
trust the node it talks to, so everything received is checked: sizes, checksums,
and that the content is what we asked for.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass

from . import __version__
from .gcs import BASIC_FILTER_TYPE
from .params import Network
from .primitives import NULL_HASH, Block, BlockHeader, Transaction
from .serialize import (
    DeserializationError,
    Reader,
    hash256,
    hash_to_hex,
    ser_string,
    ser_vector,
)

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 70016
USER_AGENT = f"/sieve:{__version__}/"

NODE_NETWORK = 1 << 0
NODE_COMPACT_FILTERS = 1 << 6
REQUIRED_SERVICES = NODE_NETWORK | NODE_COMPACT_FILTERS

MSG_BLOCK = 2

# Limits enforced by the nodes
MAX_HEADERS = 2000
MAX_FILTER_HEADERS = 2000
MAX_FILTERS = 1000
MAX_MESSAGE_SIZE = 2 * 1024 * 1024
MAX_BLOCK_MESSAGE_SIZE = 32_000_000 + 256 * 1024

CONNECT_TIMEOUT = 10
REQUEST_TIMEOUT = 60
# Nodes send a ping every 2 minutes
IDLE_TIMEOUT = 300


class PeerError(Exception):
    """The peer is unreachable, unsuitable or misbehaving."""


class NotAvailable(PeerError):
    """The peer does not have what we asked for, maybe only for now."""


@dataclass(frozen=True)
class FilterHeaders:
    """The filter hashes of consecutive blocks, and the filter header before them."""

    prev_header: bytes
    hashes: list[bytes]


class Peer:
    """A connection to a node.

    The wallet always knows which answer it is waiting for, so there is no
    background task: messages are read while waiting, and the unrelated ones are
    dropped.
    """

    def __init__(self, host: str, port: int, network: Network):
        self.host = host
        self.port = port
        self.services = 0
        self.user_agent = ""
        self.start_height = 0
        self._network = network
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._ping_nonce = b""
        # The start of a message whose end is not received yet
        self._partial: bytes | None = None
        self._has_new_block = False

    def __str__(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}"

    async def connect(self) -> None:
        """Connect and do the version handshake."""
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                self._reader, self._writer = await asyncio.open_connection(
                    self.host, self.port
                )
                await self._handshake()
        except PeerError:
            await self.close()
            raise
        except (OSError, TimeoutError) as e:
            await self.close()
            raise PeerError(f"could not connect to {self}") from e

    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            with contextlib.suppress(OSError):
                await self._writer.wait_closed()
            self._writer = None

    # Requests

    async def get_header(self, block_hash: bytes) -> BlockHeader:
        """Get a single header. An empty locator means exactly this block."""
        headers = await self._get_headers([], block_hash)
        if len(headers) != 1 or headers[0].hash != block_hash:
            raise NotAvailable(f"{self} does not have block {hash_to_hex(block_hash)}")
        return headers[0]

    async def get_headers(self, locator: Sequence[bytes]) -> list[BlockHeader]:
        """Get the headers that follow the first block of the locator it knows."""
        return await self._get_headers(locator, NULL_HASH)

    async def _get_headers(
        self, locator: Sequence[bytes], stop_hash: bytes
    ) -> list[BlockHeader]:
        payload = bytes(4) + ser_vector(list(locator)) + stop_hash
        await self._request("getheaders", payload)
        async with self._answer("headers") as r:

            def read_header() -> BlockHeader:
                header = BlockHeader.read(r)
                if r.compact_size() != 0:
                    raise DeserializationError("a header must have no transaction")
                return header

            headers = r.vector(read_header)
            r.finish()
        if len(headers) > MAX_HEADERS:
            raise PeerError(f"{self} sent too many headers")
        return headers

    async def get_filter_headers(
        self, start_height: int, block_hashes: Sequence[bytes]
    ) -> FilterHeaders:
        assert 0 < len(block_hashes) <= MAX_FILTER_HEADERS
        await self._send_filter_request("getcfheaders", start_height, block_hashes[-1])
        async with self._answer("cfheaders") as r:
            filter_type, stop_hash = r.uint(1), r.read(32)
            result = FilterHeaders(r.read(32), r.vector(lambda: r.read(32)))
            r.finish()
        if (filter_type, stop_hash, len(result.hashes)) != (
            BASIC_FILTER_TYPE,
            block_hashes[-1],
            len(block_hashes),
        ):
            raise PeerError(f"{self} sent filter headers that we didn't request")
        return result

    async def get_filters(
        self, start_height: int, block_hashes: Sequence[bytes]
    ) -> list[bytes]:
        assert 0 < len(block_hashes) <= MAX_FILTERS
        await self._send_filter_request("getcfilters", start_height, block_hashes[-1])
        filters = []
        for block_hash in block_hashes:
            async with self._answer("cfilter") as r:
                received = r.uint(1), r.read(32)
                filters.append(r.string())
                r.finish()
            if received != (BASIC_FILTER_TYPE, block_hash):
                raise PeerError(f"{self} sent a filter that we didn't request")
        return filters

    async def get_block(self, header: BlockHeader) -> Block:
        inventory = MSG_BLOCK.to_bytes(4, "little") + header.hash
        await self._request("getdata", ser_vector([inventory]))
        async with self._answer("block") as r:
            block = Block.from_bytes(r.read(r.remaining))
        if block.header != header:
            raise PeerError(f"{self} sent a block that we didn't request")
        return block

    async def send_transaction(self, tx: Transaction) -> None:
        """Send a transaction, and wait until the node has processed it.

        Nodes don't tell whether they accepted it.
        """
        await self._request("tx", tx.serialize())
        async with self._answer("pong"):
            pass

    async def wait_for_block(self) -> None:
        """Wait until the peer announces a block, unless it did since the last call.

        It is safe to cancel this, and then to use the peer.
        """
        while not self._has_new_block:
            try:
                async with asyncio.timeout(IDLE_TIMEOUT):
                    await self._handle_unrequested(*await self._receive())
            except TimeoutError as e:
                raise PeerError(f"{self} stopped responding") from e
        self._has_new_block = False

    # Implementation

    async def _handshake(self) -> None:
        address = bytes(26)
        await self._send(
            "version",
            PROTOCOL_VERSION.to_bytes(4, "little")
            # We offer no service
            + bytes(8)
            + int(time.time()).to_bytes(8, "little")
            # The addresses of both ends, not needed
            + address * 2
            + os.urandom(8)
            + ser_string(USER_AGENT.encode())
            # Our height
            + bytes(4)
            # Don't announce transactions to us
            + b"\x00"
            # Extra entropy, only used for avalanche
            + os.urandom(8),
        )
        async with self._answer("version") as r:
            r.read(4)
            self.services = r.uint(8)
            r.read(8 + 26 * 2 + 8)
            self.user_agent = r.string()[:256].decode("ascii", "replace")
            self.start_height = r.signed_int(4)
        await self._send("verack")
        async with self._answer("verack"):
            pass

    async def _send_filter_request(
        self, command: str, start_height: int, stop_hash: bytes
    ) -> None:
        await self._request(
            command,
            bytes([BASIC_FILTER_TYPE]) + start_height.to_bytes(4, "little") + stop_hash,
        )

    async def _request(self, command: str, payload: bytes) -> None:
        """Send a message, followed by a ping.

        Nodes silently ignore the requests that they can't fulfill. But they process
        messages in order, so receiving the pong first means that there is no answer.
        """
        await self._send(command, payload)
        self._ping_nonce = os.urandom(8)
        await self._send("ping", self._ping_nonce)

    async def _send(self, command: str, payload: bytes = b"") -> None:
        if self._writer is None:
            raise PeerError(f"{self} is not connected")
        self._writer.write(
            self._network.magic
            + command.encode().ljust(12, b"\x00")
            + len(payload).to_bytes(4, "little")
            + hash256(payload)[:4]
            + payload
        )
        try:
            await self._writer.drain()
        except OSError as e:
            raise PeerError(f"{self} closed the connection") from e

    @contextlib.asynccontextmanager
    async def _answer(self, command: str) -> AsyncIterator[Reader]:
        """Wait for a message, and give access to its payload."""
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                while True:
                    received, payload = await self._receive()
                    is_our_pong = received == "pong" and payload == self._ping_nonce
                    if received == command and (received != "pong" or is_our_pong):
                        break
                    if is_our_pong:
                        raise NotAvailable(f"{self} does not have the requested data")
                    await self._handle_unrequested(received, payload)
            yield Reader(payload)
        except TimeoutError as e:
            raise PeerError(f"{self} did not answer with {command} in time") from e
        except DeserializationError as e:
            raise PeerError(f"{self} sent an invalid {command} message: {e}") from e

    async def _handle_unrequested(self, command: str, payload: bytes) -> None:
        if command == "ping":
            await self._send("pong", payload)
        elif command == "inv":
            r = Reader(payload)
            try:
                types = r.vector(lambda: (r.uint(4), r.read(32))[0])
            except DeserializationError as e:
                raise PeerError(f"{self} sent an invalid inv message: {e}") from e
            # We don't need the hash, as the headers are requested in any case.
            self._has_new_block |= MSG_BLOCK in types
        else:
            log.debug("%s: ignored %s message", self, command)

    async def _receive(self) -> tuple[str, bytes]:
        if self._reader is None:
            raise PeerError(f"{self} is not connected")
        try:
            if self._partial is None:
                self._partial = await self._reader.readexactly(24)
            r = Reader(self._partial)
            if r.read(4) != self._network.magic:
                raise PeerError(f"{self} is not on {self._network.name}")
            command = r.read(12).rstrip(b"\x00").decode("ascii", "replace")
            size, checksum = r.uint(4), r.read(4)
            limit = MAX_BLOCK_MESSAGE_SIZE if command == "block" else MAX_MESSAGE_SIZE
            if size > limit:
                raise PeerError(f"{self} sent an oversized {command} message")
            payload = await self._reader.readexactly(size)
            self._partial = None
        except (OSError, asyncio.IncompleteReadError) as e:
            raise PeerError(f"{self} closed the connection") from e
        if hash256(payload)[:4] != checksum:
            raise PeerError(f"{self} sent a {command} message with a bad checksum")
        return command, payload


async def resolve_seeds(network: Network) -> list[tuple[str, int]]:
    """Return node addresses from the DNS seeds. Most of them don't serve filters."""
    loop = asyncio.get_running_loop()
    results = await asyncio.gather(
        *(loop.getaddrinfo(seed, network.port) for seed in network.dns_seeds),
        return_exceptions=True,
    )
    hosts = {
        str(info[4][0])
        for result in results
        if not isinstance(result, BaseException)
        for info in result
    }
    return [(host, network.port) for host in sorted(hosts)]


async def probe(
    addresses: Sequence[tuple[str, int]], network: Network, wanted: int | None = None
) -> tuple[list[Peer], list[Peer]]:
    """Connect to nodes until enough of them serve block filters.

    Return the connected peers that do, and the disconnected ones that don't.
    """
    suitable: list[Peer] = []
    unsuitable: list[Peer] = []
    queue = list(addresses)

    async def worker() -> None:
        while queue and (wanted is None or len(suitable) < wanted):
            peer = Peer(*queue.pop(), network)
            try:
                await peer.connect()
            except PeerError as e:
                log.info("%s", e)
                continue
            if peer.services & REQUIRED_SERVICES == REQUIRED_SERVICES:
                suitable.append(peer)
            else:
                await peer.close()
                unsuitable.append(peer)

    await asyncio.gather(*(worker() for _ in range(16)))
    return suitable, unsuitable
