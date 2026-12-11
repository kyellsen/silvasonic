"""Integration tests for the Janitor module.

Uses the shared ``station_db`` Testcontainer fixture (conftest.py)
to verify the full Janitor cycle against a real database:
- Correct SQL query execution per retention mode
- Soft-delete pattern (physical file removal + ``deleted_at``/``deletion_reason``)
- Cloud-Sync-Fallback: cloud_sync module off → skip ``uploaded_at`` condition
- Batch-size enforcement against real DB
- Mode-specific file preservation guarantees
"""

from __future__ import annotations

import os
import uuid
import wave
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.core.database.session import (
    _get_engine,
    _get_session_factory,
    create_station_engine,
    dispose_default_engine,
)
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas.settings import StorageSettings
from silvasonic.processor.janitor import (
    RetentionMode,
    enabled_analyzers,
    find_deletable,
    run_cleanup,
)
from silvasonic.test_utils.analysis_models import TEST_MODEL_ID, add_test_model
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

pytestmark = [pytest.mark.integration]

# NOTE(testing.md §5.3 exception): get_disk_usage patches host-level I/O
# (shutil.disk_usage) which cannot be controlled in CI containers.
# This is NOT a database mock and therefore not forbidden by the
# integration test rules.  See: docs/development/testing.md §5.1.


def _create_wav(path: Path, *, duration_s: float = 1.0, sample_rate_hz: int = 48000) -> None:
    """Create a minimal valid WAV file for testing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_s * sample_rate_hz)
    with wave.open(str(path), "w") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(b"\x00\x00" * n_frames)


#: When the seeded recordings were uploaded (or deleted).
UPLOADED_AT = datetime(2026, 6, 1, tzinfo=UTC)

#: ``analysis_state`` of a recording BirdNET has finished (schemas/analysis.py).
ANALYSED_SQL = (
    """'{"birdnet": {"state": "done", "reason": null, """
    """"finished_at": "2026-01-01T00:00:00Z", "detection_count": 0}}'"""
)


async def _seed_microphone(factory: async_sessionmaker[Any], hardware_id: str) -> None:
    """Insert a test microphone row (FK constraint for recordings)."""
    async with factory() as session:
        await session.execute(
            text("""
                INSERT INTO microphones (hardware_id, name, serial_number, model, hardware)
                VALUES (:hw, 'TestMic', :sn, 'TestMic', '{}')
                ON CONFLICT (hardware_id) DO NOTHING
            """),
            {"hw": hardware_id, "sn": f"SN-{hardware_id}"},
        )
        await session.commit()


async def _seed_recording(
    factory: async_sessionmaker[Any],
    *,
    hardware_id: str,
    raw_path: str,
    processed_path: str,
    uploaded_at: datetime | None = None,
    analysis_state_sql: str = "'{}'",
    deleted_at: datetime | None = None,
    started_at: datetime,
) -> uuid.UUID:
    """Insert a recording row and return its ID."""
    async with factory() as session:
        result = await session.execute(
            text(f"""
                INSERT INTO recordings (
                    started_at, microphone_id, raw_path, processed_path,
                    duration_s, sample_rate_hz, raw_size_bytes, processed_size_bytes,
                    uploaded_at, deleted_at, analysis_state
                ) VALUES (
                    :started_at,
                    (SELECT id FROM microphones WHERE hardware_id = :hardware_id),
                    :raw_path, :processed_path,
                    3.0, 48000, 288000, 288000,
                    :uploaded_at, :deleted_at,
                    {analysis_state_sql}
                )
                RETURNING id
            """),
            {
                "started_at": started_at,
                "hardware_id": hardware_id,
                "raw_path": raw_path,
                "processed_path": processed_path,
                "uploaded_at": uploaded_at,
                "deleted_at": deleted_at,
            },
        )
        row = result.fetchone()
        assert row is not None
        await session.commit()
        return row[0]


async def _deletion(factory: async_sessionmaker[Any], rec_id: uuid.UUID) -> str | None:
    """Return the recording's ``deletion_reason`` (``None`` = not deleted).

    Also asserts that ``deleted_at`` and ``deletion_reason`` are set together.
    """
    async with factory() as session:
        row = (
            await session.execute(
                text("SELECT deleted_at, deletion_reason FROM recordings WHERE id = :id"),
                {"id": rec_id},
            )
        ).one()
    assert (row[0] is None) == (row[1] is None)
    return row[1]


async def _seed_detection(
    factory: async_sessionmaker[Any],
    *,
    recording_id: uuid.UUID,
    analyzer: str = "birdnet",
    clip_path: str = "clips/test.wav",
) -> None:
    """Insert a detection row referencing a recording."""
    async with factory() as session:
        await add_test_model(session)
        await session.execute(
            text("""
                INSERT INTO detections (
                    started_at, ended_at, recording_id, analyzer, model_id, label, confidence,
                    clip_path, details
                ) VALUES (
                    :now_us,
                    :now_us + 3000000,
                    :recording_id,
                    :analyzer,
                    :model_id,
                    'TestLabel',
                    0.9,
                    :clip_path,
                    '{}'
                )
            """),
            {
                "now_us": to_epoch_us(datetime.now(UTC)),
                "recording_id": recording_id,
                "analyzer": analyzer,
                "model_id": TEST_MODEL_ID,
                "clip_path": clip_path,
            },
        )
        await session.commit()


async def _enable_upload_config(
    factory: async_sessionmaker[Any], *, remote_type: str | None = "sftp"
) -> None:
    """Simulate the cloud_sync module switched on, with a target unless ``remote_type`` is None."""
    async with factory() as session:
        await session.execute(
            text("""
                INSERT INTO modules (id, enabled) VALUES ('cloud_sync', true)
                ON CONFLICT (id) DO UPDATE SET enabled = true
            """)
        )
        await session.execute(
            text("""
                INSERT INTO settings (section, value)
                VALUES ('sync', json_object('remote_type', :remote_type))
                ON CONFLICT (section)
                DO UPDATE SET value = json_set(value, '$.remote_type', :remote_type)
            """),
            {"remote_type": remote_type},
        )
        await session.commit()


async def _disable_upload_config(factory: async_sessionmaker[Any]) -> None:
    """Simulate the cloud_sync module switched off."""
    async with factory() as session:
        await session.execute(
            text("""
                INSERT INTO modules (id, enabled) VALUES ('cloud_sync', false)
                ON CONFLICT (id) DO UPDATE SET enabled = false
            """)
        )
        await session.commit()


async def _set_birdnet(factory: async_sessionmaker[Any], *, enabled: bool) -> None:
    """Switch the BirdNET analyzer module on or off."""
    async with factory() as session:
        await session.execute(
            text("""
                INSERT INTO modules (id, enabled) VALUES ('birdnet', :enabled)
                ON CONFLICT (id) DO UPDATE SET enabled = :enabled
            """),
            {"enabled": enabled},
        )
        await session.commit()


