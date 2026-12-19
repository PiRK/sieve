"""Find nodes that serve block filters. Few of them do."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import random
from collections import deque
from collections.abc import Iterable, Sequence, Set
from dataclasses import dataclass, field

from .p2p import REQUIRED_SERVICES, NodeAddress, Peer, PeerError
from .params import Network

log = logging.getLogger(__name__)

MAX_CONNECTIONS = 32
MAX_TRIES = 300
# How many nodes are asked for the addresses of others. Each one only gives a part of
# those that it knows.
MAX_SOURCES = 40
# So that a single node can't choose all our peers
MAX_ADDRESSES_PER_SOURCE = 20

# Flags that Bitcoin ABC never sets: segwit, xthin, and Bitcoin Cash. The nodes know
# many addresses of other networks, because some use the same message format.
FOREIGN_SERVICES = 1 << 3 | 1 << 4 | 1 << 5

# Host and port
Address = tuple[str, int]


@dataclass
class SearchResult:
    """The peers that were chosen are connected. The caller must close them."""

    peers: list[Peer] = field(default_factory=list)
    tried: int = 0
    reachable: int = 0


async def resolve_seeds(network: Network) -> list[Address]:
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


async def find_peers(
    addresses: Iterable[Address],
    network: Network,
    wanted: int | None = None,
    ask_others: bool = True,
    exclude: Set[Address] = frozenset(),
    services: int = REQUIRED_SERVICES,
    others: Iterable[Address] = (),
) -> SearchResult:
    """Connect to nodes until enough of them have these services.

    Try these addresses, and the ones that the nodes give if ask_others is set. Prefer
    the nodes that are not in the same network range as the others.
    """
    other_groups = {_group(*address) for address in others}
    known = [a for a in dict.fromkeys(addresses) if a not in exclude]
    seen = {*known, *exclude}
    if ask_others:
        random.shuffle(known)
    # The second one has the addresses given by nodes. They say that they serve filters,
    # but if it is wrong they must not take the place of the others.
    found_queue: deque[Address] = deque()
    queues = [deque(known), found_queue]
    result = SearchResult()
    # Peers in the same network range as another one. They are more likely to be run by
    # the same person, so they are only used if there is no other.
    spare: list[Peer] = []
    sources = 0
    tasks: set[asyncio.Task[tuple[Peer, list[NodeAddress]]]] = set()
    try:
        while wanted is None or len(result.peers) < wanted:
            while (
                any(queues)
                and len(tasks) < MAX_CONNECTIONS
                and (not ask_others or result.tried < MAX_TRIES)
            ):
                queues.reverse()
                queue = queues[0] or queues[1]
                peer = Peer(*queue.popleft(), network)
                ask = ask_others and sources < MAX_SOURCES
                tasks.add(asyncio.create_task(_try(peer, network, ask, services)))
                result.tried += 1
            if not tasks:
                break
            done, tasks = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                try:
                    peer, found = task.result()
                except PeerError as e:
                    log.info("%s", e)
                    continue
                result.reachable += 1
                sources += bool(found)
                new = _choose(found, network, seen)
                seen.update(new)
                found_queue.extend(new)
                if not _has_services(peer.services, services):
                    continue
                groups = {_group(p.host, p.port) for p in result.peers} | other_groups
                if wanted is None or _group(peer.host, peer.port) not in groups:
                    result.peers.append(peer)
                else:
                    spare.append(peer)
        if wanted is not None:
            count = max(0, wanted - len(result.peers))
            result.peers += spare[:count]
            # More than one may have been found at the same time
            spare = spare[count:] + result.peers[wanted:]
            del result.peers[wanted:]
    except BaseException:
        spare += result.peers
        raise
    finally:
        for task in tasks:
            task.cancel()
        for late in await asyncio.gather(*tasks, return_exceptions=True):
            if not isinstance(late, BaseException):
                spare.append(late[0])
        await asyncio.gather(*(peer.close() for peer in spare))
    return result


async def _try(
    peer: Peer, network: Network, ask: bool, services: int
) -> tuple[Peer, list[NodeAddress]]:
    """Connect, and only stay connected if this peer is useful."""
    useful = False
    try:
        await peer.connect()
        # Bitcoin Cash nodes accept our messages, but they don't have this block
        await peer.get_header(network.checkpoints[-1].block_hash)
        found = []
        if ask:
            try:
                found = await peer.get_addresses()
            except PeerError as e:
                log.info("%s", e)
        useful = _has_services(peer.services, services)
        return peer, found
    finally:
        if not useful:
            await peer.close()


def _has_services(services: int, wanted: int) -> bool:
    return services & wanted == wanted


def _choose(
    found: Sequence[NodeAddress], network: Network, seen: set[Address]
) -> list[Address]:
    """Choose which of the addresses given by a node are worth trying."""
    useful = {
        (a.host, a.port)
        for a in found
        if _has_services(a.services, REQUIRED_SERVICES)
        and not a.services & FOREIGN_SERVICES
        # Don't let others make us connect to the devices of the local network
        and (ipaddress.ip_address(a.host).is_global or network.allow_local_peers)
        and a.port
    } - seen
    return random.sample(sorted(useful), min(len(useful), MAX_ADDRESSES_PER_SOURCE))


def _group(host: str, port: int) -> object:
    """Identify a network range: /16 for IPv4 and /32 for IPv6."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host, port
    if not address.is_global:
        return host, port
    return address.version, address.packed[: 2 if address.version == 4 else 4]
