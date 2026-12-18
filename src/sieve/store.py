"""The wallet file: an SQLite database with the keys, transactions and chain data.

The header chain starts at a checkpoint, and the block filters at the wallet's
birthday. The filters are kept so that new addresses can be searched in past
blocks without downloading them again.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import sqlite3
import time
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from .primitives import BlockHeader, Transaction

_SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value BLOB NOT NULL) WITHOUT ROWID;
CREATE TABLE headers (
    height INTEGER PRIMARY KEY,
    hash BLOB NOT NULL UNIQUE,
    header BLOB NOT NULL
);
CREATE TABLE filters (
    height INTEGER PRIMARY KEY,
    filter_header BLOB NOT NULL,
    filter BLOB NOT NULL
);
-- scanned_height is the last block where this script was searched
CREATE TABLE scripts (
    script BLOB PRIMARY KEY,
    chain INTEGER NOT NULL,
    idx INTEGER NOT NULL,
    scanned_height INTEGER,
    UNIQUE (chain, idx)
) WITHOUT ROWID;
-- The height is NULL if the transaction is not in a block
CREATE TABLE txs (
    txid BLOB PRIMARY KEY,
    tx BLOB NOT NULL,
    height INTEGER,
    added_at INTEGER NOT NULL
) WITHOUT ROWID;
"""


class StoreError(Exception):
    pass