@pytest.fixture(autouse=True)
async def _analyzer_enabled(station_db: Path) -> None:
    """Switch the BirdNET analyzer on before each test, as on a station.

    Without an enabled analyzer module the janitor's analysis fallback (N-07)
    lets Housekeeping delete recordings whatever their analysis state.
    """
    engine = create_station_engine(station_db)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    await _set_birdnet(factory, enabled=True)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestJanitorIntegration:
    """Janitor integration tests with real PostgreSQL (shared station_db)."""

    @pytest.fixture(autouse=True)
    def setup_env(self, monkeypatch: pytest.MonkeyPatch, station_db: Path) -> None:
        """Inject testcontainer DB credentials into environment."""
        _get_engine.cache_clear()
        _get_session_factory.cache_clear()
        monkeypatch.setenv("SILVASONIC_DB_PATH", str(station_db))

    async def test_housekeeping_deletes_correct_files(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """75% disk + Cloud Sync → only uploaded+analyzed files deleted."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        await _seed_microphone(factory, "hk-mic")
        await _enable_upload_config(factory)

        # File 1: uploaded + fully analyzed → should be deleted
        del_proc = tmp_path / "hk-mic" / "data" / "processed" / "uploaded.wav"
        del_raw = tmp_path / "hk-mic" / "data" / "raw" / "uploaded.wav"
        _create_wav(del_proc)
        _create_wav(del_raw)
        del_id = await _seed_recording(
            factory,
            hardware_id="hk-mic",
            raw_path="hk-mic/data/raw/uploaded.wav",
            processed_path="hk-mic/data/processed/uploaded.wav",
            uploaded_at=UPLOADED_AT,
            analysis_state_sql=ANALYSED_SQL,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

        # File 2: not uploaded → should be preserved
        kept_proc = tmp_path / "hk-mic" / "data" / "processed" / "kept.wav"
        kept_raw = tmp_path / "hk-mic" / "data" / "raw" / "kept.wav"
        _create_wav(kept_proc)
        _create_wav(kept_raw)
        kept_id = await _seed_recording(
            factory,
            hardware_id="hk-mic",
            raw_path="hk-mic/data/raw/kept.wav",
            processed_path="hk-mic/data/processed/kept.wav",
            started_at=datetime(2026, 1, 2, tzinfo=UTC),
        )

        settings = StorageSettings()
        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=75.0):
            async with factory() as session:
                result = await run_cleanup(session, tmp_path, settings)

        assert result.mode == RetentionMode.HOUSEKEEPING
        assert result.recordings_deleted == 1
        assert result.cloud_sync_fallback is False
        assert not del_proc.exists()
        assert kept_proc.exists()

        # Verify DB: soft-delete flag
        async with factory() as session:
            row_del = await session.execute(
                text("SELECT deleted_at IS NOT NULL FROM recordings WHERE id = :id"), {"id": del_id}
            )
            assert bool(row_del.scalar()) is True
            row_kept = await session.execute(
                text("SELECT deleted_at IS NOT NULL FROM recordings WHERE id = :id"),
                {"id": kept_id},
            )
            assert bool(row_kept.scalar()) is False

        # The Janitor records why: retention
        assert await _deletion(factory, del_id) == "retention"
        assert await _deletion(factory, kept_id) is None

        await engine.dispose()

    async def test_housekeeping_skips_failed_analysis(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """A recording whose analysis failed is not 'fully analysed' for housekeeping."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await _seed_microphone(factory, "hkf-mic")
        await _disable_upload_config(factory)

        proc = tmp_path / "hkf-mic" / "data" / "processed" / "failed.wav"
        _create_wav(proc)
        rec_id = await _seed_recording(
            factory,
            hardware_id="hkf-mic",
            raw_path="hkf-mic/data/raw/failed.wav",
            processed_path="hkf-mic/data/processed/failed.wav",
            analysis_state_sql=(
                """'{"birdnet": {"state": "failed", "reason": "error", """
                """"finished_at": "2026-01-01T00:00:00Z", "detection_count": null}}'"""
            ),
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=75.0):
            async with factory() as session:
                result = await run_cleanup(session, tmp_path, StorageSettings())

        assert result.recordings_deleted == 0
        assert proc.exists()
        assert await _deletion(factory, rec_id) is None

        await engine.dispose()

    async def test_housekeeping_keeps_recording_under_analysis(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """A recording an enabled analyzer is still working on is not finished."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await _seed_microphone(factory, "hkf-mic")
        await _disable_upload_config(factory)

        proc = tmp_path / "hkf-mic" / "data" / "processed" / "running.wav"
        _create_wav(proc)
        rec_id = await _seed_recording(
            factory,
            hardware_id="hkf-mic",
            raw_path="hkf-mic/data/raw/running.wav",
            processed_path="hkf-mic/data/processed/running.wav",
            analysis_state_sql=(
                """'{"birdnet": {"state": "running", "claimed_at": "2026-01-01T00:00:00Z"}}'"""
            ),
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=75.0):
            async with factory() as session:
                result = await run_cleanup(session, tmp_path, StorageSettings())

        assert result.recordings_deleted == 0
        assert proc.exists()
        assert await _deletion(factory, rec_id) is None

        await engine.dispose()

    async def test_housekeeping_analysis_fallback_without_analyzer(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """N-07: with no analyzer switched on, Housekeeping deletes unanalysed recordings."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await _seed_microphone(factory, "hkn-mic")
        await _disable_upload_config(factory)
        await _set_birdnet(factory, enabled=False)

        proc = tmp_path / "hkn-mic" / "data" / "processed" / "unanalysed.wav"
        _create_wav(proc)
        rec_id = await _seed_recording(
            factory,
            hardware_id="hkn-mic",
            raw_path="hkn-mic/data/raw/unanalysed.wav",
            processed_path="hkn-mic/data/processed/unanalysed.wav",
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=75.0):
            async with factory() as session:
                result = await run_cleanup(session, tmp_path, StorageSettings())

        assert result.recordings_deleted == 1
        assert not proc.exists()
        assert await _deletion(factory, rec_id) is not None

        await engine.dispose()

    async def test_housekeeping_deletes_worker_clips(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """75% disk + Cloud Sync → uploaded files deleted AND associated clips removed."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        await _seed_microphone(factory, "hk2-mic")
        await _enable_upload_config(factory)

        # 1. Provide recording
        del_proc = tmp_path / "hk2-mic" / "data" / "processed" / "uploaded.wav"
        del_raw = tmp_path / "hk2-mic" / "data" / "raw" / "uploaded.wav"
        _create_wav(del_proc)
        _create_wav(del_raw)

        # 2. Provide the associated worker clip
        # tmp_path represents the workspace_root (/data in container)
        # Therefore: tmp_path / "birdnet" / "clips" / "mock.wav"
        worker = "birdnet"
        clip_path = "clips/mock.wav"
        physical_clip = tmp_path / worker / clip_path
        _create_wav(physical_clip)

        rec_id = await _seed_recording(
            factory,
            hardware_id="hk2-mic",
            raw_path="hk2-mic/data/raw/uploaded.wav",
            processed_path="hk2-mic/data/processed/uploaded.wav",
            uploaded_at=UPLOADED_AT,
            analysis_state_sql=ANALYSED_SQL,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

        # 3. Associate clip with recording
        await _seed_detection(
            factory,
            recording_id=rec_id,
            analyzer=worker,
            clip_path=clip_path,
        )

        settings = StorageSettings()
        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=75.0):
            async with factory() as session:
                # We need to simulate the execution environment of `run_cleanup`
                # which gets the recordings directory (tmp_path / "recorder")
                # Wait, the recordings_dir passed here is just `tmp_path`.
                # If we pass `tmp_path` as recordings_dir, then `recordings_dir.parent`
                # will be the parent of `tmp_path`, which breaks `delete_worker_clips`.
                # So we simulate the directory layout better:
                # `workspace_root` = tmp_path
                # `recordings_dir` = tmp_path / "recorder"
                pass  # Done outside the context manager to avoid deep nesting

        # Create recordings dir properly inside tmp_path for accurate relative paths
        recordings_dir = tmp_path / "recorder"

        # Re-create files inside recordings_dir as expected by delete_files logic
        # which appends `hk2-mic/data...` to `recordings_dir`
        del_proc = recordings_dir / "hk2-mic" / "data" / "processed" / "uploaded.wav"
        del_raw = recordings_dir / "hk2-mic" / "data" / "raw" / "uploaded.wav"
        _create_wav(del_proc)
        _create_wav(del_raw)

        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=75.0):
            async with factory() as session:
                result = await run_cleanup(session, recordings_dir, settings)

        assert result.mode == RetentionMode.HOUSEKEEPING
        assert result.recordings_deleted == 1

        # Assert underlying files are gone
        assert not del_proc.exists()
        assert not del_raw.exists()

        # Assert clip is physically gone
        assert not physical_clip.exists()

        # Assert DB nullification
        async with factory() as session:
            row_clip = await session.execute(
                text("SELECT clip_path FROM detections WHERE recording_id = :id"), {"id": rec_id}
            )
            assert row_clip.scalar() is None

        await engine.dispose()

    async def test_housekeeping_cloud_sync_fallback(self, station_db: Path, tmp_path: Path) -> None:
        """75% disk + NO Cloud Sync → 'uploaded' condition skipped, fallback active."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        await _disable_upload_config(factory)
        await _seed_microphone(factory, "fb-mic")

        # File: not uploaded, but fully analyzed → should be deleted in fallback
        proc = tmp_path / "fb-mic" / "data" / "processed" / "analyzed.wav"
        raw = tmp_path / "fb-mic" / "data" / "raw" / "analyzed.wav"
        _create_wav(proc)
        _create_wav(raw)
        rec_id = await _seed_recording(
            factory,
            hardware_id="fb-mic",
            raw_path="fb-mic/data/raw/analyzed.wav",
            processed_path="fb-mic/data/processed/analyzed.wav",
            analysis_state_sql=ANALYSED_SQL,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

        settings = StorageSettings()
        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=75.0):
            async with factory() as session:
                result = await run_cleanup(session, tmp_path, settings)

        assert result.mode == RetentionMode.HOUSEKEEPING
        assert result.cloud_sync_fallback is True
        assert result.recordings_deleted == 1
        assert not proc.exists()

        # Verify soft-delete
        async with factory() as session:
            row = await session.execute(
                text("SELECT deleted_at IS NOT NULL FROM recordings WHERE id = :id"), {"id": rec_id}
            )
            assert bool(row.scalar()) is True

        await engine.dispose()

    async def test_defensive_deletes_uploaded_only(self, station_db: Path, tmp_path: Path) -> None:
        """85% disk + Cloud Sync → uploaded files deleted even without analysis."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        await _seed_microphone(factory, "def-mic")
        await _enable_upload_config(factory)

        proc = tmp_path / "def-mic" / "data" / "processed" / "uploaded_no_analysis.wav"
        raw = tmp_path / "def-mic" / "data" / "raw" / "uploaded_no_analysis.wav"
        _create_wav(proc)
        _create_wav(raw)
        rec_id = await _seed_recording(
            factory,
            hardware_id="def-mic",
            raw_path="def-mic/data/raw/uploaded_no_analysis.wav",
            processed_path="def-mic/data/processed/uploaded_no_analysis.wav",
            uploaded_at=UPLOADED_AT,
            started_at=datetime(2026, 2, 1, tzinfo=UTC),
        )

        settings = StorageSettings()
        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=85.0):
            async with factory() as session:
                result = await run_cleanup(session, tmp_path, settings)

        assert result.mode == RetentionMode.DEFENSIVE
        assert result.recordings_deleted >= 1
        assert not proc.exists()

        # Verify soft-delete in DB
        async with factory() as session:
            row = await session.execute(
                text("SELECT deleted_at IS NOT NULL FROM recordings WHERE id = :id"), {"id": rec_id}
            )
            assert bool(row.scalar()) is True

        await engine.dispose()

    async def test_defensive_with_cloud_sync_target_preserves_unuploaded(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """Cloud sync on with a target → Defensive mode deletes only uploaded recordings."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        await _seed_microphone(factory, "def-keep-mic")
        await _enable_upload_config(factory, remote_type="sftp")

        recordings_dir = tmp_path / "recorder"
        specs = [
            ("older_unuploaded.flac", None, datetime(2026, 2, 1, tzinfo=UTC)),
            ("middle_uploaded.flac", UPLOADED_AT, datetime(2026, 2, 2, tzinfo=UTC)),
            ("newer_unuploaded.flac", None, datetime(2026, 2, 3, tzinfo=UTC)),
        ]
        seeded: dict[str, tuple[uuid.UUID, Path, Path]] = {}
        for filename, uploaded_at, started_at in specs:
            raw = recordings_dir / "def-keep-mic" / "data" / "raw" / filename
            proc = recordings_dir / "def-keep-mic" / "data" / "processed" / filename
            _create_wav(raw)
            _create_wav(proc)
            rec_id = await _seed_recording(
                factory,
                hardware_id="def-keep-mic",
                raw_path=f"def-keep-mic/data/raw/{filename}",
                processed_path=f"def-keep-mic/data/processed/{filename}",
                uploaded_at=uploaded_at,
                started_at=started_at,
            )
            seeded[filename] = (rec_id, raw, proc)

        settings = StorageSettings(
            warning_percent=1.0,
            critical_percent=2.0,
            emergency_percent=100.0,
            cleanup_batch_files=5,
        )
        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=57.8):
            async with factory() as session:
                result = await run_cleanup(session, recordings_dir, settings)
            async with factory() as session:
                second = await run_cleanup(session, recordings_dir, settings)

        assert result.mode == RetentionMode.DEFENSIVE
        assert result.cloud_sync_fallback is False
        assert result.recordings_deleted == 1
        assert second.mode == RetentionMode.DEFENSIVE
        assert second.cloud_sync_fallback is False
        assert second.recordings_deleted == 0

        up_id, up_raw, up_proc = seeded["middle_uploaded.flac"]
        assert not up_raw.exists()
        assert not up_proc.exists()
        assert await _deletion(factory, up_id) == "retention"

        for kept_name in ("older_unuploaded.flac", "newer_unuploaded.flac"):
            kept_id, kept_raw, kept_proc = seeded[kept_name]
            assert kept_raw.exists(), f"{kept_name} raw file was deleted"
            assert kept_proc.exists(), f"{kept_name} processed file was deleted"
            assert await _deletion(factory, kept_id) is None

        await engine.dispose()

    async def test_defensive_cloud_sync_fallback(self, station_db: Path, tmp_path: Path) -> None:
        """85% disk + NO Cloud Sync → all non-deleted recordings eligible."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        await _disable_upload_config(factory)
        await _seed_microphone(factory, "dfb-mic")

        proc = tmp_path / "dfb-mic" / "data" / "processed" / "not_uploaded.wav"
        raw = tmp_path / "dfb-mic" / "data" / "raw" / "not_uploaded.wav"
        _create_wav(proc)
        _create_wav(raw)
        rec_id = await _seed_recording(
            factory,
            hardware_id="dfb-mic",
            raw_path="dfb-mic/data/raw/not_uploaded.wav",
            processed_path="dfb-mic/data/processed/not_uploaded.wav",
            started_at=datetime(2026, 3, 1, tzinfo=UTC),
        )

        settings = StorageSettings()
        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=85.0):
            async with factory() as session:
                result = await run_cleanup(session, tmp_path, settings)

        assert result.mode == RetentionMode.DEFENSIVE
        assert result.cloud_sync_fallback is True
        assert result.recordings_deleted == 1
        assert not proc.exists()

        # Verify soft-delete
        async with factory() as session:
            row = await session.execute(
                text("SELECT deleted_at IS NOT NULL FROM recordings WHERE id = :id"), {"id": rec_id}
            )
            assert bool(row.scalar()) is True

        await engine.dispose()

    async def test_defensive_fallback_when_module_on_without_target(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """Module on, no ``remote_type``: nothing will ever settle, so nothing waits for it."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        await _enable_upload_config(factory, remote_type=None)
        await _seed_microphone(factory, "nt-mic")

        proc = tmp_path / "nt-mic" / "data" / "processed" / "no_target.wav"
        raw = tmp_path / "nt-mic" / "data" / "raw" / "no_target.wav"
        _create_wav(proc)
        _create_wav(raw)
        await _seed_recording(
            factory,
            hardware_id="nt-mic",
            raw_path="nt-mic/data/raw/no_target.wav",
            processed_path="nt-mic/data/processed/no_target.wav",
            started_at=datetime(2026, 3, 1, tzinfo=UTC),
        )

        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=85.0):
            async with factory() as session:
                result = await run_cleanup(session, tmp_path, StorageSettings())

        assert result.mode == RetentionMode.DEFENSIVE
        assert result.cloud_sync_fallback is True
        assert result.recordings_deleted == 1
        assert not proc.exists()

        await engine.dispose()

    async def test_panic_deletes_oldest(self, station_db: Path, tmp_path: Path) -> None:
        """95% disk → oldest file deleted first, newer file preserved (batch_size=1)."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        await _seed_microphone(factory, "panic-mic")

        old_proc = tmp_path / "panic-mic" / "data" / "processed" / "old.wav"
        old_raw = tmp_path / "panic-mic" / "data" / "raw" / "old.wav"
        _create_wav(old_proc)
        _create_wav(old_raw)
        old_id = await _seed_recording(
            factory,
            hardware_id="panic-mic",
            raw_path="panic-mic/data/raw/old.wav",
            processed_path="panic-mic/data/processed/old.wav",
            started_at=datetime(2025, 1, 1, tzinfo=UTC),
        )

        new_proc = tmp_path / "panic-mic" / "data" / "processed" / "new.wav"
        new_raw = tmp_path / "panic-mic" / "data" / "raw" / "new.wav"
        _create_wav(new_proc)
        _create_wav(new_raw)
        new_id = await _seed_recording(
            factory,
            hardware_id="panic-mic",
            raw_path="panic-mic/data/raw/new.wav",
            processed_path="panic-mic/data/processed/new.wav",
            started_at=datetime(2026, 12, 1, tzinfo=UTC),
        )

        settings = StorageSettings(cleanup_batch_files=1)
        # After the first batch the disk is below every threshold
        with patch("silvasonic.processor.janitor.get_disk_usage", side_effect=[95.0, 50.0]):
            async with factory() as session:
                result = await run_cleanup(session, tmp_path, settings)

        assert result.mode == RetentionMode.PANIC
        assert result.recordings_deleted == 1
        assert not old_proc.exists()  # Oldest deleted first
        assert new_proc.exists()  # Newer preserved (batch_size=1)

        # Verify soft-delete flags
        async with factory() as session:
            row_old = await session.execute(
                text("SELECT deleted_at IS NOT NULL FROM recordings WHERE id = :id"), {"id": old_id}
            )
            assert bool(row_old.scalar()) is True
            row_new = await session.execute(
                text("SELECT deleted_at IS NOT NULL FROM recordings WHERE id = :id"), {"id": new_id}
            )
            assert bool(row_new.scalar()) is False

        await engine.dispose()

    async def test_panic_deletes_batch_after_batch(self, station_db: Path, tmp_path: Path) -> None:
        """Panic with batch_size=2 deletes all 5 recordings in 3 short transactions."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        await _seed_microphone(factory, "batch-mic")

        for i in range(5):
            proc = tmp_path / "batch-mic" / "data" / "processed" / f"seg_{i:02d}.wav"
            raw = tmp_path / "batch-mic" / "data" / "raw" / f"seg_{i:02d}.wav"
            _create_wav(proc)
            _create_wav(raw)
            await _seed_recording(
                factory,
                hardware_id="batch-mic",
                raw_path=f"batch-mic/data/raw/seg_{i:02d}.wav",
                processed_path=f"batch-mic/data/processed/seg_{i:02d}.wav",
                started_at=datetime(2026, 1, i + 1, tzinfo=UTC),
            )

        settings = StorageSettings(cleanup_batch_files=2)
        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=95.0):
            async with factory() as session:
                result = await run_cleanup(session, tmp_path, settings)

        assert result.mode == RetentionMode.PANIC
        assert (result.recordings_deleted, result.batches) == (5, 3)

        # Verify all 5 rows soft-deleted, none remaining
        async with factory() as session:
            deleted_count = await session.execute(
                text("""
                    SELECT COUNT(*) FROM recordings
                    WHERE deleted_at IS NOT NULL AND microphone_id =
                        (SELECT id FROM microphones WHERE hardware_id = 'batch-mic')
                """)
            )
            assert deleted_count.scalar() == 5
            remaining_count = await session.execute(
                text("""
                    SELECT COUNT(*) FROM recordings
                    WHERE deleted_at IS NULL AND microphone_id =
                        (SELECT id FROM microphones WHERE hardware_id = 'batch-mic')
                """)
            )
            assert remaining_count.scalar() == 0

        await engine.dispose()

    async def test_panic_filesystem_fallback(self, tmp_path: Path) -> None:
        """Filesystem mtime-based cleanup when DB is unavailable."""
        import os

        from silvasonic.processor.janitor import panic_filesystem_fallback

        sensor_dir = tmp_path / "fb-mic" / "data" / "processed"
        sensor_dir.mkdir(parents=True)

        for i, name in enumerate(["old.wav", "newer.wav"]):
            f = sensor_dir / name
            f.write_bytes(b"\x00" * 100)
            os.utime(f, (1000 + i * 1000, 1000 + i * 1000))

        deleted = await panic_filesystem_fallback(tmp_path, batch_size=1)
        assert deleted == 1
        assert not (sensor_dir / "old.wav").exists()
        assert (sensor_dir / "newer.wav").exists()

    async def test_already_deleted_not_redeleted(self, station_db: Path, tmp_path: Path) -> None:
        """Rows with deleted_at set are not picked up for deletion."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        await _seed_microphone(factory, "skip-mic")

        await _seed_recording(
            factory,
            hardware_id="skip-mic",
            raw_path="skip-mic/data/raw/already_gone.wav",
            processed_path="skip-mic/data/processed/already_gone.wav",
            deleted_at=UPLOADED_AT,
            started_at=datetime(2025, 1, 1, tzinfo=UTC),
        )

        settings = StorageSettings()
        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=95.0):
            async with factory() as session:
                result = await run_cleanup(session, tmp_path, settings)

        assert result.mode == RetentionMode.PANIC
        assert result.recordings_deleted == 0

        await engine.dispose()

    async def test_partial_deletion_failure_does_not_abort_soft_delete(
        self, station_db: Path, tmp_path: Path
    ) -> None:
        """Partial deletion failure ensures DB strictly limits updates to successful unlinks."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        await _seed_microphone(factory, "partial-mic")
        await _enable_upload_config(factory)

        recordings_dir = tmp_path / "recorder"

        # 1. Provide recording (raw & processed)
        proc = recordings_dir / "partial-mic" / "data" / "processed" / "uploaded.wav"
        raw = recordings_dir / "partial-mic" / "data" / "raw" / "uploaded.wav"
        _create_wav(proc)
        _create_wav(raw)

        # 2. Provide TWO associated worker clips
        worker = "birdnet"
        clip_path_success = "clips/success.wav"
        clip_path_fail = "clips/fail.wav"

        physical_clip_success = tmp_path / worker / clip_path_success
        _create_wav(physical_clip_success)

        physical_clip_fail = tmp_path / worker / clip_path_fail
        _create_wav(physical_clip_fail)

        rec_id = await _seed_recording(
            factory,
            hardware_id="partial-mic",
            raw_path="partial-mic/data/raw/uploaded.wav",
            processed_path="partial-mic/data/processed/uploaded.wav",
            uploaded_at=UPLOADED_AT,
            analysis_state_sql=ANALYSED_SQL,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

        await _seed_detection(
            factory, recording_id=rec_id, analyzer=worker, clip_path=clip_path_success
        )
        await _seed_detection(
            factory, recording_id=rec_id, analyzer=worker, clip_path=clip_path_fail
        )

        original_unlink = Path.unlink

        def _mock_unlink(self_path: Path, *args: Any, **kwargs: Any) -> None:
            if "fail.wav" in str(self_path):
                raise PermissionError("Mock failure for fail.wav")
            original_unlink(self_path, *args, **kwargs)

        settings = StorageSettings()

        with (
            patch("silvasonic.processor.janitor.get_disk_usage", return_value=75.0),
            patch.object(Path, "unlink", side_effect=_mock_unlink, autospec=True),
        ):
            async with factory() as session:
                result = await run_cleanup(session, recordings_dir, settings)

        assert result.mode == RetentionMode.HOUSEKEEPING
        assert result.recordings_deleted == 1
        assert result.errors == 1

        # Assert successful clip is gone
        assert not physical_clip_success.exists()
        # Assert failed clip remains
        assert physical_clip_fail.exists()

        # Assert DB strictly limited NULL updates to successful clips
        async with factory() as session:
            rows = await session.execute(
                text("SELECT clip_path FROM detections WHERE recording_id = :id"), {"id": rec_id}
            )
            clip_paths = [row[0] for row in rows.fetchall()]

            assert clip_path_fail in clip_paths
            assert None in clip_paths
            assert clip_path_success not in clip_paths

            row_rec = await session.execute(
                text("SELECT deleted_at IS NOT NULL FROM recordings WHERE id = :id"), {"id": rec_id}
            )
            assert bool(row_rec.scalar()) is True

        await engine.dispose()


def _state_sql(**states: str) -> str:
    """An ``analysis_state`` SQL literal with one entry per analyzer, e.g. ``birdnet="done"``."""
    entries = ", ".join(
        f'"{analyzer}": {{"state": "{state}", "finished_at": "2026-01-01T00:00:00Z"}}'
        for analyzer, state in states.items()
    )
    return f"'{{{entries}}}'"


class TestFullyAnalysed:
    """Housekeeping deletes a recording once every enabled analyzer is finished with it."""

    @pytest.fixture(autouse=True)
    def _two_analyzers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Two analyzers, as a station with BirdNET and the bat worker has."""
        monkeypatch.setattr("silvasonic.processor.janitor.ANALYZER_MODULES", ("bats", "birdnet"))

    async def _housekeeping_deletable(
        self, station_db: Path, *, bats: bool, states: dict[str, str]
    ) -> list[str]:
        """Seed one recording per ``name: analysis_state SQL`` and return the deletable names."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            await session.execute(
                text("""
                    INSERT INTO modules (id, enabled) VALUES ('bats', :on)
                    ON CONFLICT (id) DO UPDATE SET enabled = :on
                """),
                {"on": bats},
            )
            await session.commit()
        await _seed_microphone(factory, "fa-mic")
        for day, (name, state_sql) in enumerate(states.items(), start=1):
            await _seed_recording(
                factory,
                hardware_id="fa-mic",
                raw_path=f"fa-mic/data/raw/{name}.wav",
                processed_path=f"fa-mic/data/processed/{name}.wav",
                analysis_state_sql=state_sql,
                started_at=datetime(2026, 1, day, tzinfo=UTC),
            )
        async with factory() as session:
            analyzers = await enabled_analyzers(session)
            rows = await find_deletable(
                session,
                RetentionMode.HOUSEKEEPING,
                50,
                cloud_sync_active=False,
                analyzers=analyzers,
            )
        await engine.dispose()
        return sorted(Path(row.raw_path).stem for row in rows)

    async def test_skipped_is_final_failed_waits(self, station_db: Path) -> None:
        """A skipped 48 kHz recording is finished; a failed analysis waits for Defensive."""
        deletable = await self._housekeeping_deletable(
            station_db,
            bats=True,
            states={
                "skipped": _state_sql(birdnet="done", bats="skipped"),
                "failed": _state_sql(birdnet="failed", bats="done"),
                "running": _state_sql(birdnet="done", bats="running"),
            },
        )

        assert deletable == ["skipped"]

    async def test_enabled_analyzer_without_entry_waits(self, station_db: Path) -> None:
        """BirdNET done is not enough while the bat worker has not seen the recording."""
        deletable = await self._housekeeping_deletable(
            station_db,
            bats=True,
            states={
                "birdnet_only": _state_sql(birdnet="done"),
                "nothing_yet": "'{}'",
                "both": _state_sql(birdnet="done", bats="done"),
            },
        )

        assert deletable == ["both"]

    async def test_switched_off_analyzer_does_not_count(self, station_db: Path) -> None:
        """With the bat worker off, BirdNET alone decides; a stale bats claim is ignored."""
        deletable = await self._housekeeping_deletable(
            station_db,
            bats=False,
            states={
                "birdnet_only": _state_sql(birdnet="done"),
                "stale_bats_claim": _state_sql(birdnet="skipped", bats="running"),
                "birdnet_running": _state_sql(birdnet="running"),
            },
        )

        assert deletable == ["birdnet_only", "stale_bats_claim"]


