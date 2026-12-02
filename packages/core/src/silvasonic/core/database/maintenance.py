"""Maintenance of the station database file (SQLite, ADR-0037).

**WAL checkpoint.**  Every commit is appended to ``silvasonic.db-wal``.  A
checkpoint copies those pages into the database file.  SQLite does that on
its own once the WAL holds about a thousand pages, but only as far as the
oldest open read transaction allows.  :func:`checkpoint_wal` is the regular
checkpoint the Janitor runs.

It runs ``wal_checkpoint(PASSIVE)`` and nothing else.  A passive checkpoint
copies what it can, takes no lock a writer needs and never waits: no
writer, the Recorder's Controller included, ever queues behind it.  It
does not shrink the ``-wal`` file.  Once every page is copied, the next
writer starts the WAL from its beginning again, so the file stops growing
and keeps the size it has.  Pages a reader still needs stay in the WAL
until a later checkpoint after that read has ended.

A checkpoint must run outside a transaction, and every transaction of the
engine starts with ``BEGIN IMMEDIATE``.  The statement therefore goes to the
driver connection directly.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from silvasonic.core.database.session import _get_engine
from sqlalchemy.ext.asyncio import AsyncEngine


@dataclass(frozen=True)
class WalCheckpointResult:
    """Outcome of one :func:`checkpoint_wal` call.

    Attributes:
        busy: SQLite reported that the checkpoint could not run to the end.
        wal_frames: Pages in the WAL when the checkpoint ran.
        checkpointed_frames: Pages of the WAL that are in the database file.
        wal_size_bytes: Size of the ``-wal`` file after the call.
    """

    busy: bool
    wal_frames: int
    checkpointed_frames: int
    wal_size_bytes: int

    @property
    def complete(self) -> bool:
        """Whether every page of the WAL is in the database file.

        ``False`` while a read transaction still needs pages of the WAL.
        """
        return not self.busy and self.checkpointed_frames >= self.wal_frames


def wal_size_bytes(engine: AsyncEngine) -> int:
    """Return the size of the engine's ``-wal`` file, ``0`` if there is none."""
    try:
        return os.stat(f"{engine.url.database}-wal").st_size
    except FileNotFoundError:
        return 0


async def _fetch_one(driver: Any, statement: str) -> Any:
    """Run ``statement`` on the driver connection and return its first row."""
    cursor = await driver.execute(statement)
    try:
        return await cursor.fetchone()
    finally:
        await cursor.close()


async def checkpoint_wal(engine: AsyncEngine | None = None) -> WalCheckpointResult:
    """Run a passive WAL checkpoint, which never holds up a writer.

    Args:
        engine: The engine to checkpoint; the station engine by default.

    Returns:
        What the checkpoint achieved.  An incomplete checkpoint is a normal
        outcome, not an error: something still reads, and the next call
        copies the rest.
    """
    engine = engine if engine is not None else _get_engine()
    async with engine.connect() as connection:
        raw = await connection.get_raw_connection()
        driver = raw.driver_connection
        if driver is None:  # pragma: no cover — a checked-out connection has one
            raise RuntimeError("database connection has no driver connection")
        row = await _fetch_one(driver, "PRAGMA wal_checkpoint(PASSIVE)")

    busy, wal_frames, checkpointed_frames = row if row is not None else (1, -1, -1)
    return WalCheckpointResult(
        busy=bool(busy),
        wal_frames=int(wal_frames),
        checkpointed_frames=int(checkpointed_frames),
        wal_size_bytes=wal_size_bytes(engine),
    )
