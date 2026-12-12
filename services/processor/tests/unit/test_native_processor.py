"""Unit tests for native Processor paths, E-5 defaults, and watchdog touch cadence (R4, S5-4)."""

from __future__ import annotations

import asyncio
import uuid
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.core.health import HealthMonitor
from silvasonic.core.schemas.settings import ArchiveSettings, StorageSettings, SyncSettings
from silvasonic.processor import database_maintenance, indexer, janitor, reconciliation
from silvasonic.processor.__main__ import ProcessorService
from silvasonic.processor.janitor import RetentionMode
from silvasonic.processor.modules.rclone_client import RcloneResult
from silvasonic.processor.modules.work_poller import PendingRecording
from silvasonic.processor.settings import ProcessorEnvSettings
from silvasonic.processor.upload_worker import UploadWorker

_PATH_ENV_KEYS = (
    "SILVASONIC_DATA_ROOT",
    "SILVASONIC_RECORDINGS_DIR",
    "SILVASONIC_PROCESSOR_DIR",
    "SILVASONIC_BIRDNET_DIR",
    "SILVASONIC_BATS_DIR",
    "SILVASONIC_REDIS_URL",
)


@pytest.mark.unit
class TestNativeProcessorEnvSettings:
    """S5-4: SILVASONIC_DATA_ROOT path resolution with E-5 legacy fallbacks."""

    @pytest.fixture(autouse=True)
    def _clear_path_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for key in _PATH_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)

    def test_legacy_container_defaults_preserved_when_data_root_unset(self) -> None:
        """E-5: With SILVASONIC_DATA_ROOT unset, legacy /data/... defaults stay intact."""
        cfg = ProcessorEnvSettings()
        assert cfg.RECORDINGS_DIR == "/data/recorder"
        assert cfg.PROCESSOR_DIR == "/data/processor"
        assert cfg.BIRDNET_DIR == "/data/birdnet"
        assert cfg.BATS_DIR == "/data/bats"
        assert cfg.REDIS_URL == "redis://localhost:6379/0"

    def test_data_root_resolves_all_four_workspaces(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Setting SILVASONIC_DATA_ROOT resolves recorder, processor, birdnet, and bats."""
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path))
        cfg = ProcessorEnvSettings()
        assert Path(cfg.RECORDINGS_DIR) == tmp_path / "recorder"
        assert Path(cfg.PROCESSOR_DIR) == tmp_path / "processor"
        assert Path(cfg.BIRDNET_DIR) == tmp_path / "birdnet"
        assert Path(cfg.BATS_DIR) == tmp_path / "bats"

    def test_explicit_override_wins_over_data_root_and_empty_falls_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Explicit per-dir env overrides data root; empty string falls back to data root."""
        custom_rec = tmp_path / "custom-recorder"
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_RECORDINGS_DIR", str(custom_rec))
        monkeypatch.setenv("SILVASONIC_PROCESSOR_DIR", "   ")
        monkeypatch.setenv("SILVASONIC_BIRDNET_DIR", "")
        monkeypatch.setenv("SILVASONIC_BATS_DIR", "")
        monkeypatch.setenv("SILVASONIC_REDIS_URL", "")

        cfg = ProcessorEnvSettings()
        assert Path(cfg.RECORDINGS_DIR) == custom_rec
        assert Path(cfg.PROCESSOR_DIR) == tmp_path / "processor"
        assert Path(cfg.BIRDNET_DIR) == tmp_path / "birdnet"
        assert Path(cfg.BATS_DIR) == tmp_path / "bats"
        assert cfg.REDIS_URL == ""


@pytest.mark.unit
class TestWatchdogTouchCadence:
    """S5-4: Every long loop calls health.touch() / on_progress within WatchdogSec=120s."""

    async def test_indexer_touches_progress_for_each_segment(self, tmp_path: Path) -> None:
        """index_recordings invokes state.on_progress during multi-segment indexing."""
        raw_dir = tmp_path / "mic-01" / "data" / "raw"
        raw_dir.mkdir(parents=True)
        for seq in range(3):
            wav = raw_dir / f"2026-03-26T01-35-{seq:02d}Z_10s_1a2b3c4d_{seq:08d}.wav"
            with wave.open(str(wav), "w") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(8000)
                wf.writeframes(b"\x00\x00" * 8000)

        touches = 0

        def touch() -> None:
            nonlocal touches
            touches += 1

        session = AsyncMock()
        existing = MagicMock()
        existing.all.return_value = []
        mic = MagicMock()
        mic.fetchone.return_value = (uuid.UUID("0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f"),)
        ins = MagicMock()
        ins.rowcount = 1
        session.execute.side_effect = [existing, mic, ins, ins, ins]

        state = indexer.IndexerState(on_progress=touch)
        res = await indexer.index_recordings(session, tmp_path, state=state)
        assert res.new == 3
        assert touches >= 4  # 1 after refresh + 1 per segment

    async def test_janitor_cleanup_and_fallback_touch_progress_each_batch(
        self, tmp_path: Path
    ) -> None:
        """Janitor retention batches and panic fallback both invoke on_progress."""
        raw_dir = tmp_path / "mic-01" / "data" / "raw"
        raw_dir.mkdir(parents=True)
        for i in range(4):
            (raw_dir / f"2026-01-01T00-00-{i:02d}Z_10s_1a2b3c4d_{i:08d}.flac").write_bytes(
                b"fLaC" * 50
            )

        touches = 0

        def touch() -> None:
            nonlocal touches
            touches += 1

        # 1. Database retention batch touch
        cloud_sync_res = MagicMock()
        cloud_sync_res.fetchone.return_value = (False,)
        rows_res = MagicMock()
        rows_res.fetchall.return_value = [
            (
                "rec-1",
                "mic-01/data/raw/2026-01-01T00-00-00Z_10s_1a2b3c4d_00000000.flac",
                None,
                200,
                1,
            ),
        ]
        clips_res = MagicMock()
        clips_res.fetchall.return_value = []
        book_res = MagicMock()
        session = AsyncMock()
        session.execute.side_effect = [cloud_sync_res, rows_res, clips_res, book_res]

        await janitor.run_cleanup(
            session,
            tmp_path,
            StorageSettings(cleanup_batch_files=2),
            mode=RetentionMode.DEFENSIVE,
            disk_pct=85.0,
            on_progress=touch,
        )
        assert touches >= 1

        # 2. Filesystem fallback batch touch
        touches = 0
        outcome = await janitor.filesystem_fallback(
            tmp_path,
            batch_size=2,
            reason="test",
            on_progress=touch,
        )
        assert outcome.segments >= 1
        assert touches >= 1

    async def test_database_maintenance_touches_progress_each_batch(self, tmp_path: Path) -> None:
        """delete_expired_detections invokes on_progress on every batch."""
        touches = 0

        def touch() -> None:
            nonlocal touches
            touches += 1

        from contextlib import asynccontextmanager

        batch_calls = 0

        @asynccontextmanager
        async def fake_session_factory() -> Any:
            nonlocal batch_calls
            batch_calls += 1
            session = AsyncMock()
            if batch_calls == 1:
                select_res = MagicMock()
                select_res.fetchall.return_value = [("d1", 100, "birdnet", None, 0)]
                del_res = MagicMock()
                del_res.fetchall.return_value = [("d1",)]
                session.execute.side_effect = [select_res, del_res]
            else:
                empty_res = MagicMock()
                empty_res.fetchall.return_value = []
                session.execute.side_effect = [empty_res]
            yield session

        result = await database_maintenance.delete_expired_detections(
            fake_session_factory,
            tmp_path,
            cutoff=datetime.now(UTC) - timedelta(days=30),
            batch_rows=1,
            pause_s=0.0,
            on_progress=touch,
        )
        assert result.detections_deleted == 1
        assert touches >= 2

    async def test_reconciliation_touches_progress_during_batched_updates(
        self, tmp_path: Path
    ) -> None:
        """reconciliation.run_audit invokes on_progress after scan and per update batch."""
        (tmp_path / "mic-01" / "data" / "raw").mkdir(parents=True)
        touches = 0

        def touch() -> None:
            nonlocal touches
            touches += 1

        session = AsyncMock()
        rows_res = MagicMock()
        rows_res.fetchall.return_value = [
            ("r1", None, "mic-01/data/raw/missing-1.flac"),
            ("r2", None, "mic-01/data/raw/missing-2.flac"),
        ]
        update_res = MagicMock()
        session.execute.side_effect = [rows_res, update_res]

        reconciled = await reconciliation.run_audit(session, tmp_path, on_progress=touch)
        assert reconciled == 2
        assert touches >= 2

    async def test_standalone_upload_worker_defaults_on_progress_to_health_touch(
        self, tmp_path: Path
    ) -> None:
        """Standalone UploadWorker (without injected on_progress) defaults to health.touch()."""
        from contextlib import asynccontextmanager

        raw_file = tmp_path / "mic-01" / "data" / "raw" / "seg1.flac"
        raw_file.parent.mkdir(parents=True)
        raw_file.write_bytes(b"flac-data")

        health = MagicMock(spec=HealthMonitor)

        @asynccontextmanager
        async def fake_session_factory() -> Any:
            session = AsyncMock()
            session.get.return_value = None
            yield session

        worker = UploadWorker(fake_session_factory, health, tmp_path)
        item = PendingRecording(
            recording_id=uuid.uuid4(),
            station="0123456789ab",
            profile_slug="bat",
            hardware_id="hw-1",
            started_at=datetime(2026, 12, 1, 6, 0, tzinfo=UTC),
            raw_path=raw_file,
            processed_path=None,
            raw_indexed=True,
            sample_rate_hz=384000,
            uploaded_streams=set(),
        )
        settings = SyncSettings(remote_type="sftp", archive=ArchiveSettings())
        rclone_instance = AsyncMock()
        rclone_instance.__aenter__.return_value = rclone_instance
        rclone_instance.__aexit__.return_value = None
        rclone_instance.upload_file.return_value = RcloneResult(
            success=True,
            bytes_transferred=9,
            duration_s=0.01,
            error_message=None,
            is_connection_error=False,
        )

        with (
            patch(
                "silvasonic.processor.upload_worker.find_pending_uploads",
                new_callable=AsyncMock,
                return_value=[item],
            ),
            patch("silvasonic.processor.upload_worker.RcloneClient", return_value=rclone_instance),
            patch(
                "silvasonic.processor.upload_worker.log_upload_attempt",
                new_callable=AsyncMock,
                return_value=uuid.uuid4(),
            ),
            patch(
                "silvasonic.processor.upload_worker.settle_recording",
                new_callable=AsyncMock,
                return_value=True,
            ),
        ):
            ok = await worker._process_batch("0123456789ab", settings, b"0" * 32)

        assert ok is True
        assert health.touch.call_count >= 2

    async def test_processor_service_wires_upload_worker_without_health_touch(self) -> None:
        """L5: ProcessorService passes a no-op on_progress so uploads never refresh liveness."""
        svc = self._make_liveness_service(liveness_timeout=1.0)
        svc._ctx.health = MagicMock(spec=HealthMonitor)
        svc._ctx.health._liveness_timeout = 1.0
        svc._shutdown_event.set()

        with (
            patch("silvasonic.processor.upload_worker.UploadWorker") as worker_cls,
            patch("silvasonic.processor.__main__.EnrichmentTask") as enrichment,
            patch("silvasonic.processor.__main__.get_session"),
        ):
            worker_cls.return_value.run = AsyncMock()
            enrichment.for_analyzers.return_value.stop = AsyncMock()
            await svc.run()

        worker_cls.assert_called_once()
        on_progress = worker_cls.call_args.kwargs["on_progress"]
        before_calls = svc._ctx.health.touch.call_count
        on_progress()
        assert svc._ctx.health.touch.call_count == before_calls

    async def test_wait_for_shutdown_touching_chunks_long_sleeps(self) -> None:
        """ProcessorService._wait_for_shutdown_touching touches health periodically."""
        svc = ProcessorService.__new__(ProcessorService)
        svc._ctx = MagicMock()
        svc._ctx.health = MagicMock(spec=HealthMonitor)
        svc._shutdown_event = asyncio.Event()

        with patch("silvasonic.processor.__main__.WATCHDOG_TOUCH_INTERVAL_S", 0.02):
            await svc._wait_for_shutdown_touching(0.06)

        assert svc._ctx.health.touch.call_count >= 2

    @staticmethod
    def _make_liveness_service(*, liveness_timeout: float = 0.25) -> Any:
        import time

        svc: Any = ProcessorService.__new__(ProcessorService)
        svc._ctx = MagicMock()
        svc._ctx.health = HealthMonitor(liveness_timeout=liveness_timeout)
        svc._env_config = MagicMock(
            PROCESSOR_LOG_STARTUP_S=0,
            PROCESSOR_LOG_SUMMARY_INTERVAL_S=300,
        )
        svc._settings = StorageSettings().model_copy(
            update={"cleanup_interval_s": 0.05, "index_interval_s": 0.01}
        )
        svc._shutdown_event = asyncio.Event()
        svc._recordings_dir = Path("/data/recorder")
        svc._total_indexed = 0
        svc._last_indexed_at = None
        svc._reconciled_count = 0
        svc._indexer_state = indexer.IndexerState()
        svc._disk_usage_percent = 0.0
        svc._janitor_mode = RetentionMode.IDLE.value
        svc._files_deleted_total = 0
        svc._cloud_sync_fallback = False
        svc._last_cleanup_at = None
        svc._maintenance_task = None
        svc._last_wal_checkpoint_at = time.monotonic()
        svc._refresh_config = AsyncMock()
        svc._run_reconciliation_audit_once = AsyncMock()
        svc._run_detection_retention = AsyncMock()
        svc._run_wal_checkpoint = AsyncMock()
        svc._run_journal_pruning = AsyncMock()
        return svc

    async def test_hung_indexer_turns_liveness_red_while_maintenance_and_upload_run(
        self,
    ) -> None:
        """M2: A wedged Indexer must turn ``health.is_live()`` False despite background tasks."""
        import contextlib

        svc = self._make_liveness_service(liveness_timeout=0.25)
        never = asyncio.Event()
        hung = asyncio.Event()
        calls = 0

        async def hanging_index(*_: object, **__: object) -> indexer.IndexResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                return indexer.IndexResult()
            hung.set()
            await never.wait()
            return indexer.IndexResult()

        async def active_upload_loop(worker_self: Any) -> None:
            on_progress = getattr(worker_self, "_on_progress", None)
            while not svc._shutdown_event.is_set():
                if callable(on_progress):
                    on_progress()
                else:
                    svc.health.touch()
                await asyncio.sleep(0.02)

        cleanup = AsyncMock(
            return_value=janitor.JanitorResult(mode=RetentionMode.IDLE, disk_usage_percent=1.0)
        )
        with (
            patch("silvasonic.processor.__main__.MAINTENANCE_TICK_S", 0.01),
            patch("silvasonic.processor.upload_worker.UploadWorker.run", active_upload_loop),
            patch("silvasonic.processor.__main__.EnrichmentTask") as enrichment,
            patch("silvasonic.processor.__main__.get_session"),
            patch("silvasonic.processor.__main__.indexer.index_recordings", hanging_index),
            patch("silvasonic.processor.__main__.janitor.run_cleanup_safe", cleanup),
        ):
            enrichment.for_analyzers.return_value.stop = AsyncMock()
            task = asyncio.create_task(svc.run())
            try:
                await asyncio.wait_for(hung.wait(), timeout=2.0)
                await asyncio.sleep(0.7)  # > 2.5x liveness_timeout while Indexer is hung
                live = svc.health.is_live()
            finally:
                svc._shutdown_event.set()
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        assert live is False, "hung Indexer must turn HealthMonitor.is_live() False"

    async def test_hung_maintenance_turns_liveness_red_while_progressing_pass_stays_live(
        self,
    ) -> None:
        """M2: Progressing Janitor pass stays live; hung Janitor turns ``is_live()`` False."""
        import contextlib

        svc = self._make_liveness_service(liveness_timeout=0.25)
        never = asyncio.Event()
        slow_done = asyncio.Event()
        hung = asyncio.Event()
        calls = 0

        async def slow_then_hanging_cleanup(
            *_args: Any, on_progress: Any = None, **_kwargs: Any
        ) -> janitor.JanitorResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                # Legitimate long pass > liveness_timeout that touches on_progress each batch
                for _ in range(7):
                    if callable(on_progress):
                        on_progress()
                    await asyncio.sleep(0.05)
                slow_done.set()
                return janitor.JanitorResult(mode=RetentionMode.DEFENSIVE, disk_usage_percent=82.0)
            hung.set()
            await never.wait()
            return janitor.JanitorResult(mode=RetentionMode.IDLE, disk_usage_percent=1.0)

        with (
            patch("silvasonic.processor.__main__.MAINTENANCE_TICK_S", 0.01),
            patch("silvasonic.processor.upload_worker.UploadWorker") as worker,
            patch("silvasonic.processor.__main__.EnrichmentTask") as enrichment,
            patch("silvasonic.processor.__main__.get_session"),
            patch(
                "silvasonic.processor.__main__.indexer.index_recordings",
                AsyncMock(return_value=indexer.IndexResult()),
            ),
            patch(
                "silvasonic.processor.__main__.janitor.run_cleanup_safe",
                slow_then_hanging_cleanup,
            ),
        ):
            worker.return_value.run = AsyncMock()
            enrichment.for_analyzers.return_value.stop = AsyncMock()
            task = asyncio.create_task(svc.run())
            try:
                await asyncio.wait_for(slow_done.wait(), timeout=2.0)
                live_during_progress = svc.health.is_live()
                await asyncio.wait_for(hung.wait(), timeout=2.0)
                await asyncio.sleep(0.75)  # > 2.5x liveness_timeout after maintenance hangs
                live_after_hang = svc.health.is_live()
            finally:
                svc._shutdown_event.set()
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        assert live_during_progress is True
        assert live_after_hang is False, "hung Janitor must turn HealthMonitor.is_live() False"

    async def test_slow_panic_walk_keeps_process_live(self, tmp_path: Path) -> None:
        """M1: A slow but steadily progressing Panic walk must not turn liveness red."""
        import contextlib
        import os
        import threading
        import time

        raw_dir = tmp_path / "mic-01" / "data" / "raw"
        raw_dir.mkdir(parents=True)
        for idx in range(30):
            (raw_dir / f"2026-12-01T00-00-{idx:02d}Z_10s_1a2b3c4d_{idx:08d}.flac").write_bytes(b"x")

        svc = self._make_liveness_service(liveness_timeout=0.25)
        walk_started = asyncio.Event()
        walk_done = asyncio.Event()
        stop_walk = threading.Event()
        loop = asyncio.get_running_loop()
        real_scandir = os.scandir

        class _SlowEntry:
            def __init__(self, inner: os.DirEntry[str]) -> None:
                self._inner = inner
                self.name = inner.name
                self.path = inner.path

            def is_file(self, *, follow_symlinks: bool = True) -> bool:
                return self._inner.is_file(follow_symlinks=follow_symlinks)

            def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
                loop.call_soon_threadsafe(walk_started.set)
                if not stop_walk.is_set():
                    time.sleep(0.04)
                return self._inner.stat(follow_symlinks=follow_symlinks)

        class _SlowScandir:
            def __init__(self, target: Any) -> None:
                self._ctx = real_scandir(target)

            def __enter__(self) -> _SlowScandir:
                self._ctx.__enter__()
                return self

            def __iter__(self) -> Any:
                return (_SlowEntry(e) for e in self._ctx)

            def __exit__(self, *exc: Any) -> Any:
                try:
                    return self._ctx.__exit__(*exc)
                finally:
                    loop.call_soon_threadsafe(walk_done.set)

        def wrapping_scandir(path: Any = ".") -> Any:
            if Path(path) == raw_dir:
                return _SlowScandir(path)
            return real_scandir(path)

        async def panic_cleanup(*_a: Any, on_progress: Any = None, **_k: Any) -> Any:
            await janitor.filesystem_fallback(
                tmp_path,
                5,
                reason="db_unavailable",
                stop_below_percent=100.0,
                on_progress=on_progress,
            )
            return janitor.JanitorResult(mode=RetentionMode.PANIC, disk_usage_percent=96.0)

        with (
            patch("silvasonic.processor.__main__.MAINTENANCE_TICK_S", 0.01),
            patch("silvasonic.processor.upload_worker.UploadWorker") as worker,
            patch("silvasonic.processor.__main__.EnrichmentTask") as enrichment,
            patch("silvasonic.processor.__main__.get_session"),
            patch(
                "silvasonic.processor.__main__.indexer.index_recordings",
                AsyncMock(return_value=indexer.IndexResult()),
            ),
            patch("silvasonic.processor.__main__.janitor.run_cleanup_safe", panic_cleanup),
            patch("silvasonic.processor.janitor.os.scandir", wrapping_scandir),
        ):
            worker.return_value.run = AsyncMock()
            enrichment.for_analyzers.return_value.stop = AsyncMock()
            task = asyncio.create_task(svc.run())
            try:
                await asyncio.wait_for(walk_started.wait(), timeout=2.0)
                await asyncio.sleep(0.85)  # still walking (1.2 s total, > 3x liveness_timeout)
                live_mid_walk = svc.health.is_live()
                still_walking = not walk_done.is_set()
            finally:
                stop_walk.set()
                svc._shutdown_event.set()
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(walk_done.wait(), timeout=2.0)

        assert still_walking is True
        assert live_mid_walk is True, "a progressing Panic walk must not turn liveness red"