class TestJanitorBookkeeping:
    """Files go with no transaction open; one failure spoils nothing else (P-08)."""

    async def test_no_transaction_is_open_while_recordings_are_unlinked(
        self, station_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """At every unlink of audio or clip another connection can take the write lock."""
        import sqlite3

        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await _seed_microphone(factory, "tx-mic")
        recordings_dir = tmp_path / "recorder"
        for i in range(3):
            name = f"seg_{i}.wav"
            for stream in ("raw", "processed"):
                _create_wav(recordings_dir / "tx-mic" / "data" / stream / name)
            rec_id = await _seed_recording(
                factory,
                hardware_id="tx-mic",
                raw_path=f"tx-mic/data/raw/{name}",
                processed_path=f"tx-mic/data/processed/{name}",
                started_at=datetime(2026, 1, 1 + i, tzinfo=UTC),
            )
            _create_wav(tmp_path / "birdnet" / "clips" / f"clip_{i}.wav")
            await _seed_detection(factory, recording_id=rec_id, clip_path=f"clips/clip_{i}.wav")

        lock_free: list[bool] = []
        original_unlink = Path.unlink

        def _probing_unlink(path: Path, missing_ok: bool = False) -> None:
            probe = sqlite3.connect(str(station_db), timeout=0, isolation_level=None)
            try:
                probe.execute("BEGIN IMMEDIATE")
                probe.execute("ROLLBACK")
                lock_free.append(True)
            except sqlite3.OperationalError:
                lock_free.append(False)
            finally:
                probe.close()
            original_unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", _probing_unlink)
        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=95.0):
            async with factory() as session:
                result = await run_cleanup(session, recordings_dir, StorageSettings())
        monkeypatch.undo()

        assert result.recordings_deleted == 3
        assert result.errors == 0
        # Two audio files and one clip per recording
        assert lock_free == [True] * 9
        async with factory() as session:
            rows = await session.execute(
                text("SELECT COUNT(*) FROM detections WHERE clip_path IS NOT NULL")
            )
            assert rows.scalar() == 0
        await engine.dispose()

    async def test_failing_recording_spoils_nothing_else(
        self, station_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A recording whose file cannot be removed stays live and counts; the rest is booked."""
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await _seed_microphone(factory, "fail-mic")
        recordings_dir = tmp_path / "recorder"
        ids: list[uuid.UUID] = []
        for i in range(3):
            name = f"seg_{i}.wav"
            for stream in ("raw", "processed"):
                _create_wav(recordings_dir / "fail-mic" / "data" / stream / name)
            ids.append(
                await _seed_recording(
                    factory,
                    hardware_id="fail-mic",
                    raw_path=f"fail-mic/data/raw/{name}",
                    processed_path=f"fail-mic/data/processed/{name}",
                    started_at=datetime(2026, 1, 1 + i, tzinfo=UTC),
                )
            )
        original_unlink = Path.unlink

        def _failing_unlink(path: Path, missing_ok: bool = False) -> None:
            if path.name == "seg_1.wav":
                raise PermissionError("read-only file")
            original_unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", _failing_unlink)
        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=95.0):
            async with factory() as session:
                result = await run_cleanup(session, recordings_dir, StorageSettings())
        monkeypatch.undo()

        assert (result.recordings_deleted, result.errors, result.error) == (2, 1, None)
        assert [await _deletion(factory, rec_id) for rec_id in ids] == [
            "retention",
            None,
            "retention",
        ]
        await engine.dispose()

    async def test_failed_booking_is_healed_by_the_next_cycle(
        self, station_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Files gone, booking failed: the next cycle books them as retention, none is lost."""
        import sqlite3

        from silvasonic.processor import janitor
        from sqlalchemy.exc import OperationalError

        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await _seed_microphone(factory, "heal-mic")
        recordings_dir = tmp_path / "recorder"
        ids: list[uuid.UUID] = []
        for i in range(3):
            name = f"seg_{i}.wav"
            for stream in ("raw", "processed"):
                _create_wav(recordings_dir / "heal-mic" / "data" / stream / name)
            ids.append(
                await _seed_recording(
                    factory,
                    hardware_id="heal-mic",
                    raw_path=f"heal-mic/data/raw/{name}",
                    processed_path=f"heal-mic/data/processed/{name}",
                    started_at=datetime(2026, 1, 1 + i, tzinfo=UTC),
                )
            )

        async def failing_booking(*_: Any) -> None:
            raise OperationalError("UPDATE", {}, sqlite3.OperationalError("disk I/O error"))

        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=95.0):
            monkeypatch.setattr(janitor, "_book_deletions", failing_booking)
            async with factory() as session:
                failed = await run_cleanup(session, recordings_dir, StorageSettings())
            monkeypatch.undo()
            async with factory() as session:
                healed = await run_cleanup(session, recordings_dir, StorageSettings())

        assert (failed.recordings_deleted, failed.error) == (0, "OperationalError")
        assert not list(recordings_dir.rglob("*.wav"))
        assert (healed.recordings_deleted, healed.errors) == (3, 0)
        assert [await _deletion(factory, rec_id) for rec_id in ids] == ["retention"] * 3
        await engine.dispose()


