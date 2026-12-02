"""The Processor keeps up with recording on a full disk (bug hunt P-01).

A large synthetic workspace and a matching database stand for a station
that has recorded for weeks:

- an idle Indexer cycle costs a ``stat`` per directory, no listing of the
  files and no query, however many segments the disk retains
- a new segment costs one listing and one existence query
"""

from __future__ import annotations

import os
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.database.types import to_epoch_us
from silvasonic.processor import indexer
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

pytestmark = [pytest.mark.integration]

#: Segments on disk: two streams each, about 3.5 days of one microphone.
SEGMENTS = 30_000
WORKSPACE = "ultramic-384-evo-034f"
START = datetime(2026, 11, 1, tzinfo=UTC)
#: Long enough ago that the Indexer trusts a listing taken now.
OLD_NS = 1_700_000_000_000_000_000


def _name(seq: int) -> str:
    started = START + timedelta(seconds=10 * seq)
    return f"{started.strftime('%Y-%m-%dT%H-%M-%SZ')}_10s_1a2b3c4d_{seq:08d}.wav"


def _seed_station(recordings_dir: Path, station_db: Path, segments: int) -> None:
    """Create ``segments`` dual-stream segments on disk and their rows in the database."""
    data = recordings_dir / WORKSPACE / "data"
    for stream in ("raw", "processed"):
        (data / stream).mkdir(parents=True)
    names = [_name(seq) for seq in range(segments)]
    for stream in ("raw", "processed"):
        directory = data / stream
        for name in names:
            (directory / name).touch()
        os.utime(directory, ns=(OLD_NS, OLD_NS))

    microphone_id = uuid.uuid4().hex
    con = sqlite3.connect(station_db, timeout=5)
    try:
        with con:
            con.execute(
                "INSERT INTO microphones (id, hardware_id, name, serial_number, model, "
                "hardware, workspace_name) VALUES (?, 'hw-p01', 'm', 'sn-p01', 'm', '{}', ?)",
                (microphone_id, WORKSPACE),
            )
            con.executemany(
                "INSERT INTO recordings (id, started_at, microphone_id, raw_path, "
                "processed_path, duration_s, sample_rate_hz, raw_size_bytes, "
                "processed_size_bytes) VALUES (?, ?, ?, ?, ?, 10.0, 384000, 7680044, 960044)",
                [
                    (
                        uuid.uuid4().hex,
                        to_epoch_us(START + timedelta(seconds=10 * seq)),
                        microphone_id,
                        f"{WORKSPACE}/data/raw/{name}",
                        f"{WORKSPACE}/data/processed/{name}",
                    )
                    for seq, name in enumerate(names)
                ],
            )
    finally:
        con.close()


@pytest.fixture
async def engine(station_db: Path) -> AsyncIterator[AsyncEngine]:
    """Provide an engine on the shared station database (creates the schema)."""
    engine = create_station_engine(station_db)
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))
    yield engine
    await engine.dispose()


class _Statements:
    """Count the SQL statements an engine sends."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.count = 0
        event.listen(engine.sync_engine, "before_cursor_execute", self._seen)

    def _seen(self, *_: Any) -> None:
        self.count += 1


class TestIndexerOnAFullDisk:
    """An Indexer cycle costs what is new, not what the disk retains."""

    async def test_idle_cycle_lists_nothing_and_queries_nothing(
        self,
        engine: AsyncEngine,
        station_db: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """With 30,000 segments on disk an idle cycle stays far below a second."""
        _seed_station(tmp_path, station_db, SEGMENTS)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        state = indexer.IndexerState()

        # The first cycle after a start meets every file once
        async with factory() as session:
            first = await indexer.index_recordings(session, tmp_path, state=state)
        assert (first.new, first.skipped, first.errors) == (0, SEGMENTS, 0)

        statements = _Statements(engine)
        listings = state.listings
        listed: list[str] = []
        real_listdir = os.listdir
        monkeypatch.setattr(
            indexer.os, "listdir", lambda path: listed.append(str(path)) or real_listdir(path)
        )
        started = time.perf_counter()
        async with factory() as session:
            idle = await indexer.index_recordings(session, tmp_path, state=state)
        elapsed = time.perf_counter() - started

        assert (idle.new, idle.skipped, idle.errors) == (0, 0, 0)
        assert listed == []
        assert state.listings == listings
        assert statements.count == 0
        # Before the fix this cycle globbed and sorted all 60,000 files.
        assert elapsed < 0.25, f"idle cycle took {elapsed:.3f} s"

    async def test_new_segment_costs_one_listing_and_one_lookup(
        self, engine: AsyncEngine, station_db: Path, tmp_path: Path
    ) -> None:
        """A promoted segment is found by listing its directory once."""
        _seed_station(tmp_path, station_db, SEGMENTS)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        state = indexer.IndexerState()
        async with factory() as session:
            await indexer.index_recordings(session, tmp_path, state=state)

        name = _name(SEGMENTS)
        processed = tmp_path / WORKSPACE / "data" / "processed"
        _write_wav(processed / name)
        _write_wav(tmp_path / WORKSPACE / "data" / "raw" / name)
        listings = state.listings
        statements = _Statements(engine)
        async with factory() as session:
            result = await indexer.index_recordings(session, tmp_path, state=state)

        assert (result.new, result.skipped, result.errors) == (1, 0, 0)
        assert state.listings == listings + 2  # both stream directories changed
        # existence check, microphone lookup, insert, and their transactions
        assert statements.count <= 8
        async with factory() as session:
            rows = await session.execute(text("SELECT COUNT(*) FROM recordings"))
            assert rows.scalar() == SEGMENTS + 1


def _write_wav(path: Path) -> None:
    """Write one second of silence as a 48 kHz mono WAV."""
    import wave

    with wave.open(str(path), "w") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(48000)
        wav.writeframes(b"\x00\x00" * 48000)
