"""Addresses, coins and payments. Nothing in this module uses the network."""

from __future__ import annotations

import math
import secrets
import time
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from . import secp256k1
from .keys import (
    DEFAULT_ACCOUNT_PATH,
    ExtendedKey,
    Seed,
    WrongPassword,
    format_path,
    parse_path,
)
from .params import NETWORKS, Network
from .primitives import (
    SIGHASH_ALL_FORKID,
    OutPoint,
    Transaction,
    TxInput,
    TxOutput,
)
from .script import (
    decode_address,
    encode_address,
    may_carry_tokens,
    p2pkh_script,
    push,
)
from .serialize import hash_to_hex, ser_compact_size
from .store import Store

RECEIVE = 0
CHANGE = 1

# Number of consecutive unused addresses to watch. Coins received past a longer gap
# won't be found when the wallet is restored from its seed phrase.
GAP_LIMIT = 20
# When there are not enough unused addresses, add some until there are this many. The
# past blocks have to be searched again for the new ones, so it must not happen often.
SEARCH_AHEAD = 100

COINBASE_MATURITY = 100

# Nodes don't relay transactions outside of these limits.
DUST_SATS = 546
MAX_TX_SIZE = 100_000
DEFAULT_FEE_RATE = 1.0
# Protects from typos
MAX_FEE_RATE = 100.0

# push(64 bytes signature + sighash byte) + push(33 bytes public key)
_INPUT_SCRIPT_SIZE = 1 + 65 + 1 + 33
_INPUT_SIZE = 36 + 1 + _INPUT_SCRIPT_SIZE + 4


# Prefix of the labels in the metadata
_LABEL = "label/"


class PaymentError(ValueError):
    pass


@dataclass(frozen=True)
class KeyPath:
    chain: int
    index: int


@dataclass(frozen=True)
class Coin:
    outpoint: OutPoint
    output: TxOutput
    key_path: KeyPath
    height: int | None
    # It can be spent before it is in a block, because nobody else can cancel it
    is_ours: bool
    is_coinbase: bool
    may_carry_tokens: bool


@dataclass(frozen=True)
class Balance:
    """All amounts in satoshis, and exclusive of each other."""

    confirmed: int = 0
    unconfirmed: int = 0
    immature: int = 0
    # Coins that the wallet refuses to spend because it could burn tokens
    token_locked: int = 0


@dataclass(frozen=True)
class HistoryEntry:
    txid: bytes
    height: int | None
    # Positive if the wallet received money. This includes the fee.
    delta_sats: int
    # When this wallet found it, as a UNIX time
    added_at: float = field(compare=False)


@dataclass(frozen=True)
class AddressInfo:
    address: str
    key_path: KeyPath
    tx_count: int
    # The coins that it has now
    sats: int


@dataclass(frozen=True)
class TxPart:
    """An input or an output of a transaction. What others spend is unknown."""

    output: TxOutput | None
    address: str | None
    is_mine: bool


@dataclass(frozen=True)
class TxDetails:
    tx: Transaction
    entry: HistoryEntry
    inputs: tuple[TxPart, ...]
    outputs: tuple[TxPart, ...]
    # None if it is unknown, because it has inputs that are not ours
    fee: int | None


class CoinStatus(Enum):
    CONFIRMED = "confirmed"
    UNCONFIRMED = "unconfirmed"
    # Mined less than 100 blocks ago
    IMMATURE = "immature"
    # Never spent, because it could burn tokens
    TOKEN_LOCKED = "token_locked"


@dataclass(frozen=True)
class _WalletTx:
    tx: Transaction
    height: int | None
    added_at: int