async def _clip_paths(factory: async_sessionmaker[Any], rec_id: uuid.UUID) -> list[str | None]:
    """The ``clip_path`` of every detection of ``rec_id``."""
    async with factory() as session:
        rows = await session.execute(
            text("SELECT clip_path FROM detections WHERE recording_id = :id"), {"id": rec_id}
        )
        return [row[0] for row in rows]


class _FakeDisk:
    """A disk whose use is a fixed filler plus the WAV files under ``recordings_dir``.

    Stands in for ``shutil.disk_usage`` (host-level I/O, testing.md §5.3), so
    that deleting a file really lowers the measured use.
    """

    def __init__(self, recordings_dir: Path, total: int, filler: int) -> None:
        self.recordings_dir, self.total, self.filler = recordings_dir, total, filler

    def __call__(self, _path: object) -> Any:
        from collections import namedtuple

        files = sum(p.stat().st_size for p in self.recordings_dir.rglob("*.wav"))
        used = self.filler + files
        return namedtuple("usage", "total used free")(self.total, used, self.total - used)

    def percent(self) -> float:
        usage = self(None)
        return usage.used * 100.0 / usage.total


#: Bytes of one WAV of :func:`_create_wav` (1 s, 48 kHz, mono, 16 bit).
WAV_BYTES = 96_044


