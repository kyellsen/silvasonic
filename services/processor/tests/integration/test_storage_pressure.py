"""The Processor keeps up with recording on a full disk (bug hunt P-01).

A large synthetic workspace and a matching database stand for a station
that has recorded for weeks:

- an idle Indexer cycle costs a ``stat`` per directory, no listing of the
  files and no query, however many segments the disk retains
- a new segment costs one listing and one existence query
- one Janitor cycle under pressure frees far more than an ultrasonic
  microphone records in the same time (6 segments per minute and stream),
  in short batches, and Defensive still deletes only what was uploaded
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
from unittest.mock import patch

import pytest
from silvasonic.core.database.schema import ensure_schema
from silvasonic.core.database.session import apply_station_pragmas, create_station_engine
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas.settings import StorageSettings
from silvasonic.processor import indexer, janitor
from silvasonic.processor.janitor import RetentionMode, run_cleanup
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

pytestmark = [pytest.mark.integration]

#: Segments on disk: two streams each, about 3.5 days of one microphone.
SEGMENTS = 30_000
WORKSPACE = "ultramic-384-evo-034f"
START = datetime(2026, 11, 1, tzinfo=UTC)
#: Long enough ago that the Indexer trusts a listing taken now.
OLD_NS = 1_700_000_000_000_000_000
#: One 10-s segment of an ultrasonic microphone: 384 kHz raw, 48 kHz processed.
RAW_BYTES = 7_680_044
PROCESSED_BYTES = 960_044
SEGMENT_BYTES = RAW_BYTES + PROCESSED_BYTES
#: An ultrasonic microphone records 6 segments per minute and stream.
SEGMENTS_PER_MINUTE = 6


def _name(seq: int) -> str:
    started = START + timedelta(seconds=10 * seq)
    return f"{started.strftime('%Y-%m-%dT%H-%M-%SZ')}_10s_1a2b3c4d_{seq:08d}.wav"


def _create_empty_files(directory: Path, names: list[str]) -> None:
    """Create empty files in ``directory`` via ``dir_fd`` (avoids per-file path lookups/utime)."""
    flags = os.O_CREAT | os.O_WRONLY
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        for name in names:
            os.close(os.open(name, flags, 0o666, dir_fd=dir_fd))
    finally:
        os.close(dir_fd)


def _seed_station(
    recordings_dir: Path, station_db: Path, segments: int, *, uploaded: int = 0
) -> None:
    """Create ``segments`` dual-stream segments on disk and their rows in the database.

    The oldest ``uploaded`` of them are marked as uploaded.
    """
    data = recordings_dir / WORKSPACE / "data"
    for stream in ("raw", "processed"):
        (data / stream).mkdir(parents=True)
    names = [_name(seq) for seq in range(segments)]
    for stream in ("raw", "processed"):
        directory = data / stream
        _create_empty_files(directory, names)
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
                "processed_size_bytes, uploaded_at) "
                "VALUES (?, ?, ?, ?, ?, 10.0, 384000, ?, ?, ?)",
                [
                    (
                        uuid.uuid4().hex,
                        to_epoch_us(START + timedelta(seconds=10 * seq)),
                        microphone_id,
                        f"{WORKSPACE}/data/raw/{name}",
                        f"{WORKSPACE}/data/processed/{name}",
                        RAW_BYTES,
                        PROCESSED_BYTES,
                        to_epoch_us(START) if seq < uploaded else None,
                    )
                    for seq, name in enumerate(names)
                ],
            )
    finally:
        con.close()


def _init_station_db_sync(db_path: Path) -> None:
    """Create the station SQLite schema synchronously (for class-scoped fixtures)."""
    con = sqlite3.connect(db_path, timeout=5)
    try:
        con.isolation_level = None
        cursor = con.cursor()
        try:
            apply_station_pragmas(cursor, foreign_keys=False)
            ensure_schema(con)
            cursor.execute("PRAGMA foreign_keys = ON")
        finally:
            cursor.close()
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


@pytest.fixture(scope="class")
def full_disk_30k(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Seed one 30,000-segment workspace and private SQLite DB shared across cases."""
    root = tmp_path_factory.mktemp("full-disk-30k")
    recordings_dir = root / "recordings"
    db_path = root / "silvasonic.db"
    _init_station_db_sync(db_path)
    _seed_station(recordings_dir, db_path, SEGMENTS)
    return recordings_dir, db_path


@pytest.fixture
async def full_disk_engine(
    full_disk_30k: tuple[Path, Path],
) -> AsyncIterator[AsyncEngine]:
    """Provide a function-scoped AsyncEngine bound to the shared 30k-segment DB."""
    _, db_path = full_disk_30k
    eng = create_station_engine(db_path)
    async with eng.connect() as connection:
        await connection.execute(text("SELECT 1"))
    yield eng
    await eng.dispose()


