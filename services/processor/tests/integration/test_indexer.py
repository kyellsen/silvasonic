"""Integration tests for the Indexer module.

Tests WAV indexing against a real PostgreSQL database
(Testcontainer). Creates synthetic WAV files, runs the Indexer, and
verifies ``recordings`` rows in the database.
"""

from __future__ import annotations

import json
import wave
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import structlog.testing
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.session import (
    _get_engine,
    _get_session_factory,
    create_station_engine,
)
from silvasonic.processor import indexer
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


def _create_wav(
    path: Path, *, duration_s: float = 1.0, sample_rate_hz: int = 48000, channels: int = 1
) -> None:
    """Create a minimal valid WAV file for testing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_s * sample_rate_hz)
    with wave.open(str(path), "w") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(b"\x00\x00" * channels * n_frames)


def _setup_workspace(base: Path, workspace: str = "mic-01", count: int = 2) -> list[Path]:
    """Create a mock workspace with WAV files and returns created paths."""
    created = []
    for i in range(count):
        for stream in ("processed", "raw"):
            d = base / workspace / "data" / stream
            d.mkdir(parents=True, exist_ok=True)
            wav = d / f"2026-01-01T0{i}-00-00Z_10s_1a2b3c4d_0000{i:04d}.wav"
            _create_wav(wav, duration_s=10.0)
            if stream == "processed":
                created.append(wav)
    return created


async def _seed_microphone(
    session: AsyncSession, hardware_id: str = "mic-01", *, workspace_name: str | None = None
) -> None:
    """Insert a test microphone into the microphones table.

    Args:
        session: Active async DB session.
        hardware_id: Stable Device ID of the microphone.
        workspace_name: Workspace directory name. Defaults to ``hardware_id``
            for simple test fixtures where dir name == hardware_id.
    """
    ws = workspace_name if workspace_name is not None else hardware_id
    await session.execute(
        text("""
            INSERT INTO microphones (hardware_id, name, serial_number, model, hardware,
                                     workspace_name)
            VALUES (:hw, 'TestMic', :sn, 'TestMic', '{}', :ws)
            ON CONFLICT (hardware_id) DO NOTHING
        """),
        {"hw": hardware_id, "sn": f"SN-{hardware_id}", "ws": ws},
    )
    await session.commit()


_HARDWARE_IDS_SQL = """
    SELECT m.hardware_id FROM recordings r
    JOIN microphones m ON m.id = r.microphone_id
    ORDER BY m.hardware_id