class Wallet:
    def __init__(self, store: Store):
        self.store = store
        network = store.get("network")
        chain_keys = store.get("chain_keys")
        if network is None or chain_keys is None:
            raise ValueError("the wallet file is incomplete")
        self.network: Network = NETWORKS[network.decode()]
        self._chain_keys: list[ExtendedKey] = []
        self._paths: dict[bytes, KeyPath] = {}
        self._txs: dict[bytes, _WalletTx] = {}
        # These two are derived from the transactions, to not search in all of them
        # each time that one is added.
        self._spent_by: dict[OutPoint, bytes] = {}
        self._first_unused = {RECEIVE: 0, CHANGE: 0}
        self._labels: dict[str, str] = {}
        self.reload()

    @classmethod
    def create(
        cls,
        path: Path,
        network: Network,
        seed: Seed,
        password: str,
        *,
        account_path: str = DEFAULT_ACCOUNT_PATH,
        birthday_time: int | None = None,
        birthday_height: int | None = None,
    ) -> Wallet:
        """Create a wallet file. The blocks before its birthday are not searched."""
        account = seed.account(account_path)
        store = Store.create(path)
        with store.transaction():
            store.set("network", network.name.encode())
            store.set("encrypted_seed", seed.encrypt(password))
            _store_account(store, account, account_path)
        wallet = cls(store)
        wallet.set_birthday(birthday_time, birthday_height)
        with store.transaction():
            wallet._extend_addresses()
        return wallet

    @classmethod
    def open(cls, path: Path) -> Wallet:
        return cls(Store.open(path))

    def close(self) -> None:
        self.store.close()

    def reload(self) -> None:
        """Read the state from the database again, after it was modified."""
        self._paths = {
            script: KeyPath(chain, index)
            for script, chain, index, _ in self.store.scripts()
        }
        chain_keys = self.store.get("chain_keys")
        assert chain_keys is not None
        self._chain_keys = _parse_chain_keys(chain_keys)
        self._txs = {
            tx.txid: _WalletTx(tx, height, added_at)
            for tx, height, added_at in self.store.txs()
        }
        # The null input of coinbases is not a coin, and they all have the same one.
        self._spent_by = {
            i.prevout: txid
            for txid, entry in self._txs.items()
            if not entry.tx.is_coinbase
            for i in entry.tx.inputs
        }
        self._find_first_unused()
        self._labels = {
            key: value.decode() for key, value in self.store.get_all(_LABEL).items()
        }

    @asynccontextmanager
    async def exclusive(self, timeout: float | None = None) -> AsyncIterator[None]:
        """Lock the wallet, and get the changes made by other processes."""
        async with self.store.lock(timeout):
            self.reload()
            yield

    def seed(self, password: str) -> Seed:
        encrypted = self.store.get("encrypted_seed")
        if encrypted is None:
            raise WrongPassword("this wallet has no seed")
        return Seed.decrypt(encrypted, password)

    @property
    def account_path(self) -> str:
        path = self.store.get("account_path")
        return path.decode() if path else DEFAULT_ACCOUNT_PATH

    def set_birthday(self, time_: int | None, height: int | None) -> None:
        """Search all the blocks since this birthday at the next sync.

        The transactions that we already know are kept. But all the addresses have to be
        searched again, as the coins that are found now may have been spent later.
        """
        values = {"birthday_time": time_, "birthday_height": height}
        with self.store.transaction():
            for key, value in values.items():
                self.store.set(key, None)
                if value is not None:
                    self.store.set_int(key, value)
            self.store.set("start_height", None)
            self.store.forget_scans()

    def switch_account(self, seed: Seed, account_path: str) -> None:
        """Use another derivation path. The wallet must then be synced again."""
        if any(entry.height is None for entry in self._txs.values()):
            raise PaymentError("wait until the pending transactions are in a block")
        account = seed.account(account_path)
        try:
            with self.store.transaction():
                self.store.delete_scripts_and_txs()
                _store_account(self.store, account, account_path)
                self.reload()
                self._extend_addresses()
        except BaseException:
            self.reload()
            raise

    # Addresses

    def address(self) -> str:
        """The first receiving address that was never used."""
        return self._address(RECEIVE)

    def _address(self, chain: int) -> str:
        return encode_address(self.network.address_prefix, self._next_script(chain))

    def address_of(self, script: bytes) -> str | None:
        """The address of any script, or None if it has no address."""
        try:
            return encode_address(self.network.address_prefix, script)
        except ValueError:
            return None

    def is_our_address(self, address: str) -> bool:
        return decode_address(self.network.address_prefix, address) in self._paths

    def addresses(self) -> list[AddressInfo]:
        """Our addresses, in the order in which they are used.

        We search more of them than what is useful to show.
        """
        txs: dict[bytes, set[bytes]] = {script: set() for script in self._paths}
        for txid, entry in self._txs.items():
            for script in self._our_scripts(entry.tx):
                txs[script].add(txid)
        sats = dict.fromkeys(self._paths, 0)
        for coin in self.coins():
            sats[coin.output.script] += coin.output.sats
        return [
            AddressInfo(
                encode_address(self.network.address_prefix, script),
                path,
                len(txs[script]),
                sats[script],
            )
            for script, path in sorted(
                self._paths.items(), key=lambda item: (item[1].chain, item[1].index)
            )
            if path.index < self._first_unused[path.chain] + GAP_LIMIT
        ]

    def _our_scripts(self, tx: Transaction) -> set[bytes]:
        """Our scripts in the inputs and outputs of a transaction."""
        scripts = {o.script for o in tx.outputs if o.script in self._paths}
        return scripts | {
            output.script for i in tx.inputs if (output := self._our_output(i.prevout))
        }

    # Labels

    def address_label(self, address: str) -> str:
        return self._labels.get(f"address/{address}", "")

    def set_address_label(self, address: str, label: str) -> None:
        self._set_label(f"address/{address}", label)

    def tx_label(self, txid: bytes) -> str:
        """The label of a transaction, or else of our addresses that it pays."""
        if label := self._labels.get(f"tx/{hash_to_hex(txid)}"):
            return label
        if not self._labels or txid not in self._txs:
            return ""
        labels = [
            self.address_label(encode_address(self.network.address_prefix, o.script))
            for o in self._txs[txid].tx.outputs
            if o.script in self._paths
        ]
        return ", ".join(dict.fromkeys(filter(None, labels)))

    def set_tx_label(self, txid: bytes, label: str) -> None:
        self._set_label(f"tx/{hash_to_hex(txid)}", label)

    def _set_label(self, key: str, label: str) -> None:
        """Save a label. Use this outside of any transaction."""
        with self.store.transaction():
            self.store.set(_LABEL + key, label.encode() if label else None)
        if label:
            self._labels[key] = label
        else:
            self._labels.pop(key, None)

    def _next_script(self, chain: int) -> bytes:
        path = KeyPath(chain, self._first_unused[chain])
        return next(script for script, p in self._paths.items() if p == path)

    def _find_first_unused(self) -> None:
        self._first_unused = {RECEIVE: 0, CHANGE: 0}
        for entry in self._txs.values():
            self._mark_used(entry.tx)

    def _mark_used(self, tx: Transaction) -> None:
        for output in tx.outputs:
            if path := self._paths.get(output.script):
                self._first_unused[path.chain] = max(
                    self._first_unused[path.chain], path.index + 1
                )

    def _extend_addresses(self) -> None:
        for chain in (RECEIVE, CHANGE):
            count = sum(path.chain == chain for path in self._paths.values())
            unused = count - self._first_unused[chain]
            if unused >= GAP_LIMIT:
                continue
            for index in range(count, count - unused + SEARCH_AHEAD):
                script = p2pkh_script(self._chain_keys[chain].child(index).pubkey)
                self.store.add_script(script, chain, index)
                self._paths[script] = KeyPath(chain, index)
            # A transaction that we already have may use one of the new addresses
            self._find_first_unused()

    # Transactions

    def add_block_txs(self, txs: Iterable[Transaction], height: int) -> None:
        """Add the transactions of a block that involve us."""
        # The order of transactions in a block is not chronological on eCash, so one
        # can spend an output that is created further in the block.
        remaining = list(txs)
        while True:
            relevant = [tx for tx in remaining if self._is_relevant(tx)]
            if not relevant:
                return
            for tx in relevant:
                self._add_tx(tx, height)
            remaining = [tx for tx in remaining if tx.txid not in self._txs]

    def disconnect_blocks(self, height: int) -> None:
        """Undo the blocks above this height, after a chain reorganization.

        Their transactions are likely to be in the new blocks too, so they are only
        marked as unconfirmed. Coinbase transactions are the exception.
        """
        for entry in list(self._txs.values()):
            if entry.tx.is_coinbase and (entry.height or 0) > height:
                self._remove_tx(entry.tx)
        self.store.disconnect_blocks(height)
        # A payment made just after the wallet's creation may be in an earlier block now
        start = self.store.get_int("start_height")
        if start is not None:
            self.store.set_int("start_height", min(start, height + 1))
        self.reload()

    def add_unconfirmed_tx(self, tx: Transaction) -> None:
        self._add_tx(tx, None)

    def unconfirmed_txs(self) -> list[Transaction]:
        """Our own pending payments, to broadcast again. Parents come first."""
        pending = sorted(
            (e for e in self._txs.values() if e.height is None),
            key=lambda entry: entry.added_at,
        )
        return [entry.tx for entry in pending if self._is_ours(entry.tx)]

    def _add_tx(self, tx: Transaction, height: int | None) -> None:
        # The null input of coinbases is not a coin, and they all have the same one.
        spent = [] if tx.is_coinbase else [i.prevout for i in tx.inputs]
        # Another version of a pending transaction may have been mined instead
        for prevout in spent:
            other = self._spent_by.get(prevout, tx.txid)
            if other != tx.txid:
                if height is None:
                    raise PaymentError("a coin is already spent")
                self._remove_tx(self._txs[other].tx)
        known = self._txs.get(tx.txid)
        added_at = known.added_at if known else time.time_ns()
        self.store.put_tx(tx, height, added_at)
        self._txs[tx.txid] = _WalletTx(tx, height, added_at)
        self._spent_by.update(dict.fromkeys(spent, tx.txid))
        self._mark_used(tx)
        self._extend_addresses()

    def _remove_tx(self, tx: Transaction) -> None:
        """Forget a transaction, and all the ones that depend on it."""
        to_remove = [tx.txid]
        while to_remove:
            txid = to_remove.pop()
            entry = self._txs.pop(txid, None)
            if entry is None:
                continue
            self.store.delete_tx(txid)
            for i in entry.tx.inputs:
                self._spent_by.pop(i.prevout, None)
            for index in range(len(entry.tx.outputs)):
                if spender := self._spent_by.get(OutPoint(txid, index)):
                    to_remove.append(spender)
        self._find_first_unused()

    def _known_output(self, outpoint: OutPoint) -> TxOutput | None:
        """The output if it is in one of our transactions."""
        entry = self._txs.get(outpoint.txid)
        if entry is None or outpoint.index >= len(entry.tx.outputs):
            return None
        return entry.tx.outputs[outpoint.index]

    def _our_output(self, outpoint: OutPoint) -> TxOutput | None:
        """The output if it was sent to us, even if it is spent."""
        output = self._known_output(outpoint)
        return output if output and output.script in self._paths else None

    def _is_relevant(self, tx: Transaction) -> bool:
        return any(o.script in self._paths for o in tx.outputs) or any(
            self._our_output(i.prevout) for i in tx.inputs
        )

    def _is_ours(self, tx: Transaction) -> bool:
        return all(self._our_output(i.prevout) for i in tx.inputs)

    def coins(self) -> list[Coin]:
        """The unspent outputs, including the ones that can't be spent yet."""
        spent = {i.prevout for e in self._txs.values() for i in e.tx.inputs}
        coins = []
        for txid, entry in self._txs.items():
            tokens = any(may_carry_tokens(o.script) for o in entry.tx.outputs)
            for index, output in enumerate(entry.tx.outputs):
                outpoint = OutPoint(txid, index)
                path = self._paths.get(output.script)
                if path is None or outpoint in spent:
                    continue
                coins.append(
                    Coin(
                        outpoint,
                        output,
                        path,
                        entry.height,
                        is_ours=self._is_ours(entry.tx),
                        is_coinbase=entry.tx.is_coinbase,
                        may_carry_tokens=tokens,
                    )
                )
        return coins

    @property
    def tip_height(self) -> int:
        """The last block that was searched"""
        blocks = self.store.recent_blocks()
        return blocks[-1][0] if blocks else 0

    def _is_immature(self, coin: Coin) -> bool:
        return coin.is_coinbase and (
            coin.height is None or self.tip_height + 1 - coin.height < COINBASE_MATURITY
        )

    def _is_spendable(self, coin: Coin) -> bool:
        return (
            not coin.may_carry_tokens
            and not self._is_immature(coin)
            and (coin.height is not None or coin.is_ours)
        )

    def balance(self) -> Balance:
        totals = {status.value: 0 for status in CoinStatus}
        for coin in self.coins():
            totals[self.coin_status(coin).value] += coin.output.sats
        return Balance(**totals)

    def coin_status(self, coin: Coin) -> CoinStatus:
        if coin.may_carry_tokens:
            return CoinStatus.TOKEN_LOCKED
        if self._is_immature(coin):
            return CoinStatus.IMMATURE
        return CoinStatus.UNCONFIRMED if coin.height is None else CoinStatus.CONFIRMED

    @property
    def tx_count(self) -> int:
        return len(self._txs)

    def tx_details(self, txid: bytes) -> TxDetails | None:
        if txid not in self._txs:
            return None
        tx = self._txs[txid].tx
        spent = [self._known_output(i.prevout) for i in tx.inputs]
        fee = None
        if None not in spent:
            fee = sum(o.sats for o in spent if o) - sum(o.sats for o in tx.outputs)
        return TxDetails(
            tx,
            self._history_entry(txid),
            tuple(map(self._tx_part, spent)),
            tuple(map(self._tx_part, tx.outputs)),
            fee,
        )

    def _tx_part(self, output: TxOutput | None) -> TxPart:
        if output is None:
            return TxPart(None, None, False)
        address = self.address_of(output.script)
        return TxPart(output, address, output.script in self._paths)

    def history(self) -> list[HistoryEntry]:
        """Our transactions, the oldest first."""
        entries = sorted(
            self._txs.items(),
            key=lambda item: (
                item[1].height is None,
                item[1].height or 0,
                item[1].added_at,
            ),
        )
        return [self._history_entry(txid) for txid, _ in entries]

    def _history_entry(self, txid: bytes) -> HistoryEntry:
        entry = self._txs[txid]
        received = sum(o.sats for o in entry.tx.outputs if o.script in self._paths)
        spent = sum(
            output.sats
            for i in entry.tx.inputs
            if (output := self._our_output(i.prevout))
        )
        return HistoryEntry(
            txid, entry.height, received - spent, entry.added_at / 1_000_000_000
        )

    # Payments

    def build_payment(
        self, address: str, sats: int | None, fee_rate: float = DEFAULT_FEE_RATE
    ) -> UnsignedPayment:
        """Prepare a payment. Without an amount, send all the coins."""
        if not 1 <= fee_rate <= MAX_FEE_RATE:
            raise PaymentError(
                f"the fee rate must be between 1 and {MAX_FEE_RATE:g} satoshis/byte"
            )
        script = decode_address(self.network.address_prefix, address)
        if sats is not None and sats < DUST_SATS:
            raise PaymentError(f"the minimum amount is {DUST_SATS} satoshis")

        # Spending the largest coins first makes the smallest transaction.
        available = sorted(
            filter(self._is_spendable, self.coins()),
            key=lambda coin: coin.output.sats,
            reverse=True,
        )
        if sats is None:
            selected = available
            total = sum(c.output.sats for c in selected)
            sats = total - _fee(len(selected), [script], fee_rate)
            if sats < DUST_SATS:
                raise PaymentError("not enough funds")
            return self._payment(selected, [TxOutput(sats, script)])

        selected = []
        total = 0
        for coin in available:
            selected.append(coin)
            total += coin.output.sats
            if total >= sats + _fee(len(selected), [script], fee_rate):
                break
        else:
            raise PaymentError("not enough funds")

        outputs = [TxOutput(sats, script)]
        change_script = self._next_script(CHANGE)
        change = total - sats - _fee(len(selected), [script, change_script], fee_rate)
        if change >= DUST_SATS:
            # A random position hides which output is the change
            outputs.insert(secrets.randbelow(2), TxOutput(change, change_script))
        return self._payment(selected, outputs)

    def _payment(self, coins: list[Coin], outputs: list[TxOutput]) -> UnsignedPayment:
        tx = Transaction(tuple(TxInput(c.outpoint) for c in coins), tuple(outputs))
        if _tx_size(len(coins), [o.script for o in outputs]) > MAX_TX_SIZE:
            raise PaymentError(
                "the transaction is too large, send a smaller amount first"
            )
        return UnsignedPayment(tx, tuple(coins))

    def sign(self, payment: UnsignedPayment, password: str) -> Transaction:
        account = self.seed(password).account(self.account_path)
        tx = payment.tx
        scripts = []
        for i, coin in enumerate(payment.coins):
            key = account.derive((coin.key_path.chain, coin.key_path.index))
            assert key.seckey is not None
            if p2pkh_script(key.pubkey) != coin.output.script:
                raise PaymentError("the seed does not match the addresses")
            msg_hash = tx.signature_hash(i, coin.output.script, coin.output.sats)
            sig = secp256k1.schnorr_sign(key.seckey, msg_hash)
            # Catches hardware faults, which could otherwise leak the key.
            if not secp256k1.schnorr_verify(key.pubkey, sig, msg_hash):
                raise PaymentError("failed to sign")
            scripts.append(push(sig + bytes([SIGHASH_ALL_FORKID])) + push(key.pubkey))
        return tx.with_input_scripts(scripts)


