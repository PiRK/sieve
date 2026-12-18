"""Command line interface."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, closing, contextmanager, suppress
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .chain import ChainStore
from .database import StoreError
from .discovery import Address, find_peers, resolve_seeds
from .keys import (
    COMMON_ACCOUNT_PATHS,
    DEFAULT_ACCOUNT_PATH,
    InvalidSeedPhrase,
    Seed,
    WrongPassword,
)
from .p2p import Peer, PeerError
from .params import NETWORKS, Network
from .paths import default_data_dir
from .serialize import hash_to_hex
from .sync import NoPeers, SyncError, Synchronizer
from .wallet import (
    DEFAULT_FEE_RATE,
    GAP_LIMIT,
    HistoryEntry,
    PaymentError,
    Wallet,
    first_scripts,
)

SATS_PER_XEC = 100
# Enough to notice a peer that lies about filters
WANTED_PEERS = 3
# In seconds
LOCK_TIMEOUT = 10
MAX_RECONNECT_DELAY = 60


class UsageError(Exception):
    pass


def format_xec(sats: int) -> str:
    return f"{Decimal(sats) / SATS_PER_XEC:,.2f} XEC"


def parse_xec(text: str) -> int:
    try:
        sats = Decimal(text.replace(",", "")) * SATS_PER_XEC
    except InvalidOperation as e:
        raise UsageError(f"{text} is not a valid amount") from e
    if not sats.is_finite() or sats <= 0 or sats != int(sats):
        raise UsageError("the amount must be positive, with at most 2 decimals")
    return int(sats)


def parse_peer(text: str, network: Network) -> tuple[str, int]:
    """Accept host, host:port, an IPv6 address or [IPv6 address]:port"""
    host, separator, port = text.rpartition(":")
    if text.startswith("[") and text.endswith("]"):
        return text[1:-1], network.port
    if not separator or (":" in host and not host.startswith("[")):
        return text, network.port
    if not port.isdecimal() or not 0 < int(port) < 65536:
        raise UsageError(f"invalid peer address: {text}")
    return host.strip("[]"), int(port)


def ask_password(confirm: bool = False) -> str:
    if (password := os.environ.get("SIEVE_PASSWORD")) is not None:
        return password
    password = getpass.getpass("Password: ")
    if confirm and getpass.getpass("Repeat the password: ") != password:
        raise UsageError("the passwords are different")
    return password


def ask_new_password() -> str:
    password = ask_password(confirm=True)
    if not password:
        raise UsageError("the password can't be empty")
    return password


def show_message(text: str) -> None:
    """Replace the current line of the terminal."""
    if sys.stderr.isatty():
        print(f"\r\x1b[K{text}", end="", file=sys.stderr, flush=True)


def show_progress(step: str, done: int, total: int) -> None:
    show_message(f"Downloading {step}: {done}/{total}")


@contextmanager
def progress_line() -> Iterator[None]:
    """Erase the progress at the end, so that it does not mix with the output."""
    try:
        yield
    finally:
        if sys.stderr.isatty():
            print("\r\x1b[K", end="", file=sys.stderr, flush=True)


async def connect(args: argparse.Namespace, network: Network) -> list[Peer]:
    if args.peer:
        addresses = [parse_peer(p, network) for p in args.peer]
        result = await find_peers(addresses, network, ask_others=False)
    else:
        with progress_line():
            show_message("Looking for nodes that serve block filters")
            addresses = await resolve_seeds(network)
            result = await find_peers(addresses, network, WANTED_PEERS)
    peers = result.peers
    if not peers:
        raise UsageError(
            f"none of the {result.tried} nodes tried serves block filters "
            f"({result.reachable} answered). Use --peer with a node that runs with "
            "-blockfilterindex=1 -peerblockfilters=1"
        )
    if len(peers) == 1:
        print(
            f"Warning: {peers[0]} is the only peer. It can hide recent transactions, "
            "because its block filters can't be compared with the ones of others.",
            file=sys.stderr,
        )
    return peers


@asynccontextmanager
async def open_synchronizer(
    args: argparse.Namespace, wallet: Wallet, lock_timeout: float | None
) -> AsyncIterator[Synchronizer]:
    with closing(ChainStore.open(args.data_dir, wallet.network)) as chain:
        peers = await connect(args, wallet.network)
        synchronizer = Synchronizer(wallet, chain, peers, show_progress, lock_timeout)
        try:
            yield synchronizer
        finally:
            await synchronizer.close()


async def update(synchronizer: Synchronizer, wallet: Wallet) -> None:
    with progress_line():
        await synchronizer.sync()
    # Our payments may have been forgotten by the nodes, or never received.
    for tx in wallet.unconfirmed_txs():
        await synchronizer.broadcast(tx)


@asynccontextmanager
async def synced_wallet(
    args: argparse.Namespace,
) -> AsyncIterator[tuple[Wallet, Synchronizer]]:
    """Open and sync the wallet, and lock it until the end of this context."""
    with closing(Wallet.open(args.wallet)) as wallet:
        async with (
            open_synchronizer(args, wallet, LOCK_TIMEOUT) as synchronizer,
            wallet.exclusive(LOCK_TIMEOUT),
        ):
            await update(synchronizer, wallet)
            yield wallet, synchronizer


# Commands


def ask_passphrase() -> str:
    if (passphrase := os.environ.get("SIEVE_PASSPHRASE")) is not None:
        return passphrase
    passphrase = getpass.getpass("BIP39 passphrase: ")
    if getpass.getpass("Repeat the BIP39 passphrase: ") != passphrase:
        raise UsageError("the passphrases are different")
    return passphrase


def print_backup(wallet: Wallet, seed: Seed) -> None:
    print(f"    Seed phrase: {seed.phrase}")
    if seed.passphrase:
        print(f"    Passphrase:  {seed.passphrase}")
    print(f"    Path:        {wallet.account_path}")
    if birthday := format_birthday(wallet):
        print(f"    Birthday:    {birthday}")
    print(
        "\nThe path and the birthday are not secret. The birthday makes restoring the "
        "wallet much\nfaster."
    )


def format_birthday(wallet: Wallet) -> str | None:
    """Return the birthday in the format of the restore command."""
    if (height := wallet.store.get_int("birthday_height")) is not None:
        return str(height)
    if (time_ := wallet.store.get_int("birthday_time")) is not None:
        return datetime.fromtimestamp(time_, UTC).strftime("%Y-%m-%d")
    return None


def cmd_create(args: argparse.Namespace) -> None:
    password = ask_new_password()
    seed = Seed.generate()
    with closing(
        Wallet.create(
            args.wallet,
            NETWORKS[args.network],
            seed,
            password,
            birthday_time=int(time.time()),
        )
    ) as wallet:
        print(f"Created {args.wallet}\n")
        print("Write this down, and keep it secret. It is the backup of the wallet:\n")
        print_backup(wallet, seed)
        print(f"\nAddress: {wallet.address()}")


def cmd_restore(args: argparse.Namespace) -> None:
    network = NETWORKS[args.network]
    phrase = os.environ.get("SIEVE_SEED_PHRASE") or getpass.getpass("Seed phrase: ")
    seed = Seed.from_phrase(phrase, ask_passphrase() if args.passphrase else "")
    birthday_time, birthday_height = get_birthday(args.birthday, network)
    with closing(
        Wallet.create(
            args.wallet,
            network,
            seed,
            ask_new_password(),
            account_path=args.path,
            birthday_time=birthday_time,
            birthday_height=birthday_height,
        )
    ) as wallet:
        print(f"Restored {args.wallet}")
        print(f"First address ({wallet.account_path}/0/0): {wallet.address()}\n")
    print(
        "If this is not the first address of your wallet, then the derivation path or "
        "the\npassphrase is different. Run the find-path command to try common paths, "
        "or else the\nsync command to find the transactions."
    )
    if birthday_height == network.default_birthday > 1:
        print(
            f"\nWarning: the coins received before block {birthday_height} (November "
            "2020) will not be found,\neven if they are still there."
        )
        if network.first_height < birthday_height:
            print("Use the rescan command if this wallet may be older.")


def get_birthday(text: str | None, network: Network) -> tuple[int | None, int | None]:
    """Return the time or the height. Ask for it if it was not given."""
    if text is not None:
        return parse_birthday(text, network)
    default = network.default_birthday
    print("When was this wallet first used? Older coins will not be found.")
    if network.first_height < default:
        print(
            "Going back before November 2020 downloads more data:\n"
            f"    since August 2017     {format_size(network, 478559)}\n"
            f"    since January 2015    {format_size(network, 337000)}\n"
            f"    since September 2013  {format_size(network, network.first_height)}"
        )
    while True:
        answer = input(f"YYYY-MM-DD or block height [{default}]: ").strip()
        if not answer:
            return None, default
        try:
            return parse_birthday(answer, network)
        except UsageError as e:
            print(f"Sorry, {e}")


def format_size(network: Network, height: int) -> str:
    size = network.estimate_filters(height, network.checkpoints[-1].height)
    return f"{size / 1e6:,.0f} MB"


def parse_birthday(text: str, network: Network) -> tuple[int | None, int | None]:
    if text.isdecimal():
        if int(text) < network.first_height:
            raise UsageError(
                f"blocks before height {network.first_height} are not supported"
            )
        return None, int(text)
    try:
        date = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError as e:
        raise UsageError("the birthday must be a height or YYYY-MM-DD") from e
    if date > datetime.now(UTC):
        raise UsageError("the birthday can't be in the future")
    return int(date.timestamp()), None


def cmd_rescan(args: argparse.Namespace) -> None:
    async def run() -> None:
        with closing(Wallet.open(args.wallet)) as wallet:
            birthday = get_birthday(args.birthday, wallet.network)
            async with (
                open_synchronizer(args, wallet, LOCK_TIMEOUT) as synchronizer,
                wallet.exclusive(LOCK_TIMEOUT),
            ):
                with progress_line():
                    await synchronizer.set_birthday(*birthday)
                await update(synchronizer, wallet)
                print(f"Birthday:     {format_birthday(wallet)}")
                print_balance(wallet)

    asyncio.run(run())


def cmd_seed(args: argparse.Namespace) -> None:
    with closing(Wallet.open(args.wallet)) as wallet:
        seed = wallet.seed(ask_password())
        print("Anyone who sees this seed phrase can spend your money:\n")
        print_backup(wallet, seed)


def cmd_find_path(args: argparse.Namespace) -> None:
    async def run() -> None:
        with closing(Wallet.open(args.wallet)) as wallet:
            seed = wallet.seed(ask_password())
            paths = dict.fromkeys([wallet.account_path, *COMMON_ACCOUNT_PATHS])
            scripts = {
                path: first_scripts(seed.account(path), GAP_LIMIT) for path in paths
            }
            async with (
                open_synchronizer(args, wallet, LOCK_TIMEOUT) as synchronizer,
                wallet.exclusive(LOCK_TIMEOUT),
            ):
                await update(synchronizer, wallet)
                with progress_line():
                    counts = await synchronizer.count_payments(
                        [script for group in scripts.values() for script in group]
                    )
                used = {
                    path: count
                    for path, group in scripts.items()
                    if (count := sum(counts[script] for script in group))
                }
                path = choose_path(used, wallet.account_path)
                if path == wallet.account_path:
                    print(f"The wallet uses {path}")
                    return
                wallet.switch_account(seed, path)
                print(f"The wallet now uses {path}")
                await update(synchronizer, wallet)
                print_balance(wallet)

    asyncio.run(run())


def choose_path(used: dict[str, int], current: str) -> str:
    if not used:
        print("No payment was found with any of the common derivation paths")
        return current
    paths = list(used)
    for number, (path, count) in enumerate(used.items(), 1):
        print(f"{number}. {path:<18} {count} payments received")
    answer = input(f"Path to use, from 1 to {len(paths)} [keep {current}]: ").strip()
    if not answer:
        return current
    if not answer.isdecimal() or not 1 <= int(answer) <= len(paths):
        raise UsageError(f"{answer} is not one of the choices")
    return paths[int(answer) - 1]


def cmd_address(args: argparse.Namespace) -> None:
    with closing(Wallet.open(args.wallet)) as wallet:
        print(wallet.address())


def print_balance(wallet: Wallet) -> None:
    balance = wallet.balance()
    print(f"Balance:      {format_xec(balance.confirmed)}")
    for label, sats in (
        ("Unconfirmed: ", balance.unconfirmed),
        ("Immature:    ", balance.immature),
        ("Token coins: ", balance.token_locked),
    ):
        if sats:
            print(f"{label} {format_xec(sats)}")


def cmd_balance(args: argparse.Namespace) -> None:
    with closing(Wallet.open(args.wallet)) as wallet:
        print_balance(wallet)


def print_transaction(entry: HistoryEntry) -> None:
    status = "pending" if entry.height is None else str(entry.height)
    amount = format_xec(entry.delta_sats)
    print(f"{status:>8}  {amount:>24}  {hash_to_hex(entry.txid)}", flush=True)


def cmd_history(args: argparse.Namespace) -> None:
    with closing(Wallet.open(args.wallet)) as wallet:
        for entry in wallet.history():
            print_transaction(entry)


def cmd_sync(args: argparse.Namespace) -> None:
    async def run() -> None:
        async with synced_wallet(args) as (wallet, _):
            print(f"Block height: {wallet.tip_height}")
            print_balance(wallet)

    asyncio.run(run())


def cmd_watch(args: argparse.Namespace) -> None:
    async def run() -> None:
        with closing(Wallet.open(args.wallet)) as wallet:
            async with open_synchronizer(args, wallet, None) as synchronizer:
                addresses = (
                    [parse_peer(p, wallet.network) for p in args.peer]
                    if args.peer
                    else [(p.host, p.port) for p in synchronizer.peers]
                )
                await watch(wallet, synchronizer, addresses, search=not args.peer)

    # Interrupting it is the normal way to stop.
    with suppress(KeyboardInterrupt):
        asyncio.run(run())


async def watch(
    wallet: Wallet,
    synchronizer: Synchronizer,
    addresses: list[Address],
    search: bool,
) -> None:
    network = wallet.network

    async def reconnect() -> None:
        # Those that we lose are replaced by themselves, as it takes a while to find
        # others that serve filters.
        connected = {(p.host, p.port) for p in synchronizer.peers}
        missing = [a for a in addresses if a not in connected | synchronizer.liars]
        if addresses and not (missing or connected or search):
            raise SyncError("all the nodes served false filters")
        result = await find_peers(missing, network, ask_others=False)
        synchronizer.peers += result.peers
        if search and not synchronizer.peers:
            seeds = await resolve_seeds(network)
            result = await find_peers(
                seeds, network, WANTED_PEERS, exclude=synchronizer.liars
            )
            synchronizer.peers += result.peers
            addresses.extend((p.host, p.port) for p in result.peers)

    async with wallet.exclusive():
        await update(synchronizer, wallet)
        print(f"Block height: {wallet.tip_height}")
        print_balance(wallet)
        print("Waiting for new blocks, press Ctrl+C to stop", flush=True)
        height = wallet.tip_height
        known = {entry.txid: entry for entry in wallet.history()}

    delay = 1
    while True:
        await synchronizer.wait_for_block()
        if not synchronizer.peers:
            if delay == 1:
                print("All the connections are lost, trying again", flush=True)
            await asyncio.sleep(delay)
            delay = min(2 * delay, MAX_RECONNECT_DELAY)
            await reconnect()
            if not synchronizer.peers:
                continue
        try:
            async with wallet.exclusive():
                await update(synchronizer, wallet)
                if wallet.tip_height != height:
                    height = wallet.tip_height
                    print(f"Block height: {height}", flush=True)
                current = {entry.txid: entry for entry in wallet.history()}
        except NoPeers:
            continue
        delay = 1
        for txid, entry in current.items():
            if entry != known.get(txid):
                print_transaction(entry)
        for txid in known.keys() - current.keys():
            print(f" dropped  {'':>24}  {hash_to_hex(txid)}", flush=True)
        known = current
        await reconnect()


def cmd_send(args: argparse.Namespace) -> None:
    async def run() -> None:
        sats = None if args.amount == "max" else parse_xec(args.amount)
        # Sync first, to not spend coins that were already spent with the same seed
        async with synced_wallet(args) as (wallet, synchronizer):
            payment = wallet.build_payment(args.address, sats, args.fee_rate)
            sent = sum(c.output.sats for c in payment.coins) - payment.fee
            print(f"To:     {args.address}")
            print(f"Amount: {format_xec(sent if sats is None else sats)}")
            print(f"Fee:    {format_xec(payment.fee)}")
            if not args.yes and input("Send? [y/N] ").strip().lower() != "y":
                print("Cancelled")
                return
            tx = wallet.sign(payment, ask_password())
            # Saved first: if we crash while broadcasting, the coins must not be used
            # for another payment. Each sync broadcasts it again.
            with wallet.store.transaction():
                wallet.add_unconfirmed_tx(tx)
            count = await synchronizer.broadcast(tx)
            print(f"Sent to {count} peers: {hash_to_hex(tx.txid)}")

    asyncio.run(run())


def cmd_peers(args: argparse.Namespace) -> None:
    async def run() -> None:
        network = NETWORKS[args.network]
        addresses = (
            [parse_peer(p, network) for p in args.peer]
            if args.peer
            else await resolve_seeds(network)
        )
        result = await find_peers(addresses, network, ask_others=not args.peer)
        for peer in result.peers:
            print(f"{peer}  {peer.user_agent}  height {peer.start_height}")
            await peer.close()
        print(
            f"{result.tried} nodes tried: {result.reachable} reachable, "
            f"{len(result.peers)} with block filters"
        )

    asyncio.run(run())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sieve", description="A compact block filter wallet for eCash"
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument(
        "-w",
        "--wallet",
        type=Path,
        help="the wallet file (default: wallet.sieve in the data directory)",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=default_data_dir(),
        help="where to keep the default wallet, and the blocks shared by all the "
        "wallets (default: %(default)s)",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def add(
        name: str,
        function: Callable[[argparse.Namespace], None],
        help_: str,
        network: bool = False,
        peers: bool = False,
    ) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=help_, description=help_)
        command.set_defaults(function=function)
        if network:
            command.add_argument("--network", choices=NETWORKS, default="mainnet")
        if peers:
            command.add_argument(
                "--peer",
                action="append",
                metavar="HOST[:PORT]",
                help="connect only to this node. Can be used several times",
            )
        return command

    add("create", cmd_create, "create a wallet with a new seed phrase", network=True)
    restore = add(
        "restore", cmd_restore, "create a wallet from a seed phrase", network=True
    )
    restore.add_argument(
        "--birthday",
        metavar="HEIGHT|YYYY-MM-DD",
        help="when the wallet was first used. Older coins are not found",
    )
    restore.add_argument(
        "--path",
        default=DEFAULT_ACCOUNT_PATH,
        help="the derivation path of the account (default: %(default)s)",
    )
    restore.add_argument(
        "--passphrase",
        action="store_true",
        help="ask for the BIP39 passphrase that extends the seed phrase",
    )
    add(
        "find-path",
        cmd_find_path,
        "search payments with the derivation paths of other wallets, to use one",
        peers=True,
    )
    rescan = add(
        "rescan", cmd_rescan, "search older blocks than the last time", peers=True
    )
    rescan.add_argument(
        "--birthday",
        metavar="HEIGHT|YYYY-MM-DD",
        help="when the wallet was first used",
    )
    add("seed", cmd_seed, "show what is needed to restore the wallet")
    add("address", cmd_address, "show an unused receiving address")
    add("balance", cmd_balance, "show the balance, as of the last sync")
    add("history", cmd_history, "list the transactions, as of the last sync")
    add("sync", cmd_sync, "find the new transactions", peers=True)
    add("watch", cmd_watch, "sync, then show the new transactions", peers=True)
    send = add("send", cmd_send, "send a payment", peers=True)
    send.add_argument("address")
    send.add_argument("amount", help="the amount in XEC, or max")
    send.add_argument(
        "--fee-rate",
        type=float,
        default=DEFAULT_FEE_RATE,
        help="in satoshis per byte (default: %(default)s)",
    )
    send.add_argument("--yes", action="store_true", help="don't ask to confirm")
    add(
        "peers",
        cmd_peers,
        "look for nodes that serve block filters",
        network=True,
        peers=True,
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s: %(message)s",
    )
    try:
        if args.wallet is None:
            args.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            args.wallet = args.data_dir / "wallet.sieve"
        args.function(args)
    except (
        InvalidSeedPhrase,
        PaymentError,
        PeerError,
        StoreError,
        SyncError,
        UsageError,
        WrongPassword,
        # InvalidAddress and other invalid parameters
        ValueError,
    ) as e:
        sys.exit(f"Error: {e}")
    except (KeyboardInterrupt, EOFError):
        sys.exit("Interrupted")