"""


@pytest.mark.integration
class TestIndexerIntegration:
    """Verify Indexer integration with real PostgreSQL."""

    @pytest.fixture(autouse=True)
    def setup_env(self, monkeypatch: pytest.MonkeyPatch, station_db: Path) -> None:
        """Inject testcontainer DB credentials into environment."""
        _get_engine.cache_clear()
        _get_session_factory.cache_clear()
        monkeypatch.setenv("SILVASONIC_DB_PATH", str(station_db))

    async def test_new_wav_indexed(self, station_db: Path, tmp_path: Path) -> None:
        """Synthetic WAVs in workspace → Indexer picks up → verify recordings rows."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async with factory() as session:
            await _seed_microphone(session, "mic-01")

        _setup_workspace(tmp_path, "mic-01", count=2)

        async with factory() as session:
            result = await indexer.index_recordings(session, tmp_path)

        assert result.new == 2
        assert result.skipped == 0
        assert result.errors == 0

        # Verify rows in DB
        async with factory() as session:
            rows = await session.execute(text("SELECT COUNT(*) FROM recordings"))
            count = rows.scalar()
            assert count == 2

        await engine.dispose()

    async def test_idempotent_reindex(self, station_db: Path, tmp_path: Path) -> None:
        """Running Indexer twice on same files → no duplicate rows."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async with factory() as session:
            await _seed_microphone(session, "mic-01")

        _setup_workspace(tmp_path, "mic-01", count=1)

        # First run
        async with factory() as session:
            r1 = await indexer.index_recordings(session, tmp_path)
        assert r1.new == 1

        # Second run — same files
        async with factory() as session:
            r2 = await indexer.index_recordings(session, tmp_path)
        assert r2.new == 0
        assert r2.skipped == 1

        # Verify only 1 row
        async with factory() as session:
            rows = await session.execute(text("SELECT COUNT(*) FROM recordings"))
            assert rows.scalar() == 1

        await engine.dispose()

    async def test_raw_only_reindex_and_path_indexes(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """Raw-only files are found again by raw_path; lookups use the path indexes."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async with factory() as session:
            await _seed_microphone(session, "rode-01")

        _create_wav(
            tmp_path / "rode-01" / "data" / "raw" / "2026-01-01T05-00-00Z_10s_1a2b3c4d_00000000.wav"
        )

        async with factory() as session:
            r1 = await indexer.index_recordings(session, tmp_path)
        async with factory() as session:
            r2 = await indexer.index_recordings(session, tmp_path)

        assert (r1.new, r2.new, r2.skipped) == (1, 0, 1)

        async with factory() as session:
            rows = await session.execute(
                text(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'index' AND tbl_name = 'recordings'"
                )
            )
            names = {row[0] for row in rows}
        assert {"ix_recordings_raw_path", "ix_recordings_processed_path"} <= names

        await engine.dispose()

    async def test_unsynced_marker_is_stored(self, station_db: Path, tmp_path: Path) -> None:
        """A segment named before NTP sync is not clock_synced; a plain one is."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async with factory() as session:
            await _seed_microphone(session, "rode-01")

        raw_dir = tmp_path / "rode-01" / "data" / "raw"
        _create_wav(raw_dir / "2026-01-01T05-00-00Z_10s_1a2b3c4d_00000000_unsynced.wav")
        _create_wav(raw_dir / "2026-01-01T05-00-10Z_10s_1a2b3c4d_00000001.wav")

        async with factory() as session:
            result = await indexer.index_recordings(session, tmp_path)
        assert result.new == 2

        async with factory() as session:
            rows = await session.execute(
                text("SELECT started_at, clock_synced FROM recordings ORDER BY started_at")
            )
            flags = [row[1] for row in rows]
        assert flags == [False, True]

        await engine.dispose()

    async def test_multiple_microphones_indexed(self, station_db: Path, tmp_path: Path) -> None:
        """Files from two workspace directories → correct microphone_id per row."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async with factory() as session:
            await _seed_microphone(session, "mic-01")
            await _seed_microphone(session, "mic-02")

        _setup_workspace(tmp_path, "mic-01", count=1)
        _setup_workspace(tmp_path, "mic-02", count=1)

        async with factory() as session:
            result = await indexer.index_recordings(session, tmp_path)

        assert result.new == 2

        # Verify microphone_ids resolve to the right microphones
        async with factory() as session:
            rows = await session.execute(text(_HARDWARE_IDS_SQL))
            hardware_ids = [r[0] for r in rows.fetchall()]
            assert hardware_ids == ["mic-01", "mic-02"]

        await engine.dispose()

    async def test_unregistered_microphone_skipped_not_errored(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """Indexer skips files for unregistered microphones instead of FK error.

        This is the exact scenario from the production bug: WAV files exist on
        disk for a microphone that has not yet been enrolled by the Controller.
        With the microphone existence check, the Indexer must:
        1. Skip the file (count as skipped, not error).
        2. Never attempt the INSERT (no FK violation).
        3. Leave zero rows in the recordings table.
        """
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        # Setup: WAV exists but microphone "ghost-mic" is NOT in the microphones table
        _setup_workspace(tmp_path, "ghost-mic", count=1)

        async with factory() as session:
            result = await indexer.index_recordings(session, tmp_path)

        # Must count as skipped (transient timing issue), not error
        assert result.skipped == 1, f"Expected 1 skipped, got {result.skipped}"
        assert result.errors == 0, f"Expected 0 errors, got {result.errors}"
        assert result.new == 0

        # Session must still be usable (no aborted transaction)
        async with factory() as session:
            rows = await session.execute(text("SELECT COUNT(*) FROM recordings"))
            assert rows.scalar() == 0, "No recordings should exist"

        await engine.dispose()

    async def test_unregistered_microphone_does_not_block_valid_recordings(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """Unregistered microphone is skipped; valid microphone recordings still indexed.

        Simulates a mixed workspace where one microphone directory has no matching
        DB entry (skipped) and another does. The Indexer must:
        1. Skip the unregistered microphone's file.
        2. Successfully INSERT the recording for the known microphone.
        3. Report correct skipped and new counts.
        """
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        # Seed only "good-mic", NOT "bad-mic"
        async with factory() as session:
            await _seed_microphone(session, "good-mic")

        # Create WAV files for both microphones
        _setup_workspace(tmp_path, "bad-mic", count=1)
        _setup_workspace(tmp_path, "good-mic", count=1)

        async with factory() as session:
            result = await indexer.index_recordings(session, tmp_path)

        assert result.skipped == 1, f"Expected 1 skipped (bad-mic), got {result.skipped}"
        assert result.new == 1, f"Expected 1 new (good-mic), got {result.new}"
        assert result.errors == 0, f"Expected 0 errors, got {result.errors}"

        # Verify only the valid recording is in the DB
        async with factory() as session:
            rows = await session.execute(text("SELECT COUNT(*) FROM recordings"))
            count = rows.scalar()
            assert count == 1, f"Expected 1 recording, got {count}"

            hw_row = await session.execute(text(_HARDWARE_IDS_SQL))
            hardware_id = hw_row.scalar()
            assert hardware_id == "good-mic", f"Expected 'good-mic', got '{hardware_id}'"

        await engine.dispose()

    async def test_errored_files_prevents_reprocessing(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """Broken files are not retried, preventing log flood.

        Simulates the corrupt-WAV scenario: a corrupt WAV causes an error on the
        first indexing cycle. The state remembers the file as broken, so the
        next cycle skips it without any DB query.
        """
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        # Seed microphone so the lookup passes (we want to test corrupt WAV path)
        async with factory() as session:
            await _seed_microphone(session, "mic-01")

        # Create a corrupt WAV file
        corrupt_dir = tmp_path / "mic-01" / "data" / "raw"
        corrupt_dir.mkdir(parents=True, exist_ok=True)
        corrupt_wav = corrupt_dir / "2026-01-01T00-00-00Z_10s_1a2b3c4d_00000000.wav"
        corrupt_wav.write_bytes(b"NOT_A_WAV")

        # First call: corrupt WAV causes extract_metadata error
        state = indexer.IndexerState()
        async with factory() as session:
            r1 = await indexer.index_recordings(session, tmp_path, state=state)
        assert r1.errors == 1
        assert len(r1.error_details) == 1

        # Second call with the same state: the broken file is not retried
        async with factory() as session:
            r2 = await indexer.index_recordings(session, tmp_path, state=state)
        assert (r2.new, r2.skipped, r2.errors) == (0, 0, 0)

        await engine.dispose()

    async def test_native_sample_rate_from_raw_file(self, station_db: Path, tmp_path: Path) -> None:
        """sample_rate_hz and channels come from the raw file, not the indexed one.

        Dual stream: raw at 384 kHz stereo, processed at 48 kHz mono → 384000 / 2.
        Raw file missing: the processed file's values are the fallback.
        """
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async with factory() as session:
            await _seed_microphone(session, "ultra-01")

        ws = tmp_path / "ultra-01" / "data"
        both = "2026-01-01T05-00-00Z_1s_1a2b3c4d_00000000.wav"
        processed_only = "2026-01-01T05-00-01Z_1s_1a2b3c4d_00000001.wav"
        _create_wav(ws / "raw" / both, sample_rate_hz=384000, channels=2)
        _create_wav(ws / "processed" / both, sample_rate_hz=48000)
        _create_wav(ws / "processed" / processed_only, sample_rate_hz=48000)

        # The raw file of the second segment is overdue: no grace period left
        state = indexer.IndexerState(pair_grace_s=0)
        async with factory() as session:
            result = await indexer.index_recordings(session, tmp_path, state=state)
        assert result.new == 2

        async with factory() as session:
            rows = await session.execute(
                text(
                    "SELECT sample_rate_hz, channels, raw_size_bytes > 0 "
                    "FROM recordings ORDER BY started_at"
                )
            )
            values = [tuple(r) for r in rows.fetchall()]
        assert values == [(384000, 2, True), (48000, 1, False)]

        await engine.dispose()


_ROWS_SQL = """
    SELECT raw_path, processed_path, sample_rate_hz, channels, raw_size_bytes > 0,
           processed_size_bytes > 0
    FROM recordings
"""


@pytest.mark.integration
class TestOneRowPerSegment:
    """A segment is one row, whichever of its files is listed first (P-03)."""

    NAME = "2026-01-01T05-00-10Z_1s_1a2b3c4d_00000001.wav"
    RAW = f"ultra-01/data/raw/{NAME}"
    PROCESSED = f"ultra-01/data/processed/{NAME}"

    @pytest.fixture
    async def factory(self, station_db: Path, tmp_path: Path) -> Any:
        """A station with a dual-stream microphone that already has one segment."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            await _seed_microphone(session, "ultra-01")
        earlier = "2026-01-01T05-00-00Z_1s_1a2b3c4d_00000000.wav"
        _create_wav(tmp_path / "ultra-01/data/raw" / earlier, sample_rate_hz=384000)
        _create_wav(tmp_path / "ultra-01/data/processed" / earlier)
        yield factory
        await engine.dispose()

    async def _cycle(self, factory: Any, tmp_path: Path, state: indexer.IndexerState) -> Any:
        async with factory() as session:
            return await indexer.index_recordings(session, tmp_path, state=state)

    async def _rows(self, factory: Any) -> list[tuple[Any, ...]]:
        async with factory() as session:
            rows = await session.execute(text(_ROWS_SQL + " WHERE raw_path = :p"), {"p": self.RAW})
            return [tuple(row) for row in rows.fetchall()]

    @pytest.mark.parametrize("first", ["raw", "processed"])
    async def test_either_order_gives_one_complete_row(
        self, factory: Any, tmp_path: Path, first: str
    ) -> None:
        """The first file waits for its partner; the pair becomes one row."""
        state = indexer.IndexerState()
        await self._cycle(factory, tmp_path, state)
        rates = {"raw": 384000, "processed": 48000}
        second = "processed" if first == "raw" else "raw"

        _create_wav(tmp_path / "ultra-01/data" / first / self.NAME, sample_rate_hz=rates[first])
        waiting = await self._cycle(factory, tmp_path, state)
        _create_wav(tmp_path / "ultra-01/data" / second / self.NAME, sample_rate_hz=rates[second])
        paired = await self._cycle(factory, tmp_path, state)

        assert (waiting.new, waiting.waiting) == (0, 1)
        assert (paired.new, paired.waiting, paired.errors) == (1, 0, 0)
        assert await self._rows(factory) == [(self.RAW, self.PROCESSED, 384000, 1, True, True)]

    async def test_late_processed_file_completes_the_row(
        self, factory: Any, tmp_path: Path
    ) -> None:
        """A raw file registered alone after the grace period gets its processed file later."""
        state = indexer.IndexerState(pair_grace_s=0)
        _create_wav(tmp_path / "ultra-01/data/raw" / self.NAME, sample_rate_hz=384000)
        alone = await self._cycle(factory, tmp_path, state)
        _create_wav(tmp_path / "ultra-01/data/processed" / self.NAME)
        later = await self._cycle(factory, tmp_path, indexer.IndexerState(pair_grace_s=0))

        assert alone.new == 2  # the earlier segment and this one
        assert (later.new, later.completed) == (0, 1)
        assert await self._rows(factory) == [(self.RAW, self.PROCESSED, 384000, 1, True, True)]

    async def test_late_file_reopens_a_settled_row(self, factory: Any, tmp_path: Path) -> None:
        """A row settled with its raw file alone owes the late processed file (ADR-0040)."""
        state = indexer.IndexerState(pair_grace_s=0)
        _create_wav(tmp_path / "ultra-01/data/raw" / self.NAME, sample_rate_hz=384000)
        await self._cycle(factory, tmp_path, state)
        async with factory() as session:
            await session.execute(
                text("UPDATE recordings SET uploaded_at = 1 WHERE raw_path = :p"), {"p": self.RAW}
            )
            await session.commit()

        _create_wav(tmp_path / "ultra-01/data/processed" / self.NAME)
        await self._cycle(factory, tmp_path, indexer.IndexerState(pair_grace_s=0))

        async with factory() as session:
            row = await session.execute(
                text("SELECT uploaded_at FROM recordings WHERE raw_path = :p"), {"p": self.RAW}
            )
            assert row.scalar_one() is None

    async def test_late_raw_file_corrects_the_native_rate(
        self, factory: Any, tmp_path: Path
    ) -> None:
        """A processed file registered alone keeps no 48 kHz once its raw file arrives."""
        state = indexer.IndexerState(pair_grace_s=0)
        _create_wav(tmp_path / "ultra-01/data/processed" / self.NAME)
        await self._cycle(factory, tmp_path, state)
        assert await self._rows(factory) == [(self.RAW, self.PROCESSED, 48000, 1, False, True)]

        _create_wav(tmp_path / "ultra-01/data/raw" / self.NAME, sample_rate_hz=384000, channels=2)
        later = await self._cycle(factory, tmp_path, state)

        assert later.completed == 1
        assert await self._rows(factory) == [(self.RAW, self.PROCESSED, 384000, 2, True, True)]

    async def test_schema_refuses_a_second_row_for_a_segment(
        self, factory: Any, tmp_path: Path
    ) -> None:
        """``raw_path`` is unique: a second row for the same segment is refused."""
        from sqlalchemy.exc import IntegrityError

        await self._cycle(factory, tmp_path, indexer.IndexerState())
        insert = text(
            "INSERT INTO recordings (started_at, microphone_id, raw_path, duration_s, "
            "sample_rate_hz, raw_size_bytes) SELECT 0, microphone_id, raw_path, 1.0, 48000, 1 "
            "FROM recordings LIMIT 1"
        )
        async with factory() as session:
            with pytest.raises(IntegrityError):
                await session.execute(insert)


@pytest.mark.integration
class TestTransientDatabaseErrors:
    """A database error while indexing blocks no file until the next restart (P-05)."""

    @pytest.mark.parametrize("message", ["database is locked", "database or disk is full"])
    async def test_file_is_retried_in_the_next_cycle(
        self,
        station_db: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        message: str,
    ) -> None:
        """The insert fails once; the file is not broken and is registered next cycle."""
        import sqlite3

        from sqlalchemy.exc import OperationalError

        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            await _seed_microphone(session, "rode-01")
        _create_wav(tmp_path / "rode-01/data/raw/2026-01-01T05-00-00Z_10s_1a2b3c4d_00000000.wav")
        real_insert = indexer._insert
        calls = 0

        async def failing_once(*args: Any, **kwargs: Any) -> bool:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OperationalError("INSERT", {}, sqlite3.OperationalError(message))
            return await real_insert(*args, **kwargs)

        monkeypatch.setattr(indexer, "_insert", failing_once)
        state = indexer.IndexerState()
        async with factory() as session:
            first = await indexer.index_recordings(session, tmp_path, state=state)
        async with factory() as session:
            second = await indexer.index_recordings(session, tmp_path, state=state)

        assert (first.new, first.errors, first.database_error) == (0, 1, "OperationalError")
        assert first.error_details == []
        assert state.broken == set()
        assert (second.new, second.errors) == (1, 0)
        await engine.dispose()

    async def test_schema_refusal_blocks_no_file(
        self, station_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A database migrated mid-cycle is refused (ADR-0039): no file is marked broken.

        ``SchemaVersionError`` is a ``RuntimeError``, not a SQLAlchemy error;
        caught as a broken file it would keep the segment out until a restart.
        """
        from silvasonic.core.database.schema import SchemaVersionError

        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            await _seed_microphone(session, "rode-01")
        for second in ("00", "10"):
            _create_wav(
                tmp_path / f"rode-01/data/raw/2026-01-01T05-00-{second}Z_10s_1a2b3c4d_00000000.wav"
            )
        real_insert = indexer._insert
        calls = 0

        async def refused_once(*args: Any, **kwargs: Any) -> bool:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise SchemaVersionError(2, 1)
            return await real_insert(*args, **kwargs)

        monkeypatch.setattr(indexer, "_insert", refused_once)
        state = indexer.IndexerState()
        async with factory() as session:
            first = await indexer.index_recordings(session, tmp_path, state=state)
        async with factory() as session:
            second = await indexer.index_recordings(session, tmp_path, state=state)

        assert (first.new, first.errors, first.database_error) == (0, 1, "SchemaVersionError")
        assert first.error_details == []
        assert state.broken == set()
        assert (second.new, second.errors) == (2, 0)
        await engine.dispose()


@pytest.mark.integration
class TestSegmentJournalIntegration:
    """SQLite integration tests for S-1/B-7 segment journal ingestion (R1)."""

    @pytest.fixture(autouse=True)
    def setup_env(self, monkeypatch: pytest.MonkeyPatch, station_db: Path) -> None:
        _get_engine.cache_clear()
        _get_session_factory.cache_clear()
        monkeypatch.setenv("SILVASONIC_DB_PATH", str(station_db))

    @staticmethod
    def _write_journal_entry(
        journal_path: Path,
        *,
        stem: str,
        run_id: str,
        sequence: int,
        started_at: str,
        clock_synced: bool = True,
        frames_lost_before: int = 0,
        raw_rate: int = 384000,
        raw_frames: int = 3840000,
        raw_size_bytes: int = 3921024,
        include_processed: bool = True,
        proc_rate: int = 48000,
        proc_frames: int = 480000,
        proc_size_bytes: int = 412000,
    ) -> None:
        import json

        journal_path.parent.mkdir(parents=True, exist_ok=True)
        files: dict[str, Any] = {
            "raw": {
                "name": f"{stem}.flac",
                "sample_rate_hz": raw_rate,
                "channels": 1,
                "frames": raw_frames,
                "size_bytes": raw_size_bytes,
                "sha256": "0123456789abcdef" * 4,
            }
        }
        if include_processed:
            files["processed"] = {
                "name": f"{stem}.flac",
                "sample_rate_hz": proc_rate,
                "channels": 1,
                "frames": proc_frames,
                "size_bytes": proc_size_bytes,
                "sha256": "fedcba9876543210" * 4,
            }
        payload = {
            "v": 1,
            "segment": stem,
            "run_id": run_id,
            "sequence": sequence,
            "started_at": started_at,
            "clock_synced": clock_synced,
            "frames_lost_before": frames_lost_before,
            "files": files,
        }
        with journal_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, separators=(",", ":")) + "\n")

    async def test_journal_dual_stream_mixed_fallback_gap_and_idempotent_restart(
        self,
        station_db: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Real SQLite: journaled dual-stream + raw-only, mixed fallback, cross-run gap, restart."""
        import numpy as np
        import soundfile as sf
        from silvasonic.core.database.models.recordings import Recording
        from sqlalchemy import select

        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session:
                await _seed_microphone(session, "ultra-01")

            ws = tmp_path / "ultra-01"
            raw_dir = ws / "data" / "raw"
            proc_dir = ws / "data" / "processed"
            raw_dir.mkdir(parents=True)
            proc_dir.mkdir(parents=True)
            jpath = ws / "journal" / "segments-2027-01-01.jsonl"

            # 1. Dual-stream journaled .flac (run aaaa1111, dummy bytes prove no audio decode)
            stem1 = "2027-01-01T06-30-00Z_10s_aaaa1111_00000000"
            (raw_dir / f"{stem1}.flac").write_bytes(b"journaled-raw-1")
            (proc_dir / f"{stem1}.flac").write_bytes(b"journaled-proc-1")
            self._write_journal_entry(
                jpath,
                stem=stem1,
                run_id="aaaa1111",
                sequence=0,
                started_at="2027-01-01T06:30:00Z",
                raw_rate=384000,
                raw_frames=3840000,
                raw_size_bytes=3921024,
                include_processed=True,
                proc_size_bytes=412000,
            )

            # 2. Raw-only journaled .flac from a restarted run bbbb2222 (15.5s gap)
            stem2 = "2027-01-01T06-30-25Z_10s_bbbb2222_00000000_unsynced"
            (raw_dir / f"{stem2}.flac").write_bytes(b"journaled-raw-2")
            self._write_journal_entry(
                jpath,
                stem=stem2,
                run_id="bbbb2222",
                sequence=0,
                started_at="2027-01-01T06:30:25.500000Z",
                clock_synced=False,
                raw_rate=384000,
                raw_frames=3840000,
                raw_size_bytes=3800000,
                include_processed=False,
            )

            # 3. Missing-file journal entry -> must NEVER produce a recordings row
            stem_missing = "2027-01-01T06-30-35Z_10s_bbbb2222_00000001"
            self._write_journal_entry(
                jpath,
                stem=stem_missing,
                run_id="bbbb2222",
                sequence=1,
                started_at="2027-01-01T06:30:35.500000Z",
                include_processed=False,
            )

            # 4. Unjournaled legacy .wav + unjournaled rescued .flac in the same workspace
            stem_wav = "2026-12-01T01-00-00Z_10s_99998888_00000000"
            _create_wav(raw_dir / f"{stem_wav}.wav", duration_s=1.0, sample_rate_hz=48000)
            _create_wav(proc_dir / f"{stem_wav}.wav", duration_s=1.0, sample_rate_hz=48000)

            stem_rescued = "2027-01-01T06-29-00Z_10s_77776666_00000000"
            samples = np.zeros((48000, 1), dtype=np.int16)
            sf.write(str(raw_dir / f"{stem_rescued}.flac"), samples, 48000, format="FLAC")
            sf.write(str(proc_dir / f"{stem_rescued}.flac"), samples, 48000, format="FLAC")

            decoded: list[str] = []
            real_extract = indexer.extract_metadata

            def spy_extract(path: Path) -> indexer.WavMeta:
                decoded.append(path.name)
                return real_extract(path)

            monkeypatch.setattr(indexer, "extract_metadata", spy_extract)

            state = indexer.IndexerState()
            async with factory() as session:
                r1 = await indexer.index_recordings(session, tmp_path, state=state)

            assert r1.new == 4
            assert r1.errors == 0
            assert len(r1.cross_run_gaps) == 1
            assert r1.cross_run_gaps[0].prev_run_id == "aaaa1111"
            assert r1.cross_run_gaps[0].run_id == "bbbb2222"
            assert r1.cross_run_gaps[0].gap_s == pytest.approx(15.5)
            # Journaled files were never decoded by soundfile
            assert f"{stem1}.flac" not in decoded
            assert f"{stem2}.flac" not in decoded
            assert f"{stem_wav}.wav" in decoded
            assert f"{stem_rescued}.flac" in decoded

            async with factory() as session:
                rows = (
                    (await session.execute(select(Recording).order_by(Recording.raw_path)))
                    .scalars()
                    .all()
                )
            by_raw = {row.raw_path: row for row in rows}
            assert len(by_raw) == 4
            assert f"ultra-01/data/raw/{stem_missing}.flac" not in by_raw

            row1 = by_raw[f"ultra-01/data/raw/{stem1}.flac"]
            assert row1.processed_path == f"ultra-01/data/processed/{stem1}.flac"
            assert row1.sample_rate_hz == 384000
            assert row1.duration_s == pytest.approx(10.0)
            assert row1.raw_size_bytes == 3921024
            assert row1.processed_size_bytes == 412000
            assert row1.clock_synced is True

            row2 = by_raw[f"ultra-01/data/raw/{stem2}.flac"]
            assert row2.processed_path is None
            assert row2.sample_rate_hz == 384000
            assert row2.raw_size_bytes == 3800000
            assert row2.processed_size_bytes == 0
            assert row2.clock_synced is False

            # Simulated process restart (brand-new IndexerState): strictly idempotent, 0 duplicates
            fresh_state = indexer.IndexerState()
            async with factory() as session:
                r_restart = await indexer.index_recordings(session, tmp_path, state=fresh_state)
            assert r_restart.new == 0
            assert r_restart.skipped == 4
            assert r_restart.errors == 0

            async with factory() as session:
                count = (await session.execute(text("SELECT COUNT(*) FROM recordings"))).scalar()
            assert count == 4
        finally:
            await engine.dispose()

    async def test_restart_suppresses_replayed_cross_run_gap_but_emits_new_offline_gap(
        self,
        station_db: Path,
        tmp_path: Path,
    ) -> None:
        """Real SQLite: restart suppresses already-indexed gaps while emitting new offline gaps."""
        import structlog

        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session:
                await _seed_microphone(session, "ultra-01")

            ws = tmp_path / "ultra-01"
            raw_dir = ws / "data" / "raw"
            raw_dir.mkdir(parents=True)
            jpath = ws / "journal" / "segments-2027-02-01.jsonl"

            stem_a0 = "2027-02-01T10-00-00Z_10s_aaaa1111_00000000"
            stem_b0 = "2027-02-01T10-00-25Z_10s_bbbb2222_00000000"
            (raw_dir / f"{stem_a0}.flac").write_bytes(b"raw-a0")
            (raw_dir / f"{stem_b0}.flac").write_bytes(b"raw-b0")
            self._write_journal_entry(
                jpath,
                stem=stem_a0,
                run_id="aaaa1111",
                sequence=0,
                started_at="2027-02-01T10:00:00Z",
                include_processed=False,
            )
            self._write_journal_entry(
                jpath,
                stem=stem_b0,
                run_id="bbbb2222",
                sequence=0,
                started_at="2027-02-01T10:00:25Z",
                include_processed=False,
            )

            # First start: emits the A -> B gap once and indexes both segments
            async with factory() as session:
                r1 = await indexer.index_recordings(session, tmp_path, state=indexer.IndexerState())
            assert r1.new == 2
            assert len(r1.cross_run_gaps) == 1
            assert r1.cross_run_gaps[0].gap_s == pytest.approx(15.0)

            # Restart with fresh IndexerState over the same journal: zero replayed gaps/warnings
            with structlog.testing.capture_logs() as logs:
                async with factory() as session:
                    r_restart = await indexer.index_recordings(
                        session, tmp_path, state=indexer.IndexerState()
                    )
            assert r_restart.new == 0
            assert r_restart.cross_run_gaps == []
            assert not any(evt.get("event") == "indexer.cross_run_gap" for evt in logs)

            # New run C0 happens while Processor is stopped; next restart emits ONLY B -> C
            stem_c0 = "2027-02-01T10-00-45Z_10s_cccc3333_00000000"
            (raw_dir / f"{stem_c0}.flac").write_bytes(b"raw-c0")
            self._write_journal_entry(
                jpath,
                stem=stem_c0,
                run_id="cccc3333",
                sequence=0,
                started_at="2027-02-01T10:00:45Z",
                include_processed=False,
            )
            with structlog.testing.capture_logs() as logs_offline:
                async with factory() as session:
                    r_offline = await indexer.index_recordings(
                        session, tmp_path, state=indexer.IndexerState()
                    )
            assert r_offline.new == 1
            assert len(r_offline.cross_run_gaps) == 1
            assert r_offline.cross_run_gaps[0].prev_run_id == "bbbb2222"
            assert r_offline.cross_run_gaps[0].run_id == "cccc3333"
            assert r_offline.cross_run_gaps[0].gap_s == pytest.approx(10.0)
            warn_events = [e for e in logs_offline if e.get("event") == "indexer.cross_run_gap"]
            assert len(warn_events) == 1
            assert warn_events[0]["run_id"] == "cccc3333"
        finally:
            await engine.dispose()


@pytest.mark.integration
class TestClockReanchorCorrection:
    """R2: Indexer corrects pre-NTP segments once clock_reanchor arrives."""

    @staticmethod
    def _append_entry(
        jpath: Path,
        *,
        stem: str,
        run_id: str,
        sequence: int,
        started_at: str,
        clock_synced: bool,
        frames: int = 480_000,
        sample_rate_hz: int = 48_000,
        size_bytes: int = 64,
        clock_reanchor: dict[str, Any] | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "v": 1,
            "segment": stem,
            "run_id": run_id,
            "sequence": sequence,
            "started_at": started_at,
            "clock_synced": clock_synced,
            "frames_lost_before": 0,
            "files": {
                "raw": {
                    "name": f"{stem}.flac",
                    "sample_rate_hz": sample_rate_hz,
                    "channels": 1,
                    "frames": frames,
                    "size_bytes": size_bytes,
                    "sha256": "a" * 64,
                }
            },
        }
        if clock_reanchor is not None:
            entry["clock_reanchor"] = clock_reanchor
        with jpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")

    async def test_reanchor_corrects_previously_booked_unsynced_rows_idempotently(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """Previously booked unsynced segments get corrected on reanchor, idempotently."""
        engine = create_station_engine(station_db)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            ws_name = "mic-rc5-reanchor"
            mic = Microphone(
                hardware_id="hw-rc5-reanchor",
                name="RC5 Reanchor Mic",
                serial_number="SN-RC5-1",
                model="Test",
                hardware={},
                workspace_name=ws_name,
            )
            async with factory() as session:
                session.add(mic)
                await session.commit()

            raw_dir = tmp_path / ws_name / "data" / "raw"
            raw_dir.mkdir(parents=True)
            jdir = tmp_path / ws_name / "journal"
            jdir.mkdir(parents=True)
            jpath = jdir / "segments-2026-12-17.jsonl"

            # Run A (before power cut): seq 115 ends at 22:31:01.560000Z
            stem_a = "2026-12-17T22-30-51Z_10s_46207b52_00000115"
            (raw_dir / f"{stem_a}.flac").write_bytes(b"a" * 64)
            self._append_entry(
                jpath,
                stem=stem_a,
                run_id="46207b52",
                sequence=115,
                started_at="2026-12-17T22:30:51.560000Z",
                clock_synced=True,
            )

            # Run B (after power cut): seq 0..2 booked BEFORE NTP syncs (167.876 s behind)
            unsynced_stems = [
                (
                    "2026-12-17T22-28-47Z_10s_145e560c_00000000_unsynced",
                    0,
                    "2026-12-17T22:28:47.114000Z",
                ),
                (
                    "2026-12-17T22-28-57Z_10s_145e560c_00000001_unsynced",
                    1,
                    "2026-12-17T22:28:57.114000Z",
                ),
                (
                    "2026-12-17T22-29-07Z_10s_145e560c_00000002_unsynced",
                    2,
                    "2026-12-17T22:29:07.114000Z",
                ),
            ]
            for stem, seq, ts in unsynced_stems:
                (raw_dir / f"{stem}.flac").write_bytes(b"b" * 64)
                self._append_entry(
                    jpath,
                    stem=stem,
                    run_id="145e560c",
                    sequence=seq,
                    started_at=ts,
                    clock_synced=False,
                )

            state = indexer.IndexerState()
            async with factory() as session:
                r1 = await indexer.index_recordings(session, tmp_path, state=state)
            assert r1.new == 4

            # Before reanchor: Run A is synced, Run B seq 0..2 are unsynced with original=None
            async with factory() as session:
                rows_before = (
                    (
                        await session.execute(
                            select(Recording).order_by(Recording.run_id, Recording.sequence)
                        )
                    )
                    .scalars()
                    .all()
                )
            by_seq_b = {r.sequence: r for r in rows_before if r.run_id == "145e560c"}
            assert set(by_seq_b) == {0, 1, 2}
            for row in by_seq_b.values():
                assert row.time_quality == "unsynced"
                assert row.clock_synced is False
                assert row.original_started_at is None

            # Cycle 2: NTP syncs at seq 3 with clock_reanchor offset +167.876 s
            stem_b3 = "2026-12-17T22-32-04Z_10s_145e560c_00000003"
            (raw_dir / f"{stem_b3}.flac").write_bytes(b"c" * 64)
            self._append_entry(
                jpath,
                stem=stem_b3,
                run_id="145e560c",
                sequence=3,
                started_at="2026-12-17T22:32:04.990000Z",
                clock_synced=True,
                clock_reanchor={
                    "run_id": "145e560c",
                    "at_sequence": 3,
                    "offset_s": 167.876,
                },
            )
            async with factory() as session:
                r2 = await indexer.index_recordings(session, tmp_path, state=state)
            assert r2.new == 1

            async with factory() as session:
                rows_after = (
                    (
                        await session.execute(
                            select(Recording).order_by(Recording.run_id, Recording.sequence)
                        )
                    )
                    .scalars()
                    .all()
                )
            by_seq_b = {r.sequence: r for r in rows_after if r.run_id == "145e560c"}
            assert set(by_seq_b) == {0, 1, 2, 3}
            assert by_seq_b[0].time_quality == "corrected"
            assert by_seq_b[0].clock_synced is False
            assert by_seq_b[0].original_started_at == datetime(
                2026, 12, 17, 22, 28, 47, 114000, tzinfo=UTC
            )
            assert by_seq_b[0].started_at == datetime(2026, 12, 17, 22, 31, 34, 990000, tzinfo=UTC)
            assert by_seq_b[1].started_at == datetime(2026, 12, 17, 22, 31, 44, 990000, tzinfo=UTC)
            assert by_seq_b[2].started_at == datetime(2026, 12, 17, 22, 31, 54, 990000, tzinfo=UTC)
            assert by_seq_b[3].time_quality == "synced"
            assert by_seq_b[3].clock_synced is True
            assert by_seq_b[3].original_started_at is None

            # Cycle 3 + fresh restart: must NOT write to already corrected rows a second time
            async with factory() as session:
                await session.execute(text("CREATE TEMP TABLE _update_log (recording_id TEXT);"))
            # Verify via a persistent trigger on the DB file that zero UPDATEs hit recordings
            async with factory() as session:
                await session.execute(text("CREATE TABLE _rc5_updates (rid TEXT) STRICT"))
                await session.execute(
                    text(
                        "CREATE TRIGGER _rc5_track_update AFTER UPDATE ON recordings "
                        "BEGIN INSERT INTO _rc5_updates (rid) VALUES (NEW.id); END"
                    )
                )
                await session.commit()

            async with factory() as session:
                await indexer.index_recordings(session, tmp_path, state=state)
            async with factory() as session:
                await indexer.index_recordings(session, tmp_path, state=indexer.IndexerState())

            async with factory() as session:
                update_count = (
                    await session.execute(text("SELECT count(*) FROM _rc5_updates"))
                ).scalar_one()
                row0 = (
                    await session.execute(
                        select(Recording).where(
                            Recording.run_id == "145e560c", Recording.sequence == 0
                        )
                    )
                ).scalar_one()
            assert update_count == 0
            assert row0.started_at == datetime(2026, 12, 17, 22, 31, 34, 990000, tzinfo=UTC)
        finally:
            await engine.dispose()

    async def test_reanchor_overlap_guard_keeps_unsynced_and_warns_run(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """An offset that would overlap the previous run leaves rows unsynced and logs a warning."""
        engine = create_station_engine(station_db)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            ws_name = "mic-rc5-overlap"
            mic = Microphone(
                hardware_id="hw-rc5-overlap",
                name="RC5 Overlap Mic",
                serial_number="SN-RC5-2",
                model="Test",
                hardware={},
                workspace_name=ws_name,
            )
            async with factory() as session:
                session.add(mic)
                await session.commit()

            raw_dir = tmp_path / ws_name / "data" / "raw"
            raw_dir.mkdir(parents=True)
            jdir = tmp_path / ws_name / "journal"
            jdir.mkdir(parents=True)
            jpath = jdir / "segments-2026-12-17.jsonl"

            # Previous run ends at 22:31:01.560000Z
            stem_a = "2026-12-17T22-30-51Z_10s_46207b52_00000115"
            (raw_dir / f"{stem_a}.flac").write_bytes(b"a" * 64)
            self._append_entry(
                jpath,
                stem=stem_a,
                run_id="46207b52",
                sequence=115,
                started_at="2026-12-17T22:30:51.560000Z",
                clock_synced=True,
            )

            # New run starts at 22:28:47Z, but bad offset +120.0s puts seq 0 at
            # 22:30:47..22:30:57 (overlapping Run A!).
            stem_b0 = "2026-12-17T22-28-47Z_10s_bad0beef_00000000_unsynced"
            stem_b1 = "2026-12-17T22-28-57Z_10s_bad0beef_00000001_unsynced"
            stem_b2 = "2026-12-17T22-31-07Z_10s_bad0beef_00000002"
            for stem in (stem_b0, stem_b1, stem_b2):
                (raw_dir / f"{stem}.flac").write_bytes(b"b" * 64)
            self._append_entry(
                jpath,
                stem=stem_b0,
                run_id="bad0beef",
                sequence=0,
                started_at="2026-12-17T22:28:47.000000Z",
                clock_synced=False,
            )
            self._append_entry(
                jpath,
                stem=stem_b1,
                run_id="bad0beef",
                sequence=1,
                started_at="2026-12-17T22:28:57.000000Z",
                clock_synced=False,
            )
            self._append_entry(
                jpath,
                stem=stem_b2,
                run_id="bad0beef",
                sequence=2,
                started_at="2026-12-17T22:31:07.000000Z",
                clock_synced=True,
                clock_reanchor={
                    "run_id": "bad0beef",
                    "at_sequence": 2,
                    "offset_s": 120.0,
                },
            )

            with structlog.testing.capture_logs() as logs:
                async with factory() as session:
                    await indexer.index_recordings(session, tmp_path, state=indexer.IndexerState())

            async with factory() as session:
                rows = (
                    (
                        await session.execute(
                            select(Recording)
                            .where(Recording.run_id == "bad0beef")
                            .order_by(Recording.sequence)
                        )
                    )
                    .scalars()
                    .all()
                )
            assert len(rows) == 3
            assert rows[0].time_quality == "unsynced"
            assert rows[0].original_started_at is None
            assert rows[0].started_at == datetime(2026, 12, 17, 22, 28, 47, tzinfo=UTC)
            assert rows[1].time_quality == "unsynced"
            assert rows[1].original_started_at is None
            assert rows[2].time_quality == "synced"

            overlap_warnings = [
                e
                for e in logs
                if e.get("log_level") == "warning"
                and e.get("event") == "indexer.clock_reanchor_overlap"
                and e.get("run_id") == "bad0beef"
                and e.get("conflicting_run_id") == "46207b52"
            ]
            assert len(overlap_warnings) == 1
        finally:
            await engine.dispose()

    async def test_reanchor_same_run_overlap_keeps_unsynced_and_warns(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """An inflated offset that overlaps same-run synced segments stays unsynced and warns."""
        engine = create_station_engine(station_db)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            ws_name = "mic-rc5-same-overlap"
            mic = Microphone(
                hardware_id="hw-rc5-same-overlap",
                name="RC5 Same-Run Overlap Mic",
                serial_number="SN-RC5-SAME",
                model="Test",
                hardware={},
                workspace_name=ws_name,
            )
            async with factory() as session:
                session.add(mic)
                await session.commit()

            raw_dir = tmp_path / ws_name / "data" / "raw"
            raw_dir.mkdir(parents=True)
            jdir = tmp_path / ws_name / "journal"
            jdir.mkdir(parents=True)
            jpath = jdir / "segments-2026-12-17.jsonl"

            # No prior run exists at all; seq 0..1 are unsynced, seq 2 starts at 22:31:07Z.
            # Inflated offset +125.0 s shifts seq 1 (22:28:57..22:29:07) to 22:31:02..22:31:12,
            # overlapping same-run seq 2 (22:31:07..22:31:17) by 5 seconds!
            stem_0 = "2026-12-17T22-28-47Z_10s_5a3e0001_00000000_unsynced"
            stem_1 = "2026-12-17T22-28-57Z_10s_5a3e0001_00000001_unsynced"
            stem_2 = "2026-12-17T22-31-07Z_10s_5a3e0001_00000002"
            for stem in (stem_0, stem_1, stem_2):
                (raw_dir / f"{stem}.flac").write_bytes(b"s" * 64)
            self._append_entry(
                jpath,
                stem=stem_0,
                run_id="5a3e0001",
                sequence=0,
                started_at="2026-12-17T22:28:47.000000Z",
                clock_synced=False,
            )
            self._append_entry(
                jpath,
                stem=stem_1,
                run_id="5a3e0001",
                sequence=1,
                started_at="2026-12-17T22:28:57.000000Z",
                clock_synced=False,
            )
            self._append_entry(
                jpath,
                stem=stem_2,
                run_id="5a3e0001",
                sequence=2,
                started_at="2026-12-17T22:31:07.000000Z",
                clock_synced=True,
                clock_reanchor={
                    "run_id": "5a3e0001",
                    "at_sequence": 2,
                    "offset_s": 125.0,
                },
            )

            with structlog.testing.capture_logs() as logs:
                async with factory() as session:
                    await indexer.index_recordings(session, tmp_path, state=indexer.IndexerState())

            async with factory() as session:
                rows = (
                    (
                        await session.execute(
                            select(Recording)
                            .where(Recording.run_id == "5a3e0001")
                            .order_by(Recording.sequence)
                        )
                    )
                    .scalars()
                    .all()
                )
            assert len(rows) == 3
            assert rows[0].time_quality == "unsynced"
            assert rows[0].original_started_at is None
            assert rows[1].time_quality == "unsynced"
            assert rows[1].original_started_at is None
            assert rows[2].time_quality == "synced"

            overlap_warnings = [
                e
                for e in logs
                if e.get("event") == "indexer.clock_reanchor_overlap"
                and e.get("run_id") == "5a3e0001"
                and e.get("conflicting_run_id") == "5a3e0001"
            ]
            assert len(overlap_warnings) == 1
        finally:
            await engine.dispose()

    async def test_run_without_reanchor_stays_unsynced(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """A run that never re-anchors keeps time_quality='unsynced' and original unset."""
        engine = create_station_engine(station_db)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            ws_name = "mic-rc5-offline"
            mic = Microphone(
                hardware_id="hw-rc5-offline",
                name="RC5 Offline Mic",
                serial_number="SN-RC5-3",
                model="Test",
                hardware={},
                workspace_name=ws_name,
            )
            async with factory() as session:
                session.add(mic)
                await session.commit()

            raw_dir = tmp_path / ws_name / "data" / "raw"
            raw_dir.mkdir(parents=True)
            jdir = tmp_path / ws_name / "journal"
            jdir.mkdir(parents=True)
            jpath = jdir / "segments-2026-12-17.jsonl"

            stem = "2026-12-17T22-28-47Z_10s_0ff1111e_00000000_unsynced"
            (raw_dir / f"{stem}.flac").write_bytes(b"o" * 64)
            self._append_entry(
                jpath,
                stem=stem,
                run_id="0ff1111e",
                sequence=0,
                started_at="2026-12-17T22:28:47.000000Z",
                clock_synced=False,
            )

            async with factory() as session:
                await indexer.index_recordings(session, tmp_path, state=indexer.IndexerState())

            async with factory() as session:
                row = (await session.execute(select(Recording))).scalar_one()
            assert row.time_quality == "unsynced"
            assert row.clock_synced is False
            assert row.original_started_at is None
            assert row.run_id == "0ff1111e"
            assert row.sequence == 0
        finally:
            await engine.dispose()

    async def test_reanchor_shifts_existing_detections_and_rebuckets_rollups(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """Re-anchoring shifts pre-existing detections and re-buckets detection_rollups."""
        from silvasonic.core.database.models.analysis import AnalysisModel
        from silvasonic.core.database.models.detections import Detection, DetectionRollup
        from silvasonic.core.database.models.species import Species
        from silvasonic.core.database.rollups import store_detections

        engine = create_station_engine(station_db)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            ws_name = "mic-rc5-det"
            mic = Microphone(
                hardware_id="hw-rc5-det",
                name="RC5 Detections Mic",
                serial_number="SN-RC5-DET",
                model="Test",
                hardware={},
                workspace_name=ws_name,
            )
            model = AnalysisModel(
                id="birdnet-plus-3.0-rc5test",
                analyzer="birdnet",
                name="BirdNET+",
                version="3.0-12k",
                weights_sha256="a" * 64,
                license="Apache-2.0",
                label_set="birdnet-plus-3-0-global-12k",
            )
            sp_robin = Species(
                id="erithacus-rubecula",
                analyzer="birdnet",
                label_set="birdnet-plus-3-0-global-12k",
                label="Erithacus rubecula_European Robin",
                scientific_name="Erithacus rubecula",
                common_names={"en": "European Robin"},
                descriptions={"en": "Robin"},
            )
            sp_blackbird = Species(
                id="turdus-merula",
                analyzer="birdnet",
                label_set="birdnet-plus-3-0-global-12k",
                label="Turdus merula_Eurasian Blackbird",
                scientific_name="Turdus merula",
                common_names={"en": "Eurasian Blackbird"},
                descriptions={"en": "Blackbird"},
            )
            async with factory() as session:
                session.add_all([mic, model, sp_robin, sp_blackbird])
                await session.commit()

            raw_dir = tmp_path / ws_name / "data" / "raw"
            raw_dir.mkdir(parents=True)
            jdir = tmp_path / ws_name / "journal"
            jdir.mkdir(parents=True)
            jpath = jdir / "segments-2026-12-17.jsonl"

            # An earlier synced run and an unrelated unsynced run in the same 22:00 UTC hour
            # must remain completely untouched when run d37ec701 re-anchors.
            stem_synced_other = "2026-12-17T22-40-00Z_10s_a1a1a1a1_00000000"
            stem_unsynced_other = "2026-12-17T22-50-00Z_10s_b2b2b2b2_00000000_unsynced"
            # Two unsynced 10 s segments near the 22:00 -> 23:00 UTC boundary.
            # After +167.876 s:
            #   seq 0: 22:57:00.000 -> 22:59:47.876 (det at +2.0s stays in 22:00 UTC hour)
            #   seq 1: 22:57:10.000 -> 22:59:57.876 (det at +5.0s crosses into 23:00 UTC hour)
            stem_0 = "2026-12-17T22-57-00Z_10s_d37ec701_00000000_unsynced"
            stem_1 = "2026-12-17T22-57-10Z_10s_d37ec701_00000001_unsynced"
            for stem in (stem_synced_other, stem_unsynced_other, stem_0, stem_1):
                (raw_dir / f"{stem}.flac").write_bytes(b"d" * 64)
            self._append_entry(
                jpath,
                stem=stem_synced_other,
                run_id="a1a1a1a1",
                sequence=0,
                started_at="2026-12-17T22:40:00.000000Z",
                clock_synced=True,
            )
            self._append_entry(
                jpath,
                stem=stem_unsynced_other,
                run_id="b2b2b2b2",
                sequence=0,
                started_at="2026-12-17T22:50:00.000000Z",
                clock_synced=False,
            )
            self._append_entry(
                jpath,
                stem=stem_0,
                run_id="d37ec701",
                sequence=0,
                started_at="2026-12-17T22:57:00.000000Z",
                clock_synced=False,
            )
            self._append_entry(
                jpath,
                stem=stem_1,
                run_id="d37ec701",
                sequence=1,
                started_at="2026-12-17T22:57:10.000000Z",
                clock_synced=False,
            )

            state = indexer.IndexerState()
            async with factory() as session:
                await indexer.index_recordings(session, tmp_path, state=state)

            async with factory() as session:
                rec_synced_other = (
                    await session.execute(select(Recording).where(Recording.run_id == "a1a1a1a1"))
                ).scalar_one()
                rec_unsynced_other = (
                    await session.execute(select(Recording).where(Recording.run_id == "b2b2b2b2"))
                ).scalar_one()
                recs = (
                    (
                        await session.execute(
                            select(Recording)
                            .where(Recording.run_id == "d37ec701")
                            .order_by(Recording.sequence)
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(recs) == 2
                det_synced_other = Detection(
                    recording_id=rec_synced_other.id,
                    started_at=datetime(2026, 12, 17, 22, 40, 3, tzinfo=UTC),
                    ended_at=datetime(2026, 12, 17, 22, 40, 6, tzinfo=UTC),
                    analyzer="birdnet",
                    model_id=model.id,
                    confidence=0.88,
                    label=sp_robin.label,
                    species_id=sp_robin.id,
                )
                det_unsynced_other = Detection(
                    recording_id=rec_unsynced_other.id,
                    started_at=datetime(2026, 12, 17, 22, 50, 4, tzinfo=UTC),
                    ended_at=datetime(2026, 12, 17, 22, 50, 7, tzinfo=UTC),
                    analyzer="birdnet",
                    model_id=model.id,
                    confidence=0.81,
                    label=sp_robin.label,
                    species_id=sp_robin.id,
                )
                det_same_hour = Detection(
                    recording_id=recs[0].id,
                    started_at=datetime(2026, 12, 17, 22, 57, 2, tzinfo=UTC),
                    ended_at=datetime(2026, 12, 17, 22, 57, 5, tzinfo=UTC),
                    analyzer="birdnet",
                    model_id=model.id,
                    confidence=0.82,
                    label=sp_robin.label,
                    species_id=sp_robin.id,
                    details={"band": "bird"},
                )
                det_no_species = Detection(
                    recording_id=recs[0].id,
                    started_at=datetime(2026, 12, 17, 22, 57, 6, tzinfo=UTC),
                    ended_at=datetime(2026, 12, 17, 22, 57, 8, tzinfo=UTC),
                    analyzer="birdnet",
                    model_id=model.id,
                    confidence=0.55,
                    label="Unknown",
                    species_id=None,
                )
                det_cross_hour_robin = Detection(
                    recording_id=recs[1].id,
                    started_at=datetime(2026, 12, 17, 22, 57, 15, tzinfo=UTC),
                    ended_at=datetime(2026, 12, 17, 22, 57, 18, tzinfo=UTC),
                    analyzer="birdnet",
                    model_id=model.id,
                    confidence=0.84,
                    label=sp_robin.label,
                    species_id=sp_robin.id,
                )
                det_cross_hour_blackbird = Detection(
                    recording_id=recs[1].id,
                    started_at=datetime(2026, 12, 17, 22, 57, 16, tzinfo=UTC),
                    ended_at=datetime(2026, 12, 17, 22, 57, 19, tzinfo=UTC),
                    analyzer="birdnet",
                    model_id=model.id,
                    confidence=0.91,
                    label=sp_blackbird.label,
                    species_id=sp_blackbird.id,
                )
                await store_detections(
                    session,
                    [
                        det_synced_other,
                        det_unsynced_other,
                        det_same_hour,
                        det_no_species,
                        det_cross_hour_robin,
                        det_cross_hour_blackbird,
                    ],
                )
                await session.commit()
                det_ids = {
                    "synced_other": det_synced_other.id,
                    "unsynced_other": det_unsynced_other.id,
                    "same_hour": det_same_hour.id,
                    "no_species": det_no_species.id,
                    "cross_robin": det_cross_hour_robin.id,
                    "cross_blackbird": det_cross_hour_blackbird.id,
                }

            # Now NTP syncs at seq 2 with offset +167.876 s
            stem_2 = "2026-12-17T23-00-07Z_10s_d37ec701_00000002"
            (raw_dir / f"{stem_2}.flac").write_bytes(b"d" * 64)
            self._append_entry(
                jpath,
                stem=stem_2,
                run_id="d37ec701",
                sequence=2,
                started_at="2026-12-17T23:00:07.876000Z",
                clock_synced=True,
                clock_reanchor={
                    "run_id": "d37ec701",
                    "at_sequence": 2,
                    "offset_s": 167.876,
                },
            )

            async with factory() as session:
                await indexer.index_recordings(session, tmp_path, state=state)

            async with factory() as session:
                recs_after = {
                    r.sequence: r
                    for r in (
                        await session.execute(
                            select(Recording).where(Recording.run_id == "d37ec701")
                        )
                    )
                    .scalars()
                    .all()
                }
                rec_synced_other_after = (
                    await session.execute(select(Recording).where(Recording.run_id == "a1a1a1a1"))
                ).scalar_one()
                rec_unsynced_other_after = (
                    await session.execute(select(Recording).where(Recording.run_id == "b2b2b2b2"))
                ).scalar_one()
                dets_after = {
                    d.id: d for d in (await session.execute(select(Detection))).scalars().all()
                }
                rollups_after = (await session.execute(select(DetectionRollup))).scalars().all()

            # Unrelated recordings and their detections must be completely untouched
            assert rec_synced_other_after.started_at == datetime(
                2026, 12, 17, 22, 40, 0, tzinfo=UTC
            )
            assert rec_synced_other_after.time_quality == "synced"
            assert rec_unsynced_other_after.started_at == datetime(
                2026, 12, 17, 22, 50, 0, tzinfo=UTC
            )
            assert rec_unsynced_other_after.time_quality == "unsynced"
            d_synced_other = dets_after[det_ids["synced_other"]]
            d_unsynced_other = dets_after[det_ids["unsynced_other"]]
            assert d_synced_other.started_at == datetime(2026, 12, 17, 22, 40, 3, tzinfo=UTC)
            assert d_synced_other.ended_at == datetime(2026, 12, 17, 22, 40, 6, tzinfo=UTC)
            assert d_unsynced_other.started_at == datetime(2026, 12, 17, 22, 50, 4, tzinfo=UTC)
            assert d_unsynced_other.ended_at == datetime(2026, 12, 17, 22, 50, 7, tzinfo=UTC)

            # Relative offsets (det.started_at - rec.started_at) must remain positive & exact,
            # and non-timestamp fields on shifted detections must stay unchanged
            d_same = dets_after[det_ids["same_hour"]]
            d_none = dets_after[det_ids["no_species"]]
            d_cross_r = dets_after[det_ids["cross_robin"]]
            d_cross_b = dets_after[det_ids["cross_blackbird"]]

            assert (d_same.started_at - recs_after[0].started_at).total_seconds() == pytest.approx(
                2.0
            )
            assert (d_same.ended_at - d_same.started_at).total_seconds() == pytest.approx(3.0)
            assert d_same.recording_id == recs_after[0].id
            assert d_same.confidence == pytest.approx(0.82)
            assert d_same.species_id == sp_robin.id
            assert d_same.review_state == "unreviewed"
            assert d_same.details == {"band": "bird"}
            assert (d_none.started_at - recs_after[0].started_at).total_seconds() == pytest.approx(
                6.0
            )
            assert (d_none.ended_at - d_none.started_at).total_seconds() == pytest.approx(2.0)
            assert (
                d_cross_r.started_at - recs_after[1].started_at
            ).total_seconds() == pytest.approx(5.0)
            assert (d_cross_r.ended_at - d_cross_r.started_at).total_seconds() == pytest.approx(3.0)
            assert (
                d_cross_b.started_at - recs_after[1].started_at
            ).total_seconds() == pytest.approx(6.0)
            assert (d_cross_b.ended_at - d_cross_b.started_at).total_seconds() == pytest.approx(3.0)

            # Rollups: robin moved 1 unsynced count from 22:00 to 23:00 (leaving 2 in 22:00:
            # 1 from seq 0 + 1 from untouched unsynced run b2b2b2b2); blackbird moved its only
            # count from 22:00 to 23:00 (deleting the empty 22:00 blackbird bucket);
            # synced run a1a1a1a1 rollup in 22:00 (clock_synced=True) is untouched.
            rollup_map = {
                (r.hour_started_at, r.species_id, r.clock_synced, r.confidence_band): (
                    r.detection_count
                )
                for r in rollups_after
            }
            h22 = datetime(2026, 12, 17, 22, 0, 0, tzinfo=UTC)
            h23 = datetime(2026, 12, 17, 23, 0, 0, tzinfo=UTC)
            assert rollup_map == {
                (h22, sp_robin.id, True, 8): 1,
                (h22, sp_robin.id, False, 8): 2,
                (h23, sp_robin.id, False, 8): 1,
                (h23, sp_blackbird.id, False, 9): 1,
            }

            # Subsequent cycle + fresh restart must remain strictly idempotent
            async with factory() as session:
                await indexer.index_recordings(session, tmp_path, state=state)
            async with factory() as session:
                await indexer.index_recordings(session, tmp_path, state=indexer.IndexerState())
            async with factory() as session:
                d_same_again = (
                    await session.execute(
                        select(Detection).where(Detection.id == det_ids["same_hour"])
                    )
                ).scalar_one()
                rollups_again = {
                    (r.hour_started_at, r.species_id, r.clock_synced, r.confidence_band): (
                        r.detection_count
                    )
                    for r in (await session.execute(select(DetectionRollup))).scalars().all()
                }
            assert d_same_again.started_at == d_same.started_at
            assert rollups_again == rollup_map
        finally:
            await engine.dispose()

    async def test_stale_claim_detections_written_after_reanchor_align_with_corrected_recording(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """Detections built from a pre-reanchor claim align to the corrected recording on store."""
        from datetime import timedelta

        from silvasonic.core.database.models.analysis import AnalysisModel
        from silvasonic.core.database.models.detections import Detection, DetectionRollup
        from silvasonic.core.database.models.species import Species
        from silvasonic.core.database.rollups import store_detections

        engine = create_station_engine(station_db)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            ws_name = "mic-rc5-race"
            mic = Microphone(
                hardware_id="hw-rc5-race",
                name="RC5 Analyzer Race Mic",
                serial_number="SN-RC5-RACE",
                model="Test",
                hardware={},
                workspace_name=ws_name,
            )
            model = AnalysisModel(
                id="birdnet-plus-3.0-rc5race",
                analyzer="birdnet",
                name="BirdNET+",
                version="3.0-12k",
                weights_sha256="b" * 64,
                license="Apache-2.0",
                label_set="birdnet-plus-3-0-global-12k",
            )
            sp_robin = Species(
                id="erithacus-rubecula",
                analyzer="birdnet",
                label_set="birdnet-plus-3-0-global-12k",
                label="Erithacus rubecula_European Robin",
                scientific_name="Erithacus rubecula",
                common_names={"en": "European Robin"},
                descriptions={"en": "Robin"},
            )
            sp_blackbird = Species(
                id="turdus-merula",
                analyzer="birdnet",
                label_set="birdnet-plus-3-0-global-12k",
                label="Turdus merula_Eurasian Blackbird",
                scientific_name="Turdus merula",
                common_names={"en": "Eurasian Blackbird"},
                descriptions={"en": "Blackbird"},
            )
            async with factory() as session:
                session.add_all([mic, model, sp_robin, sp_blackbird])
                await session.commit()

            raw_dir = tmp_path / ws_name / "data" / "raw"
            raw_dir.mkdir(parents=True)
            jdir = tmp_path / ws_name / "journal"
            jdir.mkdir(parents=True)
            jpath = jdir / "segments-2026-12-17.jsonl"

            # Unsynced seq 0 at 22:57:10Z (duration 10s).
            # After +167.876 s re-anchor it becomes 22:59:57.876Z..23:00:07.876Z.
            stem_0 = "2026-12-17T22-57-10Z_10s_c1a10001_00000000_unsynced"
            (raw_dir / f"{stem_0}.flac").write_bytes(b"r" * 64)
            self._append_entry(
                jpath,
                stem=stem_0,
                run_id="c1a10001",
                sequence=0,
                started_at="2026-12-17T22:57:10.000000Z",
                clock_synced=False,
            )

            state = indexer.IndexerState()
            async with factory() as session:
                await indexer.index_recordings(session, tmp_path, state=state)

            # Analyzer claims seq 0 BEFORE re-anchor and caches its stale started_at.
            async with factory() as session:
                claimed_rec = (
                    await session.execute(
                        select(Recording).where(
                            Recording.run_id == "c1a10001", Recording.sequence == 0
                        )
                    )
                ).scalar_one()
            stale_started_at = claimed_rec.started_at
            assert stale_started_at == datetime(2026, 12, 17, 22, 57, 10, tzinfo=UTC)

            # While inference runs, NTP syncs at seq 1 with +167.876 s; Indexer corrects seq 0.
            stem_1 = "2026-12-17T23-00-07Z_10s_c1a10001_00000001"
            (raw_dir / f"{stem_1}.flac").write_bytes(b"r" * 64)
            self._append_entry(
                jpath,
                stem=stem_1,
                run_id="c1a10001",
                sequence=1,
                started_at="2026-12-17T23:00:07.876000Z",
                clock_synced=True,
                clock_reanchor={
                    "run_id": "c1a10001",
                    "at_sequence": 1,
                    "offset_s": 167.876,
                },
            )
            async with factory() as session:
                await indexer.index_recordings(session, tmp_path, state=state)

            # Analyzer now commits detections computed from stale_started_at:
            # - +1.0s..+2.0s stays in 22:00 UTC hour (22:59:58.876..22:59:59.876)
            # - +5.0s..+8.0s crosses into 23:00 UTC hour (23:00:02.876..23:00:05.876)
            async with factory() as session:
                det_stay_h22 = Detection(
                    recording_id=claimed_rec.id,
                    started_at=stale_started_at + timedelta(seconds=1.0),
                    ended_at=stale_started_at + timedelta(seconds=2.0),
                    analyzer="birdnet",
                    model_id=model.id,
                    confidence=0.91,
                    label=sp_blackbird.label,
                    species_id=sp_blackbird.id,
                )
                det_cross_h23 = Detection(
                    recording_id=claimed_rec.id,
                    started_at=stale_started_at + timedelta(seconds=5.0),
                    ended_at=stale_started_at + timedelta(seconds=8.0),
                    analyzer="birdnet",
                    model_id=model.id,
                    confidence=0.84,
                    label=sp_robin.label,
                    species_id=sp_robin.id,
                )
                await store_detections(
                    session,
                    [det_stay_h22, det_cross_h23],
                    recording_started_at=stale_started_at,
                )
                await session.commit()
                stale_ids = (det_stay_h22.id, det_cross_h23.id)

            # A second analyzer claiming AFTER re-anchor uses the corrected started_at
            # and must NOT be double-shifted.
            async with factory() as session:
                rec_corrected = (
                    await session.execute(select(Recording).where(Recording.id == claimed_rec.id))
                ).scalar_one()
                det_fresh = Detection(
                    recording_id=rec_corrected.id,
                    started_at=rec_corrected.started_at + timedelta(seconds=4.0),
                    ended_at=rec_corrected.started_at + timedelta(seconds=6.0),
                    analyzer="bats",
                    model_id=model.id,
                    confidence=0.85,
                    label=sp_robin.label,
                    species_id=sp_robin.id,
                )
                await store_detections(
                    session,
                    [det_fresh],
                    recording_started_at=rec_corrected.started_at,
                )
                await session.commit()
                fresh_id = det_fresh.id

            async with factory() as session:
                rec_final = (
                    await session.execute(select(Recording).where(Recording.id == claimed_rec.id))
                ).scalar_one()
                dets = {d.id: d for d in (await session.execute(select(Detection))).scalars().all()}
                rollups = {
                    (r.hour_started_at, r.species_id, r.clock_synced, r.confidence_band): (
                        r.detection_count
                    )
                    for r in (await session.execute(select(DetectionRollup))).scalars().all()
                }

            d_stay = dets[stale_ids[0]]
            d_cross = dets[stale_ids[1]]
            d_fresh = dets[fresh_id]

            assert (d_stay.started_at - rec_final.started_at).total_seconds() == pytest.approx(1.0)
            assert (d_stay.ended_at - d_stay.started_at).total_seconds() == pytest.approx(1.0)
            assert (d_cross.started_at - rec_final.started_at).total_seconds() == pytest.approx(5.0)
            assert (d_cross.ended_at - d_cross.started_at).total_seconds() == pytest.approx(3.0)
            assert (d_fresh.started_at - rec_final.started_at).total_seconds() == pytest.approx(4.0)
            assert (d_fresh.ended_at - d_fresh.started_at).total_seconds() == pytest.approx(2.0)

            h22 = datetime(2026, 12, 17, 22, 0, 0, tzinfo=UTC)
            h23 = datetime(2026, 12, 17, 23, 0, 0, tzinfo=UTC)
            assert rollups == {
                (h22, sp_blackbird.id, False, 9): 1,
                (h23, sp_robin.id, False, 8): 2,
            }
        finally:
            await engine.dispose()

    async def test_end_to_end_fake_clock_power_cut_through_indexer_coverage_and_measure_station(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """Rust-verified Recorder journal drives Indexer -> SQLite -> coverage & measure_station."""
        import importlib.util
        from zoneinfo import ZoneInfo

        from silvasonic.api.coverage import recording_coverage

        repo_root = Path(__file__).resolve().parents[4]
        spec = importlib.util.spec_from_file_location(
            "measure_station_rc5_e2e", repo_root / "scripts" / "measure_station.py"
        )
        assert spec is not None and spec.loader is not None
        measure_station_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(measure_station_mod)

        # Shared journal produced and byte-verified by the Rust Recorder test
        # `rc5_shared_power_cut_journal_fixture_matches_recorder_output`
        # (no hand-computed offset_s in Python).
        fixture_path = (
            Path(__file__).resolve().parents[1] / "fixtures" / "rc5_power_cut_journal.jsonl"
        )
        fixture_lines = fixture_path.read_text(encoding="utf-8").splitlines()
        assert len(fixture_lines) == 20

        engine = create_station_engine(station_db)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            ws_name = "mic-rc5-e2e"
            t_start = datetime(2026, 12, 17, 22, 28, 41, 560_000, tzinfo=UTC)
            mic = Microphone(
                hardware_id="hw-rc5-e2e",
                name="RC5 E2E Mic",
                serial_number="SN-RC5-E2E",
                model="UltraMic 384K EVO",
                connection_state="connected",
                enrollment_state="enrolled",
                enabled=True,
                first_seen_at=t_start,
                last_seen_at=t_start,
                hardware={},
                workspace_name=ws_name,
            )
            async with factory() as session:
                session.add(mic)
                await session.commit()

            # measure_station expects <workspace>/recorder/<ws_name>/...
            recorder_root = tmp_path / "recorder"
            ws_dir = recorder_root / ws_name
            raw_dir = ws_dir / "data" / "raw"
            raw_dir.mkdir(parents=True)
            jdir = ws_dir / "journal"
            jdir.mkdir(parents=True)
            jpath = jdir / "segments-2026-12-17.jsonl"

            def _deliver_lines(lines: list[str]) -> None:
                with jpath.open("a", encoding="utf-8") as fh:
                    for raw_line in lines:
                        parsed = json.loads(raw_line)
                        raw_name = parsed["files"]["raw"]["name"]
                        raw_size = int(parsed["files"]["raw"]["size_bytes"])
                        (raw_dir / raw_name).write_bytes(b"\x00" * raw_size)
                        fh.write(raw_line + "\n")

            # Phase 1+2 (lines 0..17): Run A (14 synced segments) + Run B seq 0..2 (unsynced)
            _deliver_lines(fixture_lines[:17])

            # Indexer Cycle 1 books Run A (synced) and Run B seq 0..2 (unsynced)
            state = indexer.IndexerState()
            async with factory() as session:
                r1 = await indexer.index_recordings(session, recorder_root, state=state)
            assert r1.new == 17
            # R5: uncorrected gap is not reported before clock_reanchor arrives
            assert r1.cross_run_gaps == []

            # Phase 3 (lines 17..20): Run B seq 3 (with Rust-emitted clock_reanchor) + seq 4..5
            _deliver_lines(fixture_lines[17:])

            # Indexer Cycle 2 books seq 3..5, retroactively corrects seq 0..2,
            # and reports the corrected cross-run gap once (R5)
            async with factory() as session:
                r2 = await indexer.index_recordings(session, recorder_root, state=state)
            assert r2.new == 3
            assert len(r2.cross_run_gaps) == 1
            assert r2.cross_run_gaps[0].gap_s == pytest.approx(33.43, abs=0.01)

            async with factory() as session:
                rows_b = (
                    (
                        await session.execute(
                            select(Recording)
                            .where(Recording.run_id == "145e560c")
                            .order_by(Recording.sequence)
                        )
                    )
                    .scalars()
                    .all()
                )
            assert [r.time_quality for r in rows_b] == [
                "corrected",
                "corrected",
                "corrected",
                "synced",
                "synced",
                "synced",
            ]
            assert rows_b[0].started_at == datetime(2026, 12, 17, 22, 31, 34, 990_000, tzinfo=UTC)
            assert rows_b[0].original_started_at == datetime(
                2026, 12, 17, 22, 28, 47, 114_000, tzinfo=UTC
            )

            # Reader 1: scripts/measure_station.py reports 1 restart & 33.4 s gap (not 7 restarts)
            ms_report = measure_station_mod.scan_streams(
                tmp_path,
                since=datetime(2026, 12, 17, 22, 28, 0, tzinfo=UTC).timestamp(),
                elapsed_s=300.0,
            )[f"{ws_name}/raw"]
            assert ms_report.segments == 20
            assert ms_report.restarts == 1
            assert ms_report.restart_gap_s == pytest.approx(33.4, abs=0.1)
            assert ms_report.lost_s == pytest.approx(0.0)

            # Reader 2: Station API coverage reports 1 gap (33.43 s) and exact 200.0 s recorded
            async with factory() as session:
                cov = await recording_coverage(
                    session,
                    bucket="hour",
                    start=t_start,
                    end=datetime(2026, 12, 17, 22, 32, 34, 990_000, tzinfo=UTC),
                    zone=ZoneInfo("UTC"),
                    microphone_ids=[mic.id],
                    now=datetime(2026, 12, 17, 23, 0, 0, tzinfo=UTC),
                )
            assert cov is not None and len(cov) == 1
            assert cov[0].recorded_s == pytest.approx(200.0, abs=0.01)
            assert cov[0].gap_count == 1
        finally:
            await engine.dispose()
