"""Maintenance of the station database file (SQLite, ADR-0037).

**WAL checkpoint.**  Every commit is appended to ``silvasonic.db-wal``.  A
checkpoint copies those pages into the database file.  SQLite does that on
its own once the WAL holds about a thousand pages, but only as far as the
oldest open read transaction allows, and it never shrinks the file: after
one long read the WAL stays as large as it grew.  :func:`checkpoint_wal`
is the regular checkpoint the Janitor runs.

It works in two steps so that no writer waits long:

1.  ``wal_checkpoint(PASSIVE)`` copies what it can and takes no lock a
    writer needs.  It never waits.
2.  ``wal_checkpoint(TRUNCATE)`` takes the write lock for the remainder,
    which step 1 left small, and cuts the file to zero bytes.  It has to
    wait for readers that still use the WAL, and writers queue behind it
    while it waits.  The connection's ``busy_timeout`` is therefore lowered
    to ``CHECKPOINT_BUSY_TIMEOUT_MS`` for this statement: a checkpoint that
    cannot finish in that time gives up and reports ``busy``.  The next one
    tries again.

A checkpoint must run outside a transaction, and every transaction of the
engine starts with ``BEGIN IMMEDIATE``.  The statements therefore go to the
driver connection directly.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from silvasonic.core.database.session import BUSY_TIMEOUT_MS, _get_engine
from sqlalchemy.ext.asyncio import AsyncEngine

#: How long (ms) the truncating checkpoint waits for the write lock and for
#: readers.  Writers queue behind it for at most about this long, far below
#: their own ``busy_timeout``.
CHECKPOINT_BUSY_TIMEOUT_MS = 250


@dataclass(frozen=True)
class WalCheckpointResult:
    """Outcome of one :func:`checkpoint_wal` call.

    Attributes:
        busy: The truncating checkpoint gave up: a reader still used the
            WAL or a writer held the lock.  What the passive step could
            copy is in the database file all the same.
        wal_frames: Pages left in the WAL (``0`` once it is truncated).
        checkpointed_frames: Pages of the WAL that are in the database file.
        wal_size_bytes: Size of the ``-wal`` file after the call.
    """

    busy: bool
    wal_frames: int
    checkpointed_frames: int
    wal_size_bytes: int

    @property
    def truncated(self) -> bool:
        """Whether the WAL file was cut to zero bytes."""
        return not self.busy and self.wal_size_bytes == 0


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


async def checkpoint_wal(
    engine: AsyncEngine | None = None,
    *,
    busy_timeout_ms: int = CHECKPOINT_BUSY_TIMEOUT_MS,
) -> WalCheckpointResult:
    """Checkpoint the WAL and truncate it, without holding up writers.

    Args:
        engine: The engine to checkpoint; the station engine by default.
        busy_timeout_ms: How long the truncating step may wait for the
            write lock and for readers.

    Returns:
        What the checkpoint achieved.  ``busy`` is a normal outcome, not an
        error: something else used the database, and the next call retries.
    """
    engine = engine if engine is not None else _get_engine()
    async with engine.connect() as connection:
        raw = await connection.get_raw_connection()
        driver = raw.driver_connection
        if driver is None:  # pragma: no cover — a checked-out connection has one
            raise RuntimeError("database connection has no driver connection")

        await _fetch_one(driver, "PRAGMA wal_checkpoint(PASSIVE)")
        await _fetch_one(driver, f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        try:
            row = await _fetch_one(driver, "PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            # The connection goes back to the pool: restore what every
            # other user of it relies on.
            await _fetch_one(driver, f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")

    busy, wal_frames, checkpointed_frames = row if row is not None else (1, -1, -1)
    return WalCheckpointResult(
        busy=bool(busy),
        wal_frames=int(wal_frames),
        checkpointed_frames=int(checkpointed_frames),
        wal_size_bytes=wal_size_bytes(engine),
    )