@dataclass(frozen=True)
class UnsignedPayment:
    tx: Transaction
    coins: tuple[Coin, ...]

    @property
    def fee(self) -> int:
        return sum(c.output.sats for c in self.coins) - sum(
            o.sats for o in self.tx.outputs
        )


def first_scripts(account: ExtendedKey, count: int) -> list[bytes]:
    """The scripts of the first receiving addresses of an account"""
    receive = account.child(RECEIVE)
    return [p2pkh_script(receive.child(index).pubkey) for index in range(count)]


def _store_account(store: Store, account: ExtendedKey, path: str) -> None:
    store.set("account_path", format_path(parse_path(path)).encode())
    # These are not secret for our purpose: they can't spend, and let us sync without
    # the password. Anyone with both one of them and one of its private keys could
    # compute all the others, so never export those.
    keys = (account.child(RECEIVE), account.child(CHANGE))
    store.set("chain_keys", b"".join(key.pubkey + key.chain_code for key in keys))


def _parse_chain_keys(data: bytes) -> list[ExtendedKey]:
    return [ExtendedKey(data[i : i + 33], data[i + 33 : i + 65]) for i in (0, 65)]


def _tx_size(input_count: int, output_scripts: list[bytes]) -> int:
    return (
        4
        + len(ser_compact_size(input_count))
        + input_count * _INPUT_SIZE
        + len(ser_compact_size(len(output_scripts)))
        + sum(8 + 1 + len(script) for script in output_scripts)
        + 4
    )


def _fee(input_count: int, output_scripts: list[bytes], fee_rate: float) -> int:
    # Round up, to never be below the minimum rate of the nodes.
    return math.ceil(_tx_size(input_count, output_scripts) * fee_rate)
