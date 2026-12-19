"""Everything that uses the network, in its own thread.

This thread has its own connections to the databases. The interface has another one to
the wallet, and reads it again when it is told that it changed.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable, Coroutine, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass, replace
from enum import Enum, auto
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal

from ..chain import ChainStore
from ..database import StoreError
from ..discovery import Address
from ..keys import WrongPassword
from ..p2p import Peer, PeerError
from ..peers import PeerBook, PeerSource
from ..sync import SyncError, Synchronizer
from ..wallet import PaymentError, UnsignedPayment, Wallet

log = logging.getLogger(__name__)

MIN_RETRY_DELAY = 5
MAX_RETRY_DELAY = 120
# Between two updates of the interface
PROGRESS_INTERVAL = 0.1
CHANGE_INTERVAL = 2


class State(Enum):
    CONNECTING = auto()
    SEARCHING = auto()
    SYNCING = auto()
    SYNCED = auto()
    # No node was found, or all the connections were lost
    OFFLINE = auto()
    ERROR = auto()


@dataclass(frozen=True)
class PeerInfo:
    address: str
    user_agent: str


@dataclass(frozen=True)
class Status:
    state: State = State.CONNECTING
    # What is being downloaded
    step: str = ""
    done: int = 0
    total: int = 0
    message: str = ""
    peers: tuple[PeerInfo, ...] = ()


class Backend(QObject):
    status_changed = Signal(object)
    wallet_changed = Signal()
    # The transaction id, and how many nodes received it
    payment_sent = Signal(bytes, int)
    payment_failed = Signal(str)
    rescan_failed = Signal(str)

    def __init__(self, wallet_path: Path, data_dir: Path, nodes: Sequence[Address]):
        super().__init__()
        self.status = Status()
        self._wallet_path = wallet_path
        self._data_dir = data_dir
        self._nodes = tuple(nodes)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._main_task: asyncio.Task[None] | None = None
        self._session_task: asyncio.Task[None] | None = None
        self._requests: asyncio.Queue[Callable[[], Coroutine[Any, Any, None]]]
        self._retry_now: asyncio.Event
        self._birthday: tuple[int | None, int | None] | None = None
        self._last_progress = 0.0
        self._last_change = 0.0
        self._tx_count = 0
        self._started = threading.Event()
        self._thread = threading.Thread(target=self._run, name="sieve-network")
        # These are only set in the thread
        self._wallet: Wallet
        self._synchronizer: Synchronizer

    # Called by the interface

    def start(self) -> None:
        self._thread.start()
        self._started.wait()

    def stop(self) -> None:
        if self._thread.is_alive():
            self._call(lambda: self._main_task and self._main_task.cancel())
            self._thread.join()

    def retry(self) -> None:
        """Don't wait for the next attempt to connect."""
        self._call(lambda: self._retry_now.set())

    def set_nodes(self, nodes: Sequence[Address]) -> None:
        """Connect only to these nodes, or find some if there are none."""

        def change() -> None:
            self._nodes = tuple(nodes)
            self._restart()

        self._call(change)

    def rescan(self, birthday: tuple[int | None, int | None]) -> None:
        def change() -> None:
            self._birthday = birthday
            self._restart()

        self._call(change)

    def send(self, payment: UnsignedPayment, password: str, label: str) -> None:
        """Sign and send a payment. The result is given by one of the signals."""
        self._call(
            lambda: self._requests.put_nowait(
                lambda: self._send(payment, password, label)
            )
        )

    def _call(self, function: Callable[[], object]) -> None:
        if self._loop is not None:
            # The loop is closed if the thread failed
            with suppress(RuntimeError):
                self._loop.call_soon_threadsafe(function)

    # In the thread

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.exception("The network thread failed")
            self._started.set()
            self._set_status(Status(State.ERROR, message=f"Internal error: {e!r}"))

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._main_task = asyncio.current_task()
        self._requests = asyncio.Queue()
        self._retry_now = asyncio.Event()
        with closing(Wallet.open(self._wallet_path)) as self._wallet:
            self._tx_count = self._wallet.tx_count
            network = self._wallet.network
            with (
                closing(ChainStore.open(self._data_dir, network)) as chain,
                closing(PeerBook.open(self._data_dir, network)) as book,
            ):
                self._started.set()
                while True:
                    # Restarting cancels this task, but not this one
                    self._session_task = asyncio.create_task(self._session(chain, book))
                    try:
                        await asyncio.wait({self._session_task})
                    finally:
                        self._session_task.cancel()
                        await asyncio.gather(self._session_task, return_exceptions=True)
                    if not self._session_task.cancelled():
                        self._session_task.result()

    def _restart(self) -> None:
        if self._session_task is not None:
            self._session_task.cancel()

    async def _session(self, chain: ChainStore, book: PeerBook) -> None:
        """Stay connected, with the same choice of nodes."""
        source = PeerSource(
            self._wallet.network,
            book,
            self._nodes,
            lambda: self._set_status(Status(State.SEARCHING)),
        )
        self._synchronizer = Synchronizer(
            self._wallet,
            chain,
            [],
            self._on_progress,
            lock_timeout=None,
            find_relays=source.connect_relays,
        )
        delay = MIN_RETRY_DELAY
        try:
            while True:
                try:
                    if await self._connect(source):
                        await self._sync()
                        delay = MIN_RETRY_DELAY
                        await self._wait()
                        continue
                    self._set_status(Status(State.OFFLINE, message=_no_peers(source)))
                except (StoreError, SyncError, PeerError, PaymentError) as e:
                    if self._synchronizer.peers:
                        self._set_status(Status(State.ERROR, message=str(e)))
                    else:
                        message = "The connections to the nodes are lost"
                        self._set_status(Status(State.OFFLINE, message=message))
                self._refuse_requests()
                self._retry_now.clear()
                try:
                    async with asyncio.timeout(delay):
                        await self._retry_now.wait()
                except TimeoutError:
                    delay = min(2 * delay, MAX_RETRY_DELAY)
        finally:
            self._refuse_requests()
            source.ban(self._synchronizer.liars)
            await self._synchronizer.close()

    async def _connect(self, source: PeerSource) -> bool:
        synchronizer = self._synchronizer
        source.ban(synchronizer.liars)
        if not synchronizer.peers:
            self._set_status(Status(State.CONNECTING))
        synchronizer.peers += await source.connect(synchronizer.peers)
        return bool(synchronizer.peers)

    async def _sync(self) -> None:
        async with self._wallet.exclusive():
            if self._birthday is not None:
                try:
                    await self._synchronizer.set_birthday(*self._birthday)
                except SyncError as e:
                    if not self._synchronizer.peers:
                        raise
                    self.rescan_failed.emit(str(e))
                self._birthday = None
            await self._synchronizer.update()
        self._changed()
        self._set_synced()

    async def _wait(self) -> None:
        """Wait for a block, and process the requests in the meantime."""
        while True:
            block = asyncio.create_task(self._synchronizer.wait_for_block())
            request = asyncio.create_task(self._requests.get())
            tasks = {block, request}
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if not request.cancelled():
                    self._requests.put_nowait(request.result())
            # Nothing above is lost if this task is cancelled
            while not self._requests.empty():
                await self._requests.get_nowait()()
            if not block.cancelled():
                block.result()
                return

    async def _send(self, payment: UnsignedPayment, password: str, label: str) -> None:
        try:
            async with self._wallet.exclusive():
                # To not spend coins that were already spent with the same seed
                await self._synchronizer.update()
                spendable = {coin.outpoint for coin in self._wallet.coins()}
                if not spendable.issuperset(coin.outpoint for coin in payment.coins):
                    raise PaymentError(
                        "some coins were spent in the meantime, please try again"
                    )
                tx = self._wallet.sign(payment, password)
                # Saved first: if we crash while broadcasting, the coins must not be
                # used for another payment. Each sync broadcasts it again.
                with self._wallet.store.transaction():
                    self._wallet.add_unconfirmed_tx(tx)
                if label:
                    self._wallet.set_tx_label(tx.txid, label)
                count = await self._synchronizer.broadcast(tx)
        except asyncio.CancelledError:
            self.payment_failed.emit(
                "the connection was interrupted. If the payment is in the history, it "
                "will be sent at the next connection"
            )
            raise
        except (WrongPassword, PaymentError, StoreError, SyncError, PeerError) as e:
            self.payment_failed.emit(str(e))
        else:
            self.payment_sent.emit(tx.txid, count)
        self._changed()
        self._set_synced()

    def _refuse_requests(self) -> None:
        while not self._requests.empty():
            self._requests.get_nowait()
            self.payment_failed.emit("there is no connection to any node")

    # Signals

    def _changed(self) -> None:
        self._last_change = time.monotonic()
        self._tx_count = self._wallet.tx_count
        self.wallet_changed.emit()

    def _on_progress(self, step: str, done: int, total: int) -> None:
        now = time.monotonic()
        if now - self._last_progress < PROGRESS_INTERVAL:
            return
        self._last_progress = now
        self._set_status(Status(State.SYNCING, step, done, total))
        if (
            self._wallet.tx_count != self._tx_count
            and now - self._last_change > CHANGE_INTERVAL
        ):
            self._changed()

    def _set_synced(self) -> None:
        if self._synchronizer.peers:
            self._set_status(Status(State.SYNCED))

    def _set_status(self, status: Status) -> None:
        peers: list[Peer] = []
        if hasattr(self, "_synchronizer"):
            peers = self._synchronizer.peers
        infos = tuple(PeerInfo(str(p), p.user_agent) for p in peers)
        self.status = replace(status, peers=infos)
        self.status_changed.emit(self.status)


def _no_peers(source: PeerSource) -> str:
    if source.has_only_liars:
        return "Your nodes served false filters, so they are not used anymore"
    if source.last_result.reachable:
        return "No node that serves block filters was found"
    return "No node could be reached"
