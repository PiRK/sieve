"""Conversion of the wallet files made by older versions."""

from __future__ import annotations

from pathlib import Path

from .chain import ChainStore
from .params import NETWORKS
from .store import RECENT_BLOCKS, Store


async def migrate_wallet(path: Path, data_dir: Path, lock_timeout: float) -> None:
    """Convert the wallet if it is needed. It must exist."""
    store = Store(path)
    try:
        if store.version() != 1:
            return
        async with store.lock(lock_timeout):
            # Another process may have converted it in the meantime
            if store.version() == 1:
                await _share_blocks(store, data_dir, lock_timeout)
    finally:
        store.close()


async def _share_blocks(store: Store, data_dir: Path, lock_timeout: float) -> None:
    """Version 1 had the headers and filters in each wallet file."""
    db = store._db
    network = store.get("network")
    assert network is not None
    chain = ChainStore.open(data_dir, NETWORKS[network.decode()])
    try:
        async with chain.lock(lock_timeout):
            # Otherwise the missing blocks are downloaded by the next sync, as merging
            # them is not worth the trouble.
            if chain.header_range() is None:
                with chain.transaction():
                    for table in ("headers", "filters"):
                        chain._db.executemany(
                            f"INSERT INTO {table} VALUES (?, ?, ?)",
                            db.execute(f"SELECT * FROM {table}"),
                        )
    finally:
        chain.close()

    (last,) = db.execute("SELECT MAX(scanned_height) FROM scripts").fetchone()
    if last is None:
        last = (store.get_int("start_height") or 0) - 1
    blocks = db.execute(
        "SELECT height, hash FROM headers WHERE height BETWEEN ? AND ?",
        (last - RECENT_BLOCKS + 1, last),
    ).fetchall()
    with store.transaction():
        db.execute(
            "CREATE TABLE blocks (height INTEGER PRIMARY KEY, hash BLOB NOT NULL)"
        )
        db.executemany("INSERT INTO blocks VALUES (?, ?)", blocks)
        db.execute("DROP TABLE headers")
        db.execute("DROP TABLE filters")
        db.execute("PRAGMA user_version = 2")
    db.execute("VACUUM")
