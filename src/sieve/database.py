"""Common parts of our SQLite databases."""

from __future__ import annotations

import asyncio
import fcntl
import os
import sqlite3
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import ClassVar


class StoreError(Exception):
    pass


class Database:
    VERSION: ClassVar[int]
    SCHEMA: ClassVar[tuple[str, ...]]

    def __init__(self, path: Path):
        self.path = path
        # Transactions are always explicit, see transaction()
        self._db = sqlite3.connect(path, isolation_level=None)

    def close(self) -> None:
        self._db.close()

    def version(self) -> int:
        """Return 0 for an empty database."""
        try:
            (version,) = self._db.execute("PRAGMA user_version").fetchone()
        except sqlite3.DatabaseError as e:
            raise StoreError(f"{self.path} is not a sieve file") from e
        return int(version)

    def check_version(self) -> None:
        if (version := self.version()) != self.VERSION:
            raise StoreError(f"{self.path} has an unsupported version ({version})")

    def create_tables(self) -> None:
        with self.transaction():
            # Another process may have done it in the meantime
            if self.version() == 0:
                for statement in self.SCHEMA:
                    self._db.execute(statement)
                self._db.execute(f"PRAGMA user_version = {self.VERSION}")

    @asynccontextmanager
    async def lock(self, timeout: float | None = None) -> AsyncIterator[None]:
        """Keep other processes from changing this database.

        This is for operations made of several transactions.
        """
        # SQLite's own locks would be lost if we locked the database file itself.
        path = self.path.with_name(self.path.name + ".lock")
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
                            f"{self.path} is used by another sieve command"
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