class TestIndexerOnAFullDisk:
    """An Indexer cycle costs what is new, not what the disk retains."""

    async def test_idle_cycle_lists_nothing_and_queries_nothing(
        self,
        full_disk_30k: tuple[Path, Path],
        full_disk_engine: AsyncEngine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """With 30,000 segments on disk an idle cycle lists nothing and asks nothing."""
        recordings_dir, _ = full_disk_30k
        factory = async_sessionmaker(full_disk_engine, expire_on_commit=False)
        statements = _Statements(full_disk_engine)
        listed: list[str] = []
        real_listdir = os.listdir
        monkeypatch.setattr(
            indexer.os, "listdir", lambda path: listed.append(str(path)) or real_listdir(path)
        )

        fastest = float("inf")
        for _ in range(3):
            # The first cycle after a start meets every file once; the one after it is measured
            state = indexer.IndexerState()
            async with factory() as session:
                first = await indexer.index_recordings(session, recordings_dir, state=state)
            assert (first.new, first.skipped, first.errors) == (0, SEGMENTS, 0)

            statements.count = 0
            listed.clear()
            listings = state.listings
            started = time.perf_counter()
            async with factory() as session:
                idle = await indexer.index_recordings(session, recordings_dir, state=state)
            elapsed = time.perf_counter() - started

            assert (idle.new, idle.skipped, idle.errors) == (0, 0, 0)
            assert listed == []
            assert state.listings == listings
            assert statements.count == 0
            fastest = min(fastest, elapsed)
            if elapsed < 1.0:
                break

        # Before the fix this cycle globbed and sorted all 60,000 files in the
        # event loop: 1.2 s on an idle laptop.  The bound is loose for busy hosts.
        assert fastest < 1.0, f"idle cycle took {fastest:.3f} s (fastest of 3)"

    async def test_new_segment_costs_one_listing_and_one_lookup(
        self,
        full_disk_30k: tuple[Path, Path],
        full_disk_engine: AsyncEngine,
    ) -> None:
        """A promoted segment is found by listing its directory once."""
        recordings_dir, _ = full_disk_30k
        factory = async_sessionmaker(full_disk_engine, expire_on_commit=False)
        state = indexer.IndexerState()
        async with factory() as session:
            await indexer.index_recordings(session, recordings_dir, state=state)

        name = _name(SEGMENTS)
        processed_dir = recordings_dir / WORKSPACE / "data" / "processed"
        raw_dir = recordings_dir / WORKSPACE / "data" / "raw"
        processed_file = processed_dir / name
        raw_file = raw_dir / name
        try:
            _write_wav(processed_file)
            _write_wav(raw_file)
            listings = state.listings
            statements = _Statements(full_disk_engine)
            async with factory() as session:
                result = await indexer.index_recordings(session, recordings_dir, state=state)

            assert (result.new, result.skipped, result.errors) == (1, 0, 0)
            assert state.listings == listings + 2  # both stream directories changed
            # existence check, microphone lookup, insert, and their transactions
            assert statements.count <= 8
            async with factory() as session:
                rows = await session.execute(text("SELECT COUNT(*) FROM recordings"))
                assert rows.scalar() == SEGMENTS + 1
        finally:
            processed_file.unlink(missing_ok=True)
            raw_file.unlink(missing_ok=True)
            os.utime(processed_dir, ns=(OLD_NS, OLD_NS))
            os.utime(raw_dir, ns=(OLD_NS, OLD_NS))
            async with full_disk_engine.begin() as connection:
                await connection.execute(
                    text("DELETE FROM recordings WHERE raw_path = :raw_path"),
                    {"raw_path": f"{WORKSPACE}/data/raw/{name}"},
                )


class _FakeDisk:
    """A disk whose usage is what the live segments of the workspace take.

    Real usage on the test host says nothing, and btrfs frees blocks late,
    so the Janitor measures this one.  ``total`` puts the start at ``start_percent``.
    """

    def __init__(self, recordings_dir: Path, segments: int, start_percent: float) -> None:
        self.raw_dir = recordings_dir / WORKSPACE / "data" / "raw"
        self.total = int(segments * SEGMENT_BYTES * 100 / start_percent)

    def percent(self) -> float:
        return len(os.listdir(self.raw_dir)) * SEGMENT_BYTES * 100 / self.total

    async def usage(self, _path: Path) -> float:
        return self.percent()

    async def writable_bytes(self, _path: Path) -> int:
        return self.total


async def _set_cloud_sync(engine: AsyncEngine, *, enabled: bool) -> None:
    """Switch the upload on (with a target, as the Janitor requires) or off."""
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO modules (id, enabled) VALUES ('cloud_sync', :on) "
                "ON CONFLICT (id) DO UPDATE SET enabled = :on"
            ),
            {"on": enabled},
        )
        await connection.execute(
            text(
                "INSERT INTO settings (section, value) "
                "VALUES ('sync', json_object('remote_type', 'sftp')) "
                "ON CONFLICT (section) "
                "DO UPDATE SET value = json_set(value, '$.remote_type', 'sftp')"
            )
        )


