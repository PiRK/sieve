"""The block headers and filters, shared by all the wallets of a network.

The headers start at a checkpoint. The filters start at the birthday of the oldest
wallet, or just after the last checkpoint if it is earlier. They are kept so that new
addresses, or other wallets, can be searched in past blocks without downloading them
again.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path

from .database import Database
from .params import Network
from .primitives import BlockHeader


class ChainStore(Database):
    VERSION = 1
    SCHEMA = (
        """CREATE TABLE headers (
            height INTEGER PRIMARY KEY,
            hash BLOB NOT NULL UNIQUE,
            header BLOB NOT NULL
        )""",
        """CREATE TABLE filters (
            height INTEGER PRIMARY KEY,
            filter_header BLOB NOT NULL,
            filter BLOB NOT NULL
        )""",
    )

    @classmethod
    def open(cls, data_dir: Path, network: Network) -> ChainStore:
        """Open the file of this network. It is created if needed."""
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = data_dir / f"{network.name}.chain"
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        chain = cls(path)
        if chain.version() == 0:
            chain.create_tables()
        chain.check_version()
        return chain

    # Headers. There is no gap between the first and the last.

    def header_range(self) -> tuple[int, int] | None:
        """The heights of the first and last headers."""
        return self._range("headers")

    def _range(self, table: str) -> tuple[int, int] | None:
        # With both in the same SELECT, SQLite reads the whole table
        first, last = self._db.execute(
            f"SELECT (SELECT MIN(height) FROM {table}),"
            f" (SELECT MAX(height) FROM {table})"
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

    def add_headers(self, first: int, headers: Iterable[BlockHeader]) -> None:
        self.add_raw_headers(first, ((h.hash, h.serialize()) for h in headers))

    def add_raw_headers(self, first: int, rows: Iterable[tuple[bytes, bytes]]) -> None:
        """Add headers with their hash."""
        self._db.executemany(
            "INSERT INTO headers VALUES (?, ?, ?)",
            ((height, *row) for height, row in enumerate(rows, first)),
        )

    def disconnect_blocks(self, height: int) -> None:
        """Remove the blocks above this height."""
        self._db.execute("DELETE FROM headers WHERE height > ?", (height,))
        self._db.execute("DELETE FROM filters WHERE height > ?", (height,))

    # Filters. There is no gap here either.

    def filter_range(self) -> tuple[int, int] | None:
        """The heights of the first and last filters."""
        return self._range("filters")

    def block_states(self, first: int, last: int) -> list[tuple[bytes, bytes | None]]:
        """The block hashes and the filter headers, when there is a filter.

        Two chains with the same state at some height have the same blocks and filters
        up to there.
        """
        return self._db.execute(
            "SELECT hash, filter_header FROM headers LEFT JOIN filters USING (height) "
            "WHERE height BETWEEN ? AND ? ORDER BY height",
            (first, last),
        ).fetchall()

    def remove_filters(self, first: int) -> None:
        """Remove the filters from this height."""
        self._db.execute("DELETE FROM filters WHERE height >= ?", (first,))

    def filter(self, height: int) -> tuple[bytes, bytes]:
        """The filter header and the filter of a block."""
        row = self._db.execute(
            "SELECT filter_header, filter FROM filters WHERE height = ?", (height,)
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
