"""The wallet file: an SQLite database with the keys, addresses and transactions."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

from .database import Database, StoreError
from .primitives import Transaction

# How many blocks are remembered. After a deeper chain reorganization, everything has to
# be searched again.
RECENT_BLOCKS = 100


class Store(Database):
    VERSION = 3
    SCHEMA = (
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value BLOB NOT NULL) WITHOUT ROWID",
        # scanned_height is the last block where this script was searched
        """CREATE TABLE scripts (
            script BLOB PRIMARY KEY,
            chain INTEGER NOT NULL,
            idx INTEGER NOT NULL,
            scanned_height INTEGER,
            UNIQUE (chain, idx)
        ) WITHOUT ROWID""",
        # The height is NULL if the transaction is not in a block
        """CREATE TABLE txs (
            txid BLOB PRIMARY KEY,
            tx BLOB NOT NULL,
            height INTEGER,
            added_at INTEGER NOT NULL
        ) WITHOUT ROWID""",
        # The last blocks that were searched. The chain is shared with other wallets, so
        # it can be reorganized while this one is closed. A filter can also be replaced,
        # if it was false.
        """CREATE TABLE blocks (
            height INTEGER PRIMARY KEY,
            hash BLOB NOT NULL,
            filter_header BLOB
        )""",
    )

    @classmethod
    def create(cls, path: Path) -> Store:
        # This also makes sure that only the user can read the file, and that an
        # existing wallet is never overwritten.
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError as e:
            raise StoreError(f"{path} already exists") from e
        store = cls(path)
        store.create_tables()
        return store

    @classmethod
    def open(cls, path: Path) -> Store:
        if not path.exists():
            raise StoreError(f"there is no wallet at {path}")
        store = cls(path)
        store.check_version()
        return store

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

    def get_all(self, prefix: str) -> dict[str, bytes]:
        """The values of the keys that start with this, without it."""
        rows = self._db.execute(
            "SELECT key, value FROM meta WHERE substr(key, 1, ?) = ?",
            (len(prefix), prefix),
        )
        return {key[len(prefix) :]: bytes(value) for key, value in rows}

    def get_int(self, key: str) -> int | None:
        value = self.get(key)
        return None if value is None else int(value)

    def set_int(self, key: str, value: int) -> None:
        self.set(key, str(value).encode())

    # Blocks

    def recent_blocks(self) -> list[tuple[int, bytes, bytes | None]]:
        """The height, hash and filter header of the last blocks that were searched."""
        return self._db.execute("SELECT * FROM blocks ORDER BY height").fetchall()

    def add_recent_blocks(
        self, first: int, blocks: Sequence[tuple[bytes, bytes | None]]
    ) -> None:
        self._db.executemany(
            "INSERT INTO blocks VALUES (?, ?, ?)",
            ((height, *block) for height, block in enumerate(blocks, first)),
        )
        self._db.execute(
            "DELETE FROM blocks WHERE height <= (SELECT MAX(height) FROM blocks) - ?",
            (RECENT_BLOCKS,),
        )

    def disconnect_blocks(self, height: int) -> None:
        """Forget what was found in the blocks above this height."""
        self._db.execute("DELETE FROM blocks WHERE height > ?", (height,))
        self._db.execute("UPDATE txs SET height = NULL WHERE height > ?", (height,))
        self._db.execute(
            "UPDATE scripts SET scanned_height = ? WHERE scanned_height > ?",
            (height, height),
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

    def forget_scans(self) -> None:
        self._db.execute("UPDATE scripts SET scanned_height = NULL")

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