class TestJanitorUnderPressure:
    """One cycle frees space faster than recording fills it, in short batches."""

    SEGMENTS = 6_000

    async def _cycle(
        self, engine: AsyncEngine, recordings_dir: Path, disk: _FakeDisk
    ) -> tuple[janitor.JanitorResult, float]:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        settings = StorageSettings()
        started = time.perf_counter()
        with (
            patch.object(janitor, "get_disk_usage", disk.usage),
            patch.object(janitor, "get_disk_writable", disk.writable_bytes),
        ):
            async with factory() as session:
                result = await run_cleanup(session, recordings_dir, settings)
        return result, time.perf_counter() - started

    async def test_panic_cycle_frees_far_more_than_a_microphone_records(
        self, engine: AsyncEngine, station_db: Path, tmp_path: Path
    ) -> None:
        """At 95 % one cycle deletes until the disk is below the Defensive threshold.

        Before the fix a cycle deleted ``cleanup_batch_files`` (50) recordings
        and came every few minutes on a full disk.
        """
        _seed_station(tmp_path, station_db, self.SEGMENTS)
        await _set_cloud_sync(engine, enabled=False)
        disk = _FakeDisk(tmp_path, self.SEGMENTS, start_percent=95.0)

        result, elapsed = await self._cycle(engine, tmp_path, disk)

        assert result.mode == RetentionMode.PANIC
        assert result.error is None
        assert disk.percent() < StorageSettings().critical_percent
        # 95 % → below 80 % is about 950 of 6,000 segments
        assert result.recordings_deleted >= 900
        assert result.batches >= result.recordings_deleted // StorageSettings().cleanup_batch_files
        # One cleanup interval (60 s) of an ultrasonic microphone is 6 segments;
        # in the cycle's own time it is far less.
        recorded = SEGMENTS_PER_MINUTE * max(elapsed, 60.0) / 60.0
        assert result.recordings_deleted > 100 * recorded
        assert elapsed < janitor.CYCLE_TIME_BUDGET_S

    async def test_defensive_with_cloud_sync_deletes_only_uploads(
        self, engine: AsyncEngine, station_db: Path, tmp_path: Path
    ) -> None:
        """Under pressure Defensive still keeps every recording not yet uploaded."""
        _seed_station(tmp_path, station_db, self.SEGMENTS, uploaded=300)
        await _set_cloud_sync(engine, enabled=True)
        disk = _FakeDisk(tmp_path, self.SEGMENTS, start_percent=85.0)

        result, _ = await self._cycle(engine, tmp_path, disk)

        assert result.mode == RetentionMode.DEFENSIVE
        assert result.recordings_deleted == 300
        async with engine.connect() as connection:
            rows = await connection.execute(
                text(
                    "SELECT COUNT(*) FROM recordings "
                    "WHERE deleted_at IS NOT NULL AND uploaded_at IS NULL"
                )
            )
            assert rows.scalar() == 0
        assert len(os.listdir(disk.raw_dir)) == self.SEGMENTS - 300

    async def test_housekeeping_deletes_one_batch(
        self, engine: AsyncEngine, station_db: Path, tmp_path: Path
    ) -> None:
        """Housekeeping stays gentle: ``cleanup_batch_files`` recordings per cycle."""
        _seed_station(tmp_path, station_db, 500)
        await _set_cloud_sync(engine, enabled=False)
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO modules (id, enabled) VALUES ('birdnet', 0) ON CONFLICT DO NOTHING"
                )
            )
        disk = _FakeDisk(tmp_path, 500, start_percent=75.0)

        result, _ = await self._cycle(engine, tmp_path, disk)

        assert result.mode == RetentionMode.HOUSEKEEPING
        assert result.recordings_deleted == StorageSettings().cleanup_batch_files


def _write_wav(path: Path) -> None:
    """Write one second of silence as a 48 kHz mono WAV."""
    import wave

    with wave.open(str(path), "w") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(48000)
        wav.writeframes(b"\x00\x00" * 48000)
