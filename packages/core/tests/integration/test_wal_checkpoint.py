"""Integration tests for the WAL checkpoint (ADR-0037).

Each test runs against its own database file, so its ``-wal`` file is
written by nobody else.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from silvasonic.core.database.maintenance import (
    CHECKPOINT_BUSY_TIMEOUT_MS,
    checkpoint_wal,
    wal_size_bytes,
)
from silvasonic.core.database.session import BUSY_TIMEOUT_MS, create_station_engine
from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = [pytest.mark.integration]

#: A row large enough that a few hundred of them fill many WAL pages.
PAYLOAD = "x" * 2_000


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    """Provide an engine on a fresh database file with a scratch table."""
    engine = create_station_engine(tmp_path / "checkpoint.db")
    async with engine.begin() as conn:
        await conn.exec_driver_sql(
            "CREATE TABLE scratch (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)"
        )
    yield engine
    await engine.dispose()


async def _write(engine: AsyncEngine, rows: int) -> None:
    """Insert ``rows`` rows, each in its own short transaction."""
    for _ in range(rows):
        async with engine.begin() as conn:
            await conn.exec_driver_sql("INSERT INTO scratch (payload) VALUES (?)", (PAYLOAD,))


async def _count(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        return int((await conn.exec_driver_sql("SELECT count(*) FROM scratch")).scalar_one())


def _open_reader(engine: AsyncEngine) -> sqlite3.Connection:
    """Open a read transaction that pins the WAL, as a long dashboard query would."""
    reader = sqlite3.connect(str(engine.url.database), isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM scratch").fetchone()
    return reader


class TestCheckpointWal:
    """checkpoint_wal() against a real database file."""

    async def test_checkpoint_truncates_the_wal(self, engine: AsyncEngine) -> None:
        """Writes fill the WAL; the checkpoint moves them over and empties the file."""
        await _write(engine, 50)
        assert wal_size_bytes(engine) > 0

        result = await checkpoint_wal(engine)

        assert result.busy is False
        assert result.truncated is True
        assert result.wal_size_bytes == 0
        assert wal_size_bytes(engine) == 0
        assert await _count(engine) == 50

    async def test_wal_stops_growing_with_regular_checkpoints(self, engine: AsyncEngine) -> None:
        """Checkpointed after every round, the WAL never exceeds one round of writes."""
        sizes_before_checkpoint: list[int] = []
        for _ in range(5):
            await _write(engine, 40)
            sizes_before_checkpoint.append(wal_size_bytes(engine))
            result = await checkpoint_wal(engine)
            assert result.truncated is True

        assert min(sizes_before_checkpoint) > 0
        assert max(sizes_before_checkpoint) <= sizes_before_checkpoint[0] * 1.5
        assert wal_size_bytes(engine) == 0
        assert await _count(engine) == 200

    async def test_wal_grows_while_a_reader_pins_it_then_is_truncated(
        self, engine: AsyncEngine
    ) -> None:
        """A long read keeps the WAL growing; the checkpoint after it truncates it."""
        await _write(engine, 5)
        reader = _open_reader(engine)
        try:
            await _write(engine, 40)
            size_one_round = wal_size_bytes(engine)
            blocked = await checkpoint_wal(engine)
            await _write(engine, 40)
            size_two_rounds = wal_size_bytes(engine)
        finally:
            reader.close()

        assert blocked.busy is True
        assert blocked.truncated is False
        assert size_two_rounds > size_one_round > 0

        result = await checkpoint_wal(engine)

        assert result.truncated is True
        assert wal_size_bytes(engine) == 0
        assert await _count(engine) == 85

    async def test_blocked_checkpoint_gives_up_quickly(self, engine: AsyncEngine) -> None:
        """With a reader in the way the checkpoint returns far below busy_timeout."""
        await _write(engine, 20)
        reader = _open_reader(engine)
        try:
            await _write(engine, 20)
            started = time.monotonic()
            result = await checkpoint_wal(engine)
            elapsed_s = time.monotonic() - started
        finally:
            reader.close()

        assert result.busy is True
        assert elapsed_s < (BUSY_TIMEOUT_MS / 1000) / 2
        assert elapsed_s < 4 * CHECKPOINT_BUSY_TIMEOUT_MS / 1000 + 1.0

    async def test_writer_is_not_held_up_by_a_blocked_checkpoint(self, engine: AsyncEngine) -> None:
        """A write that arrives during a blocked checkpoint commits without an error."""
        await _write(engine, 20)
        writer = create_station_engine(str(engine.url.database))
        reader = _open_reader(engine)

        async def _timed_write() -> float:
            started = time.monotonic()
            await _write(writer, 1)
            return time.monotonic() - started

        try:
            await _write(engine, 20)
            result, waited_s = await asyncio.gather(checkpoint_wal(engine), _timed_write())
        finally:
            reader.close()
            await writer.dispose()

        assert result.busy is True
        assert waited_s < (BUSY_TIMEOUT_MS / 1000) / 2
        assert await _count(engine) == 41

    async def test_connection_keeps_the_station_busy_timeout(self, engine: AsyncEngine) -> None:
        """The short timeout of the checkpoint does not stay on the pooled connection."""
        await _write(engine, 5)
        await checkpoint_wal(engine, busy_timeout_ms=50)

        async with engine.connect() as conn:
            timeout_ms = (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar_one()

        assert timeout_ms == BUSY_TIMEOUT_MS

    async def test_checkpoint_of_an_idle_database_is_harmless(self, engine: AsyncEngine) -> None:
        """Nothing to do → not busy, and a second call right after is fine too."""
        first = await checkpoint_wal(engine)
        second = await checkpoint_wal(engine)

        assert first.busy is False
        assert second.busy is False
        assert second.wal_size_bytes == 0
