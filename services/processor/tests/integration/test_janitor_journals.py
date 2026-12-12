"""SQLite integration tests for closed-day segment journal pruning (Ruling E-3, R2)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.session import (
    _get_engine,
    _get_session_factory,
    create_station_engine,
)
from silvasonic.core.schemas.settings import StorageSettings
from silvasonic.processor import indexer, janitor
from silvasonic.processor.__main__ import ProcessorService
from silvasonic.processor.janitor import JanitorResult, RetentionMode, prune_closed_journals
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


def _journal_line(
    stem: str,
    *,
    started_at: str,
    run_id: str = "1a2b3c4d",
    sequence: int = 0,
    include_processed: bool = True,
) -> str:
    files: dict[str, Any] = {
        "raw": {
            "name": f"{stem}.flac",
            "sample_rate_hz": 384000,
            "channels": 1,
            "frames": 3840000,
            "size_bytes": 3921024,
            "sha256": "0123456789abcdef" * 4,
        }
    }
    if include_processed:
        files["processed"] = {
            "name": f"{stem}.flac",
            "sample_rate_hz": 48000,
            "channels": 1,
            "frames": 480000,
            "size_bytes": 412000,
            "sha256": "fedcba9876543210" * 4,
        }
    return (
        json.dumps(
            {
                "v": 1,
                "segment": stem,
                "run_id": run_id,
                "sequence": sequence,
                "started_at": started_at,
                "clock_synced": True,
                "frames_lost_before": 0,
                "files": files,
            },
            separators=(",", ":"),
        )
        + "\n"
    )


async def _seed_microphone(session: AsyncSession, name: str = "ultra-01") -> None:
    await session.execute(
        text(
            "INSERT INTO microphones (hardware_id, name, serial_number, model, hardware, "
            "workspace_name) VALUES (:hw, 'TestMic', :sn, 'TestMic', '{}', :ws) "
            "ON CONFLICT (hardware_id) DO NOTHING"
        ),
        {"hw": name, "sn": f"SN-{name}", "ws": name},
    )
    await session.commit()


@pytest.mark.integration
class TestClosedJournalPruningIntegration:
    """End-to-end SQLite verification of E-3 closed-day journal pruning."""

    @pytest.fixture(autouse=True)
    def setup_env(self, monkeypatch: pytest.MonkeyPatch, station_db: Path) -> None:
        _get_engine.cache_clear()
        _get_session_factory.cache_clear()
        monkeypatch.setenv("SILVASONIC_DB_PATH", str(station_db))

    async def test_index_retain_then_prune_closed_journal_on_real_sqlite(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """Full lifecycle: journal ingest -> retention deletes audio -> E-3 prunes journal."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        ws = "ultra-01"
        stem_old = "2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000"
        stem_recent = "2026-12-08T06-30-00Z_10s_1a2b3c4d_00000001"
        stem_today = "2026-12-12T06-30-00Z_10s_1a2b3c4d_00000002"
        now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

        try:
            async with factory() as session:
                await _seed_microphone(session, ws)

            jdir = tmp_path / ws / "journal"
            raw_dir = tmp_path / ws / "data" / "raw"
            proc_dir = tmp_path / ws / "data" / "processed"
            jdir.mkdir(parents=True)
            raw_dir.mkdir(parents=True)
            proc_dir.mkdir(parents=True)

            # Create files + daily journals for old (11d ago), recent (4d ago), today (0d ago)
            for day, stem, seq, started in (
                ("2026-12-01", stem_old, 0, "2026-12-01T06:30:00Z"),
                ("2026-12-08", stem_recent, 1, "2026-12-08T06:30:00Z"),
                ("2026-12-12", stem_today, 2, "2026-12-12T06:30:00Z"),
            ):
                (raw_dir / f"{stem}.flac").write_bytes(b"raw-flac")
                (proc_dir / f"{stem}.flac").write_bytes(b"proc-flac")
                (jdir / f"segments-{day}.jsonl").write_text(
                    _journal_line(stem, sequence=seq, started_at=started), encoding="utf-8"
                )
            # Also drop an unrelated foreign file in journal/
            foreign = jdir / "README.txt"
            foreign.write_text("forensic notes\n", encoding="utf-8")

            # Step 1: Index all three from journals
            async with factory() as session:
                idx = await indexer.index_recordings(
                    session, tmp_path, state=indexer.IndexerState()
                )
            assert idx.new == 3

            # Before retention deletes audio, even the 11-day-old journal MUST NOT be pruned
            async with factory() as session:
                r_before = await prune_closed_journals(session, tmp_path, now=now)
            assert r_before.pruned == 0
            assert r_before.kept_audio_on_disk == 1
            assert (jdir / "segments-2026-12-01.jsonl").exists()
            assert (raw_dir / f"{stem_old}.flac").exists()

            # Step 2: Run real Janitor retention (Housekeeping w/ fallbacks, batch=2)
            settings = StorageSettings(cleanup_batch_files=2)
            async with factory() as session:
                jr = await janitor.run_cleanup(
                    session,
                    tmp_path,
                    settings,
                    mode=RetentionMode.HOUSEKEEPING,
                    disk_pct=75.0,
                )
            assert jr.recordings_deleted == 2
            assert not (raw_dir / f"{stem_old}.flac").exists()
            assert not (proc_dir / f"{stem_old}.flac").exists()
            assert not (raw_dir / f"{stem_recent}.flac").exists()
            assert (raw_dir / f"{stem_today}.flac").exists()

            # Step 3: Run closed-day journal pruning
            async with factory() as session:
                r_after = await prune_closed_journals(session, tmp_path, now=now)

            # Old (>7d, indexed & deleted) -> pruned!
            assert r_after.pruned == 1
            assert not (jdir / "segments-2026-12-01.jsonl").exists()
            # Recent (4d, inside 7d buffer) -> kept even though its audio is deleted!
            assert (jdir / "segments-2026-12-08.jsonl").exists()
            # Today -> never pruned!
            assert (jdir / "segments-2026-12-12.jsonl").exists()
            # Foreign file -> untouched!
            assert foreign.exists()
            # Today's audio -> untouched!
            assert (raw_dir / f"{stem_today}.flac").exists()
            # Soft-deleted recordings row stays intact in SQLite
            async with factory() as session:
                rows = (await session.execute(select(Recording))).scalars().all()
            assert len(rows) == 3
        finally:
            await engine.dispose()

    async def test_keeps_old_journal_with_unindexed_or_live_segment_on_real_sqlite(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """Old journals with an unindexed segment or live recording are never pruned."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        ws = "ultra-01"
        now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

        try:
            async with factory() as session:
                await _seed_microphone(session, ws)

            jdir = tmp_path / ws / "journal"
            raw_dir = tmp_path / ws / "data" / "raw"
            jdir.mkdir(parents=True)
            raw_dir.mkdir(parents=True)

            # Journal A (2026-12-01): references an unindexed segment (never in DB)
            stem_unindexed = "2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000"
            j_unindexed = jdir / "segments-2026-12-01.jsonl"
            j_unindexed.write_text(
                _journal_line(
                    stem_unindexed, started_at="2026-12-01T06:30:00Z", include_processed=False
                ),
                encoding="utf-8",
            )

            # Journal B (2026-12-02): segment indexed, audio gone, but deleted_at IS NULL
            stem_live = "2026-12-02T06-30-00Z_10s_1a2b3c4d_00000001"
            (raw_dir / f"{stem_live}.flac").write_bytes(b"raw")
            j_live = jdir / "segments-2026-12-02.jsonl"
            j_live.write_text(
                _journal_line(
                    stem_live,
                    sequence=1,
                    started_at="2026-12-02T06:30:00Z",
                    include_processed=False,
                ),
                encoding="utf-8",
            )
            async with factory() as session:
                await indexer.index_recordings(session, tmp_path, state=indexer.IndexerState())
            (raw_dir / f"{stem_live}.flac").unlink()

            async with factory() as session:
                result = await prune_closed_journals(session, tmp_path, now=now)

            assert result.pruned == 0
            assert result.kept_unindexed == 1
            assert result.kept_not_deleted == 1
            assert j_unindexed.exists()
            assert j_live.exists()
        finally:
            await engine.dispose()

    async def test_processor_janitor_cycle_prunes_journals_even_when_idle(
        self, station_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ProcessorService._run_janitor_cycle prunes closed old journals even in IDLE mode."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        ws = "ultra-01"
        stem = "2025-01-01T06-30-00Z_10s_1a2b3c4d_00000000"

        try:
            async with factory() as session:
                await _seed_microphone(session, ws)

            jdir = tmp_path / ws / "journal"
            raw_dir = tmp_path / ws / "data" / "raw"
            jdir.mkdir(parents=True)
            raw_dir.mkdir(parents=True)
            (raw_dir / f"{stem}.flac").write_bytes(b"raw")
            jpath = jdir / "segments-2025-01-01.jsonl"
            jpath.write_text(
                _journal_line(stem, started_at="2025-01-01T06:30:00Z", include_processed=False),
                encoding="utf-8",
            )
            async with factory() as session:
                await indexer.index_recordings(session, tmp_path, state=indexer.IndexerState())
                await session.execute(
                    text(
                        "UPDATE recordings SET deleted_at = 1, deletion_reason = 'retention' "
                        "WHERE raw_path = :p"
                    ),
                    {"p": f"{ws}/data/raw/{stem}.flac"},
                )
                await session.commit()
            (raw_dir / f"{stem}.flac").unlink()

            monkeypatch.setenv("SILVASONIC_RECORDINGS_DIR", str(tmp_path))
            svc = ProcessorService()
            with patch(
                "silvasonic.processor.__main__.janitor.run_cleanup_safe",
                new_callable=AsyncMock,
                return_value=JanitorResult(mode=RetentionMode.IDLE, disk_usage_percent=20.0),
            ):
                await svc._run_janitor_cycle(MagicMock())

            assert not jpath.exists()
        finally:
            await engine.dispose()