class TestNoDeletableRowsFallback:
    """Panic past a healthy database that ran out of deletable rows: files the Indexer never booked.

    Each test has a database of its own: the shared ``station_db`` keeps rows
    of other tests, which would be deletable here.
    """

    @pytest.fixture
    async def own_db(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[Path]:
        """An empty station database for this test alone, behind ``get_session``.

        The engine ``get_session`` built on it closes its connections before
        this test's event loop does.
        """
        db_path = tmp_path / "database" / "silvasonic.db"
        db_path.parent.mkdir()
        _get_engine.cache_clear()
        _get_session_factory.cache_clear()
        monkeypatch.setenv("SILVASONIC_DB_PATH", str(db_path))
        yield db_path
        await dispose_default_engine()

    @staticmethod
    def _unindexed(recordings_dir: Path, count: int, workspace: str = "mic-a") -> list[Path]:
        """Finished segments the Indexer never booked, oldest first by mtime."""
        paths = []
        for i in range(count):
            path = recordings_dir / workspace / "data" / "raw" / f"2026-12-06T08-00-{i:02d}Z.wav"
            _create_wav(path)
            os.utime(path, (1_000_000 + i, 1_000_000 + i))
            paths.append(path)
        return paths

    @staticmethod
    async def _indexed(own_db: Path, recordings_dir: Path, workspace: str) -> tuple[Any, uuid.UUID]:
        """One fresh, indexed segment pair of ``workspace``; return the factory and its id."""
        raw = f"{workspace}/data/raw/2026-12-06T09-00-00Z.wav"
        processed = f"{workspace}/data/processed/2026-12-06T09-00-00Z.wav"
        _create_wav(recordings_dir / raw)
        _create_wav(recordings_dir / processed)
        engine = create_station_engine(own_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await _seed_microphone(factory, workspace)
        rec_id = await _seed_recording(
            factory,
            hardware_id=workspace,
            raw_path=raw,
            processed_path=processed,
            started_at=datetime(2026, 12, 6, 9, tzinfo=UTC),
        )
        return engine, rec_id

    async def test_files_without_rows_above_emergency(self, own_db: Path, tmp_path: Path) -> None:
        """Real files, no rows, 95 % → oldest by mtime down to below 90 %; .buffer stays."""
        from silvasonic.processor.janitor import run_cleanup_safe

        recordings_dir = tmp_path / "recorder"
        segments = self._unindexed(recordings_dir, 6)
        writing = recordings_dir / "mic-a" / ".buffer" / "raw" / "run_00000006.wav"
        _create_wav(writing)
        os.utime(writing, (1, 1))  # oldest of all, still never a candidate
        # 7 files of WAV_BYTES; 95 % of 10 MB; 90 % needs 5 files gone
        disk = _FakeDisk(recordings_dir, 10_000_000, 9_500_000 - 7 * WAV_BYTES)

        with patch("shutil.disk_usage", disk):
            result = await run_cleanup_safe(recordings_dir, StorageSettings(cleanup_batch_files=2))

        assert result.mode == RetentionMode.PANIC
        assert (result.batches, result.error, result.rows_exhausted) == (0, None, True)
        assert result.filesystem_fallback == "no_deletable_rows"
        # Batches of 2: 93.1 %, 91.2 %, 89.2 % → six segments, the oldest first
        assert result.recordings_deleted == 6
        assert result.bytes_freed == 6 * WAV_BYTES
        assert not any(path.exists() for path in segments)
        assert writing.exists()
        assert disk.percent() < 90.0

    async def test_one_microphone_indexed_one_not(self, own_db: Path, tmp_path: Path) -> None:
        """The healthy microphone's fresh row does not hold off the fallback."""
        from silvasonic.processor.janitor import run_cleanup_safe

        recordings_dir = tmp_path / "recorder"
        backlog = self._unindexed(recordings_dir, 6, workspace="mic-a")
        engine, rec_id = await self._indexed(own_db, recordings_dir, "mic-b")
        factory = async_sessionmaker(engine, expire_on_commit=False)
        # 8 files; 95 % of 10 MB; mic-b's pair gone → 93.1 %, still Panic
        disk = _FakeDisk(recordings_dir, 10_000_000, 9_500_000 - 8 * WAV_BYTES)

        with patch("shutil.disk_usage", disk):
            result = await run_cleanup_safe(recordings_dir, StorageSettings(cleanup_batch_files=2))

        assert (result.batches, result.rows_exhausted) == (1, True)
        assert result.filesystem_fallback == "no_deletable_rows"
        assert await _deletion(factory, rec_id) == "retention"
        # Then mic-a's backlog, oldest first, until below 90 %: 91.2 %, 89.2 %
        assert [path.exists() for path in backlog] == [False] * 4 + [True] * 2
        assert result.recordings_deleted == 1 + 4
        assert disk.percent() < 90.0
        await engine.dispose()

    async def test_below_emergency_no_fallback(self, own_db: Path, tmp_path: Path) -> None:
        """Real files, no rows, 85 % (Defensive) → nothing is deleted past the database."""
        from silvasonic.processor.janitor import run_cleanup_safe

        recordings_dir = tmp_path / "recorder"
        segments = self._unindexed(recordings_dir, 3)
        disk = _FakeDisk(recordings_dir, 10_000_000, 8_500_000 - 3 * WAV_BYTES)

        with patch("shutil.disk_usage", disk):
            result = await run_cleanup_safe(recordings_dir, StorageSettings())

        assert result.mode == RetentionMode.DEFENSIVE
        assert result.filesystem_fallback is None
        assert all(path.exists() for path in segments)

    async def test_deletable_rows_free_enough_no_fallback(
        self, own_db: Path, tmp_path: Path
    ) -> None:
        """Deleting the rows brings the disk below 90 % → unindexed files stay."""
        from silvasonic.processor.janitor import run_cleanup_safe

        recordings_dir = tmp_path / "recorder"
        unindexed = self._unindexed(recordings_dir, 2)  # older by mtime than the row
        engine, rec_id = await self._indexed(own_db, recordings_dir, "mic-b")
        factory = async_sessionmaker(engine, expire_on_commit=False)
        # 4 files; 91 % of 10 MB; the pair gone → 89.1 %
        disk = _FakeDisk(recordings_dir, 10_000_000, 9_100_000 - 4 * WAV_BYTES)

        with patch("shutil.disk_usage", disk):
            result = await run_cleanup_safe(recordings_dir, StorageSettings())

        assert result.filesystem_fallback is None
        assert (result.recordings_deleted, result.batches) == (1, 1)
        assert await _deletion(factory, rec_id) == "retention"
        assert all(path.exists() for path in unindexed)
        await engine.dispose()

    async def test_row_booked_during_the_fallback_is_booked(
        self, own_db: Path, tmp_path: Path
    ) -> None:
        """The Indexer books a file the fallback then deletes; the fallback books the row."""
        import silvasonic.processor.janitor as janitor
        from silvasonic.processor.janitor import run_cleanup_safe

        recordings_dir = tmp_path / "recorder"
        backlog = self._unindexed(recordings_dir, 3)
        engine = create_station_engine(own_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        # 90.5 %: one segment gone → below 90 %
        disk = _FakeDisk(recordings_dir, 10_000_000, 9_050_000 - 3 * WAV_BYTES)
        real_fallback = janitor.filesystem_fallback
        booked: list[uuid.UUID] = []

        clip = tmp_path / "birdnet" / "clips" / "race.wav"
        _create_wav(clip)

        async def indexer_wins_the_race(*args: Any, **kwargs: Any) -> Any:
            # The Indexer commits a row for the oldest file after the empty query,
            # and BirdNET has already cut a clip from it
            await _seed_microphone(factory, "mic-a")
            booked.append(
                await _seed_recording(
                    factory,
                    hardware_id="mic-a",
                    raw_path=str(backlog[0].relative_to(recordings_dir)),
                    processed_path=str(backlog[0].relative_to(recordings_dir)),
                    started_at=datetime(2026, 12, 6, 8, tzinfo=UTC),
                )
            )
            await _seed_detection(factory, recording_id=booked[0], clip_path="clips/race.wav")
            return await real_fallback(*args, **kwargs)

        with (
            patch("shutil.disk_usage", disk),
            patch.object(janitor, "filesystem_fallback", indexer_wins_the_race),
        ):
            result = await run_cleanup_safe(recordings_dir, StorageSettings(cleanup_batch_files=1))

        assert result.filesystem_fallback == "no_deletable_rows"
        assert not backlog[0].exists()
        # The fallback books the row of every file it deleted, at once, and
        # removes its clips as any deletion of the retention does
        assert await _deletion(factory, booked[0]) == "retention"
        assert await _clip_paths(factory, booked[0]) == [None]
        assert not clip.exists()
        assert result.recordings_deleted == 1
        await engine.dispose()

    async def _booked_pair(
        self, factory: async_sessionmaker[Any], recordings_dir: Path, hour: int
    ) -> tuple[uuid.UUID, str, str, Path]:
        """An indexed pair of mic-a at ``hour`` with a BirdNET clip on disk."""
        raw = f"mic-a/data/raw/2026-12-06T{hour:02d}-00-00Z.wav"
        processed = f"mic-a/data/processed/2026-12-06T{hour:02d}-00-00Z.wav"
        _create_wav(recordings_dir / raw)
        _create_wav(recordings_dir / processed)
        rec_id = await _seed_recording(
            factory,
            hardware_id="mic-a",
            raw_path=raw,
            processed_path=processed,
            started_at=datetime(2026, 12, 6, hour, tzinfo=UTC),
        )
        clip_rel = f"clips/{hour:02d}.wav"
        clip = recordings_dir.parent / "birdnet" / clip_rel
        _create_wav(clip)
        await _seed_detection(factory, recording_id=rec_id, clip_path=clip_rel)
        return rec_id, raw, processed, clip

    async def test_booking_removes_clips_across_chunks(self, own_db: Path, tmp_path: Path) -> None:
        """Booked rows lose their clips; a row counts by its processed path alone too."""
        import silvasonic.processor.janitor as janitor

        recordings_dir = tmp_path / "recorder"
        engine = create_station_engine(own_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await _seed_microphone(factory, "mic-a")
        first = await self._booked_pair(factory, recordings_dir, 8)
        second = await self._booked_pair(factory, recordings_dir, 9)
        for _, raw, processed, _ in (first, second):
            (recordings_dir / raw).unlink()
            (recordings_dir / processed).unlink()

        # One path per chunk: each row is booked in a chunk of its own
        with patch.object(janitor, "_BOOKING_CHUNK", 1):
            booked = await janitor.book_fallback_deletions(recordings_dir, [first[1], second[2]])

        assert booked == 2
        for rec_id, _, _, clip in (first, second):
            assert await _deletion(factory, rec_id) == "retention"
            assert await _clip_paths(factory, rec_id) == [None]
            assert not clip.exists()
        await engine.dispose()

    async def test_partial_unlink_is_not_booked(self, own_db: Path, tmp_path: Path) -> None:
        """A row whose processed file resisted the unlink stays live with its clip."""
        from silvasonic.processor.janitor import book_fallback_deletions

        recordings_dir = tmp_path / "recorder"
        engine = create_station_engine(own_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await _seed_microphone(factory, "mic-a")
        rec_id, raw, processed, clip = await self._booked_pair(factory, recordings_dir, 8)
        (recordings_dir / raw).unlink()  # the processed file stays

        booked = await book_fallback_deletions(recordings_dir, [raw, processed])

        assert booked == 0
        assert await _deletion(factory, rec_id) is None
        assert await _clip_paths(factory, rec_id) == ["clips/08.wav"]
        assert clip.exists()
        await engine.dispose()

    async def test_switch_to_defensive_then_empty_query_no_fallback(
        self, own_db: Path, tmp_path: Path
    ) -> None:
        """Panic falls into Defensive's rules, which find no settled row: no fallback.

        The pass deletes the oldest recording under Panic's rules; its estimate
        falls below 90 %, so it goes on under Defensive's, which with an
        archive take only settled recordings and find none.  The disk measured
        afterwards is still above 90 % (the Recorder kept writing).  The
        unsettled recording left must keep its file and its row.
        """
        from silvasonic.processor.janitor import run_cleanup_safe

        recordings_dir = tmp_path / "recorder"
        engine = create_station_engine(own_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await _enable_upload_config(factory)
        await _seed_microphone(factory, "mic")
        ids, paths = [], []
        for hour in (8, 9):
            raw = f"mic/data/raw/2026-12-06T0{hour}-00-00Z.wav"
            processed = f"mic/data/processed/2026-12-06T0{hour}-00-00Z.wav"
            _create_wav(recordings_dir / raw)
            _create_wav(recordings_dir / processed)
            paths.append(recordings_dir / raw)
            ids.append(
                await _seed_recording(
                    factory,
                    hardware_id="mic",
                    raw_path=raw,
                    processed_path=processed,
                    started_at=datetime(2026, 12, 6, hour, tzinfo=UTC),
                )
            )

        # Each row counts 576 000 bytes: on 10 MB the estimate falls 5.76 points.
        # The fallback measures the fake disk: 91 % with one pair left, so a
        # fallback that ran here would delete that pair and fail this test
        disk = _FakeDisk(recordings_dir, 10_000_000, 9_100_000 - 2 * WAV_BYTES)
        with (
            patch("shutil.disk_usage", disk),
            patch("silvasonic.processor.janitor.get_disk_usage", return_value=95.0),
            patch("silvasonic.processor.janitor.get_disk_writable", return_value=10_000_000),
        ):
            result = await run_cleanup_safe(recordings_dir, StorageSettings(cleanup_batch_files=1))

        assert result.mode == RetentionMode.PANIC
        assert (result.recordings_deleted, result.rows_exhausted) == (1, False)
        assert result.filesystem_fallback is None
        assert await _deletion(factory, ids[0]) == "retention"
        assert await _deletion(factory, ids[1]) is None
        assert paths[1].exists()
        assert disk.percent() >= 90.0
        await engine.dispose()
