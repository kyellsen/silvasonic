"""Integration tests for the Janitor's database maintenance (ADR-0037).

Run against the shared ``station_db`` file:
- old detections are removed in several batches, recent ones stay
- a backlog is worked off over several cycles
- clips go with their detections
- a concurrent writer is not starved by the retention
- the Janitor's checkpoint truncates the WAL of the station database
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.database.maintenance import wal_size_bytes
from silvasonic.core.database.session import (
    BUSY_TIMEOUT_MS,
    create_station_engine,
    dispose_default_engine,
)
from silvasonic.core.database.types import to_epoch_us
from silvasonic.processor import database_maintenance as dm
from silvasonic.processor.database_maintenance import (
    delete_expired_detections,
    detection_cutoff,
    run_wal_checkpoint,
)
from silvasonic.test_utils.analysis_models import TEST_MODEL_ID, add_test_model
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

pytestmark = [pytest.mark.integration]

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
MAX_AGE_DAYS = 30
#: Before the horizon and after it.
OLD = NOW - timedelta(days=MAX_AGE_DAYS + 10)
RECENT = NOW - timedelta(days=1)

Factory = async_sessionmaker[Any]


@pytest.fixture
async def engine(station_db: Path) -> AsyncIterator[AsyncEngine]:
    """Provide an engine on the shared station database."""
    engine = create_station_engine(station_db)
    yield engine
    await engine.dispose()


@pytest.fixture
def factory(engine: AsyncEngine) -> Factory:
    """Provide a session factory, the stand-in for ``get_session``."""
    return async_sessionmaker(engine, expire_on_commit=False)


async def _seed_recording(factory: Factory, name: str, *, clock_synced: bool = True) -> uuid.UUID:
    """Insert a microphone and one recording; return the recording id."""
    recording_id = uuid.uuid4()
    async with factory() as session:
        await session.execute(
            text("""
                INSERT INTO microphones (hardware_id, name, serial_number, model, hardware)
                VALUES (:hw, 'TestMic', :sn, 'TestMic', '{}')
                ON CONFLICT (hardware_id) DO NOTHING
            """),
            {"hw": name, "sn": f"SN-{name}"},
        )
        await session.execute(
            text("""
                INSERT INTO recordings (
                    id, started_at, microphone_id, raw_path, processed_path,
                    duration_s, sample_rate_hz, raw_size_bytes, processed_size_bytes,
                    clock_synced
                ) VALUES (
                    :id, :started_at,
                    (SELECT id FROM microphones WHERE hardware_id = :hw),
                    :raw_path, :processed_path, 10.0, 48000, 960000, 960000, :clock_synced
                )
            """),
            {
                "id": recording_id,
                "started_at": OLD,
                "hw": name,
                "raw_path": f"{name}/data/raw/a.wav",
                "processed_path": f"{name}/data/processed/a.wav",
                "clock_synced": int(clock_synced),
            },
        )
        await session.commit()
    return recording_id


async def _seed_detections(
    factory: Factory,
    recording_id: uuid.UUID,
    *,
    count: int,
    started_at: datetime,
    clip_paths: list[str] | None = None,
    review_state: str = "unreviewed",
) -> None:
    """Insert ``count`` detections one second apart, starting at ``started_at``."""
    rows = [
        {
            "started_at": to_epoch_us(started_at + timedelta(seconds=i)),
            "ended_at": to_epoch_us(started_at + timedelta(seconds=i + 3)),
            "recording_id": recording_id,
            "model_id": TEST_MODEL_ID,
            "clip_path": clip_paths[i] if clip_paths else None,
            "review_state": review_state,
        }
        for i in range(count)
    ]
    async with factory() as session:
        await add_test_model(session)
        await session.execute(
            text("""
                INSERT INTO detections (
                    started_at, ended_at, recording_id, analyzer, model_id, label, confidence,
                    clip_path, review_state
                ) VALUES (
                    :started_at, :ended_at, :recording_id, 'birdnet', :model_id, 'Turdus merula',
                    0.9, :clip_path, :review_state
                )
            """),
            rows,
        )
        await session.commit()


async def _count_detections(factory: Factory, *, before: datetime | None = None) -> int:
    async with factory() as session:
        if before is None:
            result = await session.execute(text("SELECT count(*) FROM detections"))
        else:
            result = await session.execute(
                text("SELECT count(*) FROM detections WHERE started_at < :before"),
                {"before": to_epoch_us(before)},
            )
        count = int(result.scalar_one())
        await session.rollback()
    return count


def _cutoff() -> datetime:
    cutoff = detection_cutoff(NOW, MAX_AGE_DAYS)
    assert cutoff is not None
    return cutoff


class TestDetectionRetention:
    """delete_expired_detections() against a real database file."""

    async def test_old_detections_removed_in_batches_recent_stay(
        self, factory: Factory, tmp_path: Path
    ) -> None:
        """250 old rows at 100 per batch → three batches; 30 recent rows stay."""
        recording_id = await _seed_recording(factory, "ret-batches")
        await _seed_detections(factory, recording_id, count=250, started_at=OLD)
        await _seed_detections(factory, recording_id, count=30, started_at=RECENT)

        result = await delete_expired_detections(
            factory, tmp_path, cutoff=_cutoff(), batch_rows=100, pause_s=0.0
        )

        assert result.detections_deleted == 250
        assert result.batches == 3
        assert result.complete is True
        assert result.errors == 0
        assert await _count_detections(factory, before=_cutoff()) == 0
        assert await _count_detections(factory) == 30

    async def test_detections_of_an_unsynced_clock_are_kept(
        self, factory: Factory, tmp_path: Path
    ) -> None:
        """Rows of an unsynced recording stay, also when they fill whole batches."""
        unsynced = await _seed_recording(factory, "ret-unsynced", clock_synced=False)
        synced = await _seed_recording(factory, "ret-synced")
        # The unsynced rows come first in started_at order and fill two batches.
        await _seed_detections(factory, unsynced, count=200, started_at=OLD)
        await _seed_detections(
            factory, synced, count=150, started_at=OLD + timedelta(seconds=1_000)
        )

        result = await delete_expired_detections(
            factory, tmp_path, cutoff=_cutoff(), batch_rows=100, pause_s=0.0
        )

        assert result.detections_deleted == 150
        assert result.kept_clock_unsynced == 200
        assert result.complete is True
        assert result.errors == 0
        async with factory() as session:
            left = await session.execute(
                text("SELECT recording_id, count(*) FROM detections GROUP BY recording_id")
            )
            counts = {uuid.UUID(str(row[0])): int(row[1]) for row in left.fetchall()}
            await session.rollback()
        assert counts == {unsynced: 200}

    async def test_reviewed_detections_and_their_clips_are_never_deleted(
        self, factory: Factory, tmp_path: Path
    ) -> None:
        """Confirmed and rejected detections stay with their clips; unreviewed ones age out."""
        recording_id = await _seed_recording(factory, "ret-reviewed")
        clips_dir = tmp_path / "birdnet" / "clips"
        clips_dir.mkdir(parents=True)
        confirmed_clip = clips_dir / "confirmed.wav"
        rejected_clip = clips_dir / "rejected.wav"
        unreviewed_clip = clips_dir / "unreviewed.wav"
        for clip in (confirmed_clip, rejected_clip, unreviewed_clip):
            clip.write_bytes(b"RIFF")

        await _seed_detections(
            factory,
            recording_id,
            count=1,
            started_at=OLD,
            clip_paths=["clips/confirmed.wav"],
            review_state="confirmed",
        )
        await _seed_detections(
            factory,
            recording_id,
            count=1,
            started_at=OLD + timedelta(seconds=10),
            clip_paths=["clips/rejected.wav"],
            review_state="rejected",
        )
        await _seed_detections(
            factory,
            recording_id,
            count=1,
            started_at=OLD + timedelta(seconds=20),
            clip_paths=["clips/unreviewed.wav"],
            review_state="unreviewed",
        )

        result = await delete_expired_detections(
            factory, tmp_path, cutoff=_cutoff(), batch_rows=100, pause_s=0.0
        )

        assert result.detections_deleted == 1
        assert result.clips_deleted == 1
        assert result.complete is True
        assert result.errors == 0
        assert confirmed_clip.exists()
        assert rejected_clip.exists()
        assert not unreviewed_clip.exists()
        async with factory() as session:
            left = await session.execute(
                text("SELECT review_state, count(*) FROM detections GROUP BY review_state")
            )
            counts = {str(row[0]): int(row[1]) for row in left.fetchall()}
            await session.rollback()
        assert counts == {"confirmed": 1, "rejected": 1}

    async def test_many_old_reviewed_detections_do_not_starve_unreviewed_retention(
        self, factory: Factory, tmp_path: Path
    ) -> None:
        """Old reviewed rows ahead of unreviewed rows never block a single-batch cycle."""
        recording_id = await _seed_recording(factory, "ret-reviewed-backlog")
        await _seed_detections(
            factory, recording_id, count=120, started_at=OLD, review_state="confirmed"
        )
        await _seed_detections(
            factory,
            recording_id,
            count=80,
            started_at=OLD + timedelta(seconds=500),
            review_state="rejected",
        )
        await _seed_detections(
            factory,
            recording_id,
            count=50,
            started_at=OLD + timedelta(seconds=1_000),
            review_state="unreviewed",
        )

        result = await delete_expired_detections(
            factory, tmp_path, cutoff=_cutoff(), batch_rows=50, max_batches=1, pause_s=0.0
        )

        assert result.detections_deleted == 50
        assert result.batches == 1
        async with factory() as session:
            left = await session.execute(
                text("SELECT review_state, count(*) FROM detections GROUP BY review_state")
            )
            counts = {str(row[0]): int(row[1]) for row in left.fetchall()}
            await session.rollback()
        assert counts == {"confirmed": 120, "rejected": 80}

    async def test_delete_detections_skips_row_reviewed_mid_batch(self, factory: Factory) -> None:
        """Even if a row becomes reviewed after selection, DELETE leaves it untouched."""
        recording_id = await _seed_recording(factory, "ret-race")
        await _seed_detections(
            factory, recording_id, count=1, started_at=OLD, review_state="confirmed"
        )
        await _seed_detections(
            factory,
            recording_id,
            count=1,
            started_at=OLD + timedelta(seconds=10),
            review_state="unreviewed",
        )
        async with factory() as session:
            ids = [
                str(row[0])
                for row in (await session.execute(text("SELECT id FROM detections"))).fetchall()
            ]
            deleted = await dm.delete_detections(session, ids)
        assert deleted == 1
        assert await _count_detections(factory) == 1

    async def test_mid_batch_review_preserves_both_row_and_clip(
        self,
        factory: Factory,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Confirming a detection after batch selection keeps both its row and its clip."""
        recording_id = await _seed_recording(factory, "ret-mid-batch-clip")
        clips_dir = tmp_path / "birdnet" / "clips"
        clips_dir.mkdir(parents=True)
        reviewed_clip = clips_dir / "reviewed-mid-batch.wav"
        unreviewed_clip = clips_dir / "still-unreviewed.wav"
        reviewed_clip.write_bytes(b"RIFF-keep")
        unreviewed_clip.write_bytes(b"RIFF-drop")

        await _seed_detections(
            factory,
            recording_id,
            count=2,
            started_at=OLD,
            clip_paths=["clips/reviewed-mid-batch.wav", "clips/still-unreviewed.wav"],
            review_state="unreviewed",
        )

        real_find = dm.find_expired_detections
        confirmed_once = False

        async def _find_then_confirm(*args: Any, **kwargs: Any) -> list[dm.ExpiredDetection]:
            nonlocal confirmed_once
            rows = await real_find(*args, **kwargs)
            if rows and not confirmed_once:
                confirmed_once = True
                async with factory() as reviewer_session:
                    await reviewer_session.execute(
                        text(
                            "UPDATE detections SET review_state = 'confirmed' "
                            "WHERE clip_path = 'clips/reviewed-mid-batch.wav'"
                        )
                    )
                    await reviewer_session.commit()
            return rows

        monkeypatch.setattr(dm, "find_expired_detections", _find_then_confirm)
        result = await delete_expired_detections(
            factory, tmp_path, cutoff=_cutoff(), batch_rows=100, pause_s=0.0
        )

        assert result.detections_deleted == 1
        assert result.clips_deleted == 1
        assert result.errors == 0
        assert reviewed_clip.exists()
        assert reviewed_clip.read_bytes() == b"RIFF-keep"
        assert not unreviewed_clip.exists()
        assert not list(clips_dir.glob("*.deleting"))
        async with factory() as session:
            remaining = (
                await session.execute(text("SELECT review_state, clip_path FROM detections"))
            ).fetchall()
            await session.rollback()
        assert remaining == [("confirmed", "clips/reviewed-mid-batch.wav")]

    async def test_expired_query_uses_the_started_at_index(self, factory: Factory) -> None:
        """Both portions read along ix_detections_started_at, with no table scan.

        Only ties in started_at are sorted by id (the last ORDER BY term), as
        before the unsynced-clock check; the check is one primary-key lookup.
        """
        params = {"cutoff": to_epoch_us(_cutoff()), "batch": 100}
        plans: list[str] = []
        async with factory() as session:
            for statement, extra in (
                (dm._SELECT_EXPIRED, {}),
                (dm._SELECT_EXPIRED_AFTER, {"after_started_at": 0, "after_id": ""}),
            ):
                sql = str(statement.text)
                result = await session.execute(
                    text(f"EXPLAIN QUERY PLAN {sql}"), {**params, **extra}
                )
                plans.append(" | ".join(str(row[-1]) for row in result.fetchall()))
            await session.rollback()

        for plan in plans:
            assert "SEARCH d USING INDEX ix_detections_started_at" in plan, plan
            assert "SEARCH r USING INDEX sqlite_autoindex_recordings_1 (id=?)" in plan, plan
            assert "SCAN" not in plan, plan
            assert "TEMP B-TREE FOR ORDER BY" not in plan, plan

    async def test_indexer_and_reconciliation_queries_use_indexes(self, factory: Factory) -> None:
        """R3: Indexer existence check and Reconciliation keyset pages seek existing indexes."""
        from silvasonic.core.database.models.recordings import Recording
        from sqlalchemy import select, tuple_
        from sqlalchemy.dialects import sqlite as sqlite_dialect

        rec_first = (
            select(
                Recording.id,
                Recording.processed_path,
                Recording.raw_path,
                Recording.started_at,
            )
            .where(Recording.deleted_at.is_(None))
            .order_by(Recording.started_at.asc(), Recording.id.asc())
            .limit(2000)
            .compile(dialect=sqlite_dialect.dialect(), compile_kwargs={"literal_binds": True})
        )
        rec_after = (
            select(
                Recording.id,
                Recording.processed_path,
                Recording.raw_path,
                Recording.started_at,
            )
            .where(
                Recording.deleted_at.is_(None),
                tuple_(Recording.started_at, Recording.id)
                > (datetime(2026, 1, 1, tzinfo=UTC), uuid.UUID(int=1)),
            )
            .order_by(Recording.started_at.asc(), Recording.id.asc())
            .limit(2000)
            .compile(dialect=sqlite_dialect.dialect(), compile_kwargs={"literal_binds": True})
        )
        async with factory() as session:
            exists_plan = " | ".join(
                str(row[-1])
                for row in (
                    await session.execute(
                        text(
                            "EXPLAIN QUERY PLAN SELECT raw_path, processed_path, raw_size_bytes "
                            "FROM recordings WHERE raw_path IN ('a', 'b')"
                        )
                    )
                ).fetchall()
            )
            first_plan = " | ".join(
                str(row[-1])
                for row in (
                    await session.execute(text(f"EXPLAIN QUERY PLAN {rec_first}"))
                ).fetchall()
            )
            after_plan = " | ".join(
                str(row[-1])
                for row in (
                    await session.execute(text(f"EXPLAIN QUERY PLAN {rec_after}"))
                ).fetchall()
            )
            await session.rollback()

        assert "SEARCH recordings USING INDEX ix_recordings_raw_path" in exists_plan, exists_plan
        assert "USING INDEX ix_recordings_analysis_pending" in first_plan, first_plan
        assert (
            "SEARCH recordings USING INDEX ix_recordings_analysis_pending (started_at>?)"
            in after_plan
        ), after_plan

    async def test_retention_keeps_the_recording_row(
        self, factory: Factory, tmp_path: Path
    ) -> None:
        """Only detections are deleted; the recording they belonged to stays."""
        recording_id = await _seed_recording(factory, "ret-recording")
        await _seed_detections(factory, recording_id, count=5, started_at=OLD)

        await delete_expired_detections(
            factory, tmp_path, cutoff=_cutoff(), batch_rows=100, pause_s=0.0
        )

        async with factory() as session:
            recordings = (
                await session.execute(
                    text("SELECT count(*) FROM recordings WHERE id = :id"), {"id": recording_id}
                )
            ).scalar_one()
        assert recordings == 1
        assert await _count_detections(factory) == 0

    async def test_detection_exactly_at_the_cutoff_stays(
        self, factory: Factory, tmp_path: Path
    ) -> None:
        """The horizon is exclusive: a detection that started at the cutoff is kept."""
        recording_id = await _seed_recording(factory, "ret-boundary")
        cutoff = _cutoff()
        await _seed_detections(
            factory, recording_id, count=1, started_at=cutoff - timedelta(seconds=1)
        )
        await _seed_detections(factory, recording_id, count=1, started_at=cutoff)

        result = await delete_expired_detections(
            factory, tmp_path, cutoff=cutoff, batch_rows=100, pause_s=0.0
        )

        assert result.detections_deleted == 1
        assert await _count_detections(factory) == 1

    async def test_backlog_is_worked_off_over_several_cycles(
        self, factory: Factory, tmp_path: Path
    ) -> None:
        """A cycle stops at its batch limit; the next one continues with the rest."""
        recording_id = await _seed_recording(factory, "ret-backlog")
        await _seed_detections(factory, recording_id, count=250, started_at=OLD)

        first = await delete_expired_detections(
            factory, tmp_path, cutoff=_cutoff(), batch_rows=100, max_batches=2, pause_s=0.0
        )
        assert first.detections_deleted == 200
        assert first.complete is False
        assert await _count_detections(factory) == 50

        second = await delete_expired_detections(
            factory, tmp_path, cutoff=_cutoff(), batch_rows=100, max_batches=2, pause_s=0.0
        )
        assert second.detections_deleted == 50
        assert second.complete is True
        assert await _count_detections(factory) == 0

    async def test_clip_is_removed_with_its_detection(
        self, factory: Factory, tmp_path: Path
    ) -> None:
        """An expired detection's clip leaves the analyzer workspace; a recent one's stays."""
        recording_id = await _seed_recording(factory, "ret-clips")
        clips_dir = tmp_path / "birdnet" / "clips"
        clips_dir.mkdir(parents=True)
        old_clip = clips_dir / "old.wav"
        recent_clip = clips_dir / "recent.wav"
        old_clip.write_bytes(b"RIFF")
        recent_clip.write_bytes(b"RIFF")
        await _seed_detections(
            factory, recording_id, count=1, started_at=OLD, clip_paths=["clips/old.wav"]
        )
        await _seed_detections(
            factory, recording_id, count=1, started_at=RECENT, clip_paths=["clips/recent.wav"]
        )

        result = await delete_expired_detections(
            factory, tmp_path, cutoff=_cutoff(), batch_rows=100, pause_s=0.0
        )

        assert result.detections_deleted == 1
        assert result.clips_deleted == 1
        assert not old_clip.exists()
        assert recent_clip.exists()
        assert await _count_detections(factory) == 1

    async def test_clip_path_into_another_workspace_unlinks_nothing(
        self, factory: Factory, tmp_path: Path
    ) -> None:
        """A stored clip path that leaves BirdNET's workspace never unlinks a recording (S-03)."""
        recording_id = await _seed_recording(factory, "ret-s03")
        recording = tmp_path / "recorder" / "mic" / "data" / "raw" / "seg.wav"
        recording.parent.mkdir(parents=True)
        recording.write_bytes(b"RIFF")
        database = tmp_path / "database" / "silvasonic.db"
        database.parent.mkdir()
        database.write_bytes(b"SQLite")
        await _seed_detections(
            factory,
            recording_id,
            count=2,
            started_at=OLD,
            clip_paths=["../recorder/mic/data/raw/seg.wav", "clips/../../database/silvasonic.db"],
        )

        result = await delete_expired_detections(
            factory, tmp_path, cutoff=_cutoff(), batch_rows=100, pause_s=0.0
        )

        assert recording.exists()
        assert database.exists()
        assert result.clips_deleted == 0

    async def test_no_transaction_is_open_while_clips_are_unlinked(
        self,
        factory: Factory,
        station_db: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """At every unlink another connection can take the write lock at once."""
        recording_id = await _seed_recording(factory, "ret-no-tx")
        clips_dir = tmp_path / "birdnet" / "clips"
        clips_dir.mkdir(parents=True)
        names = [f"clips/c{i}.wav" for i in range(5)]
        for name in names:
            (tmp_path / "birdnet" / name).write_bytes(b"RIFF")
        await _seed_detections(factory, recording_id, count=5, started_at=OLD, clip_paths=names)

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
        result = await delete_expired_detections(
            factory, tmp_path, cutoff=_cutoff(), batch_rows=2, pause_s=0.0
        )
        monkeypatch.undo()

        assert result.clips_deleted == 5
        assert result.detections_deleted == 5
        assert lock_free == [True] * 5

    async def test_concurrent_writer_is_not_starved(
        self, factory: Factory, station_db: Path, tmp_path: Path
    ) -> None:
        """While 3000 rows are deleted in 30 batches, another connection keeps writing.

        The writer stands for BirdNET: its own engine, one short transaction
        per detection.  It must get the lock between the batches, never wait
        anywhere near ``busy_timeout``, and never see "database is locked".
        """
        recording_id = await _seed_recording(factory, "ret-writer")
        await _seed_detections(factory, recording_id, count=3000, started_at=OLD)

        writer_engine = create_station_engine(station_db)
        writer_factory: Factory = async_sessionmaker(writer_engine, expire_on_commit=False)
        retention_done = asyncio.Event()
        waits_s: list[float] = []

        async def _writer() -> None:
            written = 0
            while not retention_done.is_set():
                started = time.monotonic()
                await _seed_detections(
                    writer_factory,
                    recording_id,
                    count=1,
                    started_at=RECENT + timedelta(seconds=written),
                )
                waits_s.append(time.monotonic() - started)
                written += 1
                await asyncio.sleep(0.005)

        writer_task = asyncio.create_task(_writer())
        try:
            result = await delete_expired_detections(
                factory, tmp_path, cutoff=_cutoff(), batch_rows=100, max_batches=100
            )
        finally:
            retention_done.set()
            await writer_task
            await writer_engine.dispose()

        assert result.detections_deleted == 3000
        assert result.batches >= 30
        assert result.complete is True
        # The writer got through again and again while the retention ran ...
        assert len(waits_s) >= result.batches / 2
        # ... and no write waited anywhere near busy_timeout.
        assert max(waits_s) < BUSY_TIMEOUT_MS / 1000 / 2
        assert await _count_detections(factory, before=_cutoff()) == 0
        assert await _count_detections(factory) == len(waits_s)


class TestJanitorWalCheckpoint:
    """run_wal_checkpoint() on the engine ``SILVASONIC_DB_PATH`` names."""

    @pytest.fixture(autouse=True)
    async def station_engine(
        self, monkeypatch: pytest.MonkeyPatch, station_db: Path
    ) -> AsyncIterator[None]:
        """Point the default engine at the test database, and close it afterwards."""
        from silvasonic.core.database import maintenance, session

        assert maintenance._get_engine is session._get_engine, (
            "silvasonic.core.database.maintenance._get_engine diverged from "
            "session._get_engine (an earlier test likely called importlib.reload(session))"
        )
        await dispose_default_engine()
        monkeypatch.setenv("SILVASONIC_DB_PATH", str(station_db))
        try:
            yield
        finally:
            await dispose_default_engine()

    async def test_checkpoint_copies_the_station_wal(
        self, engine: AsyncEngine, factory: Factory
    ) -> None:
        """After writes by another connection the Janitor's checkpoint copies every page."""
        recording_id = await _seed_recording(factory, "wal-mic")
        await _seed_detections(factory, recording_id, count=500, started_at=RECENT)
        assert wal_size_bytes(engine) > 0

        result = await run_wal_checkpoint()

        assert result.busy is False
        assert result.complete is True
        assert result.wal_frames > 0
        assert result.checkpointed_frames == result.wal_frames
        assert await _count_detections(factory) == 500

    async def test_wal_stops_growing_under_retention_with_checkpoints(
        self, engine: AsyncEngine, factory: Factory, tmp_path: Path
    ) -> None:
        """Retention cycles followed by a checkpoint keep the WAL from growing."""
        recording_id = await _seed_recording(factory, "wal-retention")
        sizes_after_checkpoint: list[int] = []
        for _ in range(3):
            await _seed_detections(factory, recording_id, count=400, started_at=OLD)
            deleted = await delete_expired_detections(
                factory, tmp_path, cutoff=_cutoff(), batch_rows=100, pause_s=0.0
            )
            assert deleted.detections_deleted == 400
            assert wal_size_bytes(engine) > 0
            assert (await run_wal_checkpoint()).complete is True
            sizes_after_checkpoint.append(wal_size_bytes(engine))

        # The WAL restarts from its beginning after a complete checkpoint.
        assert max(sizes_after_checkpoint) <= sizes_after_checkpoint[0] * 1.5


async def test_station_engine_fixture_rejects_split_session_get_engine(
    monkeypatch: pytest.MonkeyPatch, station_db: Path
) -> None:
    """station_engine fails loudly if session._get_engine and maintenance._get_engine diverge."""
    import inspect

    from silvasonic.core.database import maintenance

    monkeypatch.setattr(maintenance, "_get_engine", lambda: None)
    fixture_fn = inspect.unwrap(TestJanitorWalCheckpoint.station_engine)
    agen = fixture_fn(TestJanitorWalCheckpoint(), monkeypatch, station_db)
    with pytest.raises(AssertionError, match="_get_engine"):
        await agen.__anext__()