class Store:
    def __init__(self, db: sqlite3.Connection, path: Path):
        self._db = db
        self._path = path

    @classmethod
    def create(cls, path: Path) -> Store:
        # This also makes sure that only the user can read the file, and that an
        # existing wallet is never overwritten.
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError as e:
            raise StoreError(f"{path} already exists") from e
        store = cls._connect(path)
        store._db.executescript(_SCHEMA)
        store._db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        return store

    @classmethod
    def open(cls, path: Path) -> Store:
        if not path.exists():
            raise StoreError(f"there is no wallet at {path}")
        store = cls._connect(path)
        try:
            (version,) = store._db.execute("PRAGMA user_version").fetchone()
        except sqlite3.DatabaseError as e:
            raise StoreError(f"{path} is not a wallet") from e
        if version != _SCHEMA_VERSION:
            raise StoreError(f"{path} has an unsupported version ({version})")
        return store

    @classmethod
    def _connect(cls, path: Path) -> Store:
        # Transactions are always explicit, see transaction()
        return cls(sqlite3.connect(path, isolation_level=None), path)

    def close(self) -> None:
        self._db.close()

    @asynccontextmanager
    async def lock(self, timeout: float | None = None) -> AsyncIterator[None]:
        """Prevent other processes from syncing this wallet or spending its coins.

        This is for operations made of several database transactions.
        """
        # SQLite's own locks would be lost if we locked the database file itself.
        path = self._path.with_name(self._path.name + ".lock")
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
        try:
            deadline = None if timeout is None else time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as e:
                    if deadline is not None and time.monotonic() > deadline:
                        raise StoreError(
                            f"{self._path} is used by another sieve command"
                        ) from e
                await asyncio.sleep(0.1)
            yield
        finally:
            os.close(fd)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Save everything done in this context, or nothing if it fails."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    # Metadata

    def get(self, key: str) -> bytes | None:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,))
        value = row.fetchone()
        return bytes(value[0]) if value else None

    def set(self, key: str, value: bytes | None) -> None:
        if value is None:
            self._db.execute("DELETE FROM meta WHERE key = ?", (key,))
        else:
            self._db.execute("REPLACE INTO meta VALUES (?, ?)", (key, value))

    def get_int(self, key: str) -> int | None:
        value = self.get(key)
        return None if value is None else int(value)

    def set_int(self, key: str, value: int) -> None:
        self.set(key, str(value).encode())

    # Headers

    def header_range(self) -> tuple[int, int] | None:
        """The heights of the first and last headers."""
        first, last = self._db.execute(
            "SELECT MIN(height), MAX(height) FROM headers"
        ).fetchone()
        return None if first is None else (first, last)

    def header(self, height: int) -> BlockHeader:
        (header,) = self.headers(height, height)
        return header

    def headers(self, first: int, last: int) -> list[BlockHeader]:
        rows = self._db.execute(
            "SELECT header FROM headers WHERE height BETWEEN ? AND ? ORDER BY height",
            (first, last),
        )
        return [BlockHeader.from_bytes(header) for (header,) in rows]

    def block_hashes(self, first: int, last: int) -> list[bytes]:
        rows = self._db.execute(
            "SELECT hash FROM headers WHERE height BETWEEN ? AND ? ORDER BY height",
            (first, last),
        )
        return [hash_ for (hash_,) in rows]

    def height_of(self, block_hash: bytes) -> int | None:
        row = self._db.execute(
            "SELECT height FROM headers WHERE hash = ?", (block_hash,)
        ).fetchone()
        return row[0] if row else None

    def add_headers(self, first: int, headers: Sequence[BlockHeader]) -> None:
        self._db.executemany(
            "INSERT INTO headers VALUES (?, ?, ?)",
            ((first + i, h.hash, h.serialize()) for i, h in enumerate(headers)),
        )

    def disconnect_blocks(self, height: int) -> None:
        """Forget everything that depends on the blocks above this height."""
        self._db.execute("DELETE FROM headers WHERE height > ?", (height,))
        self._db.execute("DELETE FROM filters WHERE height > ?", (height,))
        self._db.execute("UPDATE txs SET height = NULL WHERE height > ?", (height,))
        self._db.execute(
            "UPDATE scripts SET scanned_height = ? WHERE scanned_height > ?",
            (height, height),
        )

    # Filters

    def last_filter(self) -> tuple[int, bytes] | None:
        """The height and filter header of the last filter."""
        row = self._db.execute(
            "SELECT height, filter_header FROM filters ORDER BY height DESC LIMIT 1"
        )
        return row.fetchone()  # type: ignore[no-any-return]

    def filters(self, first: int, last: int) -> Iterator[tuple[int, bytes, bytes]]:
        """Yield the height, block hash and filter of each block."""
        return self._db.execute(
            "SELECT height, hash, filter FROM filters JOIN headers USING (height) "
            "WHERE height BETWEEN ? AND ? ORDER BY height",
            (first, last),
        )

    def add_filters(self, first: int, filters: Sequence[tuple[bytes, bytes]]) -> None:
        self._db.executemany(
            "INSERT INTO filters VALUES (?, ?, ?)",
            ((first + i, header, data) for i, (header, data) in enumerate(filters)),
        )

    # Scripts

    def scripts(self) -> list[tuple[bytes, int, int, int | None]]:
        """The script, chain, index and scanned height of our addresses."""
        return self._db.execute("SELECT * FROM scripts ORDER BY chain, idx").fetchall()

    def add_script(self, script: bytes, chain: int, index: int) -> None:
        self._db.execute(
            "INSERT INTO scripts VALUES (?, ?, ?, NULL)", (script, chain, index)
        )

    def set_scanned(self, scripts: Sequence[bytes], height: int) -> None:
        self._db.executemany(
            "UPDATE scripts SET scanned_height = ? WHERE script = ?",
            ((height, script) for script in scripts),
        )

    def delete_scripts_and_txs(self) -> None:
        self._db.execute("DELETE FROM scripts")
        self._db.execute("DELETE FROM txs")

    # Transactions

    def txs(self) -> list[tuple[Transaction, int | None, int]]:
        """The transactions, with their height and the time when they were added."""
        rows = self._db.execute("SELECT tx, height, added_at FROM txs")
        return [(Transaction.from_bytes(tx), h, added) for tx, h, added in rows]

    def put_tx(self, tx: Transaction, height: int | None, added_at: int) -> None:
        self._db.execute(
            "INSERT INTO txs VALUES (?, ?, ?, ?) "
            "ON CONFLICT DO UPDATE SET height = excluded.height",
            (tx.txid, tx.serialize(), height, added_at),
        )

    def delete_tx(self, txid: bytes) -> None:
        self._db.execute("DELETE FROM txs WHERE txid = ?", (txid,))
