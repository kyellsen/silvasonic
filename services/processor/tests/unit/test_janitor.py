"""Unit tests for Janitor — Data retention & storage management.

Covers:
- Retention mode evaluation (idle/housekeeping/defensive/panic)
- Deletion criteria per mode (with and without Cloud-Sync-Fallback)
- Soft delete pattern (physical file removal + DB flag update)
- Panic filesystem fallback (mtime-based blind cleanup)
- Batch size enforcement
- Heartbeat metrics reporting
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.core.schemas.settings import StorageSettings
from silvasonic.processor.janitor import (
    JanitorResult,
    RetentionMode,
    _Clip,
    _unlink_clips,
    delete_files,
    evaluate_mode,
    get_disk_usage,
    get_disk_writable,
    panic_filesystem_fallback,
    run_cleanup,
)

pytestmark = [pytest.mark.unit]


# ---------------------------------------------------------------------------
# Mode Evaluation
# ---------------------------------------------------------------------------


class TestEvaluateMode:
    """Tests for evaluate_mode() threshold logic."""

    def test_idle_below_all_thresholds(self) -> None:
        """60% usage → mode idle, no deletions needed."""
        settings = StorageSettings()
        assert evaluate_mode(60.0, settings) == RetentionMode.IDLE

    def test_housekeeping_mode_triggers(self) -> None:
        """75% usage → mode housekeeping."""
        settings = StorageSettings()
        assert evaluate_mode(75.0, settings) == RetentionMode.HOUSEKEEPING

    def test_defensive_mode_triggers(self) -> None:
        """85% usage → mode defensive."""
        settings = StorageSettings()
        assert evaluate_mode(85.0, settings) == RetentionMode.DEFENSIVE

    def test_panic_mode_triggers(self) -> None:
        """95% usage → mode panic."""
        settings = StorageSettings()
        assert evaluate_mode(95.0, settings) == RetentionMode.PANIC

    def test_exact_threshold_warning(self) -> None:
        """Exactly 70.0% → housekeeping (inclusive)."""
        settings = StorageSettings()
        assert evaluate_mode(70.0, settings) == RetentionMode.HOUSEKEEPING

    def test_exact_threshold_critical(self) -> None:
        """Exactly 80.0% → defensive (inclusive)."""
        settings = StorageSettings()
        assert evaluate_mode(80.0, settings) == RetentionMode.DEFENSIVE

    def test_exact_threshold_emergency(self) -> None:
        """Exactly 90.0% → panic (inclusive)."""
        settings = StorageSettings()
        assert evaluate_mode(90.0, settings) == RetentionMode.PANIC


# ---------------------------------------------------------------------------
# Disk Usage
# ---------------------------------------------------------------------------


class TestGetDiskUsage:
    """Tests for get_disk_usage()."""

    async def test_returns_percentage(self, tmp_path: Path) -> None:
        """get_disk_usage returns a float percentage."""
        pct = await get_disk_usage(tmp_path)
        assert isinstance(pct, float)
        assert 0.0 <= pct <= 100.0

    async def test_root_reserve_is_left_out(self, tmp_path: Path) -> None:
        """5 % reserved for root: the share of the writable space, as GET /storage."""
        usage = SimpleNamespace(total=1000, used=500, free=450)
        with patch("shutil.disk_usage", return_value=usage):
            assert await get_disk_usage(tmp_path) == pytest.approx(52.63, abs=0.01)

    async def test_writable_bytes_leave_out_the_reserve(self, tmp_path: Path) -> None:
        """The base of the estimate after a batch is ``used + free``, not the total.

        A batch's freed bytes lower the estimate by ``freed / writable``; with
        the total as base the estimate would fall too slowly and the batches
        go on past the threshold the measure already shows.
        """
        usage = SimpleNamespace(total=1000, used=500, free=450)
        with patch("shutil.disk_usage", return_value=usage):
            assert await get_disk_writable(tmp_path) == 950


# ---------------------------------------------------------------------------
# File Deletion
# ---------------------------------------------------------------------------


class TestDeleteFiles:
    """Tests for delete_files() physical removal."""

    async def test_deletes_existing_files(self, tmp_path: Path) -> None:
        """Both raw and processed WAV files are deleted."""
        raw = tmp_path / "sensor" / "data" / "raw" / "test.wav"
        proc = tmp_path / "sensor" / "data" / "processed" / "test.wav"
        raw.parent.mkdir(parents=True)
        proc.parent.mkdir(parents=True)
        raw.write_bytes(b"\x00" * 100)
        proc.write_bytes(b"\x00" * 100)

        removed = await delete_files(
            tmp_path, "sensor/data/raw/test.wav", "sensor/data/processed/test.wav"
        )
        assert removed == 2
        assert not raw.exists()
        assert not proc.exists()

    async def test_missing_file_no_error(self, tmp_path: Path) -> None:
        """Non-existing files are gracefully skipped."""
        removed = await delete_files(tmp_path, "nonexistent/raw.wav", "nonexistent/proc.wav")
        assert removed == 0


def _clip(clip_path: str, detection_id: str = "d1", analyzer: str = "birdnet") -> _Clip:
    return _Clip(detection_id, "r1", analyzer, clip_path)


class TestUnlinkClips:
    """Tests for _unlink_clips(): the clips of deleted recordings."""

    def test_deletes_physical_files(self, tmp_path: Path) -> None:
        """A clip is unlinked and its detection reported as cleared."""
        clip_path = tmp_path / "birdnet" / "clips" / "123.wav"
        clip_path.parent.mkdir(parents=True)
        clip_path.write_bytes(b"\x00")

        removed, failed = _unlink_clips(tmp_path, [_clip("clips/123.wav")])

        assert removed == ["d1"]
        assert failed == []
        assert not clip_path.exists()

    def test_missing_files_are_graceful(self, tmp_path: Path) -> None:
        """A clip already gone counts as removed, so its row is cleared."""
        removed, failed = _unlink_clips(tmp_path, [_clip("clips/missing.wav")])

        assert removed == ["d1"]
        assert failed == []

    def test_path_traversal_blocked(self, tmp_path: Path) -> None:
        """A clip_path that leaves the workspace is neither unlinked nor cleared, but reported."""
        removed, failed = _unlink_clips(tmp_path, [_clip("../../etc/passwd")])

        assert removed == []
        assert [clip.clip_path for clip, _ in failed] == ["../../etc/passwd"]

    def test_clip_in_another_workspace_is_not_unlinked(self, tmp_path: Path) -> None:
        """A path into the recorder's workspace names no clip: the recording stays (S-03)."""
        recording = tmp_path / "recorder" / "mic" / "data" / "raw" / "seg.wav"
        recording.parent.mkdir(parents=True)
        recording.write_bytes(b"RIFF")

        removed, failed = _unlink_clips(tmp_path, [_clip("../recorder/mic/data/raw/seg.wav")])

        assert recording.exists()
        assert removed == []
        assert len(failed) == 1

    def test_oserror_fails_only_that_clip(self, tmp_path: Path) -> None:
        """A clip that cannot be removed is reported; the others are removed."""
        ok_file = tmp_path / "birdnet" / "clips" / "ok.wav"
        ok_file.parent.mkdir(parents=True)
        ok_file.write_bytes(b"\x00")
        (tmp_path / "birdnet" / "clips" / "broken.wav").write_bytes(b"\x00")
        original_unlink = Path.unlink

        def selective_unlink(self_path: Path, missing_ok: bool = False) -> None:
            if self_path.name == "broken.wav":
                raise OSError("Permission denied")
            original_unlink(self_path, missing_ok=missing_ok)

        clips = [_clip("clips/broken.wav", "d-broken"), _clip("clips/ok.wav", "d-ok")]
        with patch.object(Path, "unlink", selective_unlink):
            removed, failed = _unlink_clips(tmp_path, clips)

        assert removed == ["d-ok"]
        assert [clip.detection_id for clip, _ in failed] == ["d-broken"]


# ---------------------------------------------------------------------------
# Panic Filesystem Fallback
# ---------------------------------------------------------------------------


class TestPanicFilesystemFallback:
    """Tests for panic_filesystem_fallback() mtime-based cleanup."""

    async def test_deletes_oldest_first(self, tmp_path: Path) -> None:
        """Oldest files (by mtime) are deleted first."""
        sensor_dir = tmp_path / "sensor" / "data" / "processed"
        sensor_dir.mkdir(parents=True)

        # Create 3 files with different mtimes
        for i, name in enumerate(["old.wav", "mid.wav", "new.wav"]):
            f = sensor_dir / name
            f.write_bytes(b"\x00" * 100)
            os.utime(f, (1000 + i * 100, 1000 + i * 100))

        deleted = await panic_filesystem_fallback(tmp_path, batch_size=2)
        assert deleted == 2
        # Only newest should remain
        remaining = list(sensor_dir.glob("*.wav"))
        assert len(remaining) == 1
        assert remaining[0].name == "new.wav"

    async def test_batch_size_limits_deletion(self, tmp_path: Path) -> None:
        """Batch size limits the number of files deleted."""
        sensor_dir = tmp_path / "sensor" / "data" / "raw"
        sensor_dir.mkdir(parents=True)

        for i in range(10):
            (sensor_dir / f"file_{i:02d}.wav").write_bytes(b"\x00" * 100)

        deleted = await panic_filesystem_fallback(tmp_path, batch_size=3)
        assert deleted == 3
        remaining = list(sensor_dir.glob("*.wav"))
        assert len(remaining) == 7

    async def test_empty_workspace_returns_zero(self, tmp_path: Path) -> None:
        """Empty workspace → 0 files deleted, no crash."""
        deleted = await panic_filesystem_fallback(tmp_path, batch_size=50)
        assert deleted == 0

    async def test_file_gone_before_unlink_is_not_counted(self, tmp_path: Path) -> None:
        """A file that vanishes between the walk and the unlink (a race) is skipped."""
        sensor_dir = tmp_path / "sensor" / "data" / "processed"
        sensor_dir.mkdir(parents=True)
        (sensor_dir / "vanished.wav").write_bytes(b"\x00" * 100)

        with patch.object(Path, "lstat", side_effect=FileNotFoundError("File vanished")):
            deleted = await panic_filesystem_fallback(tmp_path, batch_size=10)

        assert deleted == 0

    async def test_unlink_oserror_logged(self, tmp_path: Path) -> None:
        """OSError during unlink is caught and logged, file not counted."""
        sensor_dir = tmp_path / "sensor" / "data" / "processed"
        sensor_dir.mkdir(parents=True)
        f = sensor_dir / "locked.wav"
        f.write_bytes(b"\x00" * 100)

        with patch.object(Path, "unlink", side_effect=OSError("Permission denied")):
            deleted = await panic_filesystem_fallback(tmp_path, batch_size=10)

        assert deleted == 0


# ---------------------------------------------------------------------------
# run_cleanup_safe (DB-failure wrapper)
# ---------------------------------------------------------------------------


class TestRunCleanupSafe:
    """Tests for run_cleanup_safe() — the top-level entry point with DB-failure protection."""

    async def test_idle_returns_immediately(self) -> None:
        """Below all thresholds → idle result, no session created."""
        from silvasonic.processor.janitor import run_cleanup_safe

        settings = StorageSettings()
        with patch("silvasonic.processor.janitor.get_disk_usage", return_value=50.0):
            result = await run_cleanup_safe(Path("/data"), settings)

        assert result.mode == RetentionMode.IDLE
        assert result.recordings_deleted == 0

    async def test_normal_flow_delegates_to_run_cleanup(self) -> None:
        """Above threshold + DB available → delegates to run_cleanup."""
        from silvasonic.processor.janitor import run_cleanup_safe

        settings = StorageSettings()
        mock_session = AsyncMock()
        mock_result_cloud_sync = MagicMock()
        mock_result_cloud_sync.fetchone.return_value = None
        mock_result_analysis = MagicMock()
        mock_result_analysis.fetchone.return_value = (1,)
        mock_result_find = MagicMock()
        mock_result_find.fetchall.return_value = []
        mock_session.execute.side_effect = [
            mock_result_cloud_sync,
            mock_result_analysis,
            mock_result_find,
        ]

        mock_ctx = MagicMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_session)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)

        with (
            patch("silvasonic.processor.janitor.get_disk_usage", return_value=75.0),
            patch("silvasonic.core.database.session.get_session", return_value=mock_ctx),
        ):
            result = await run_cleanup_safe(Path("/data"), settings)

        assert result.mode == RetentionMode.HOUSEKEEPING
        assert result.recordings_deleted == 0

    async def test_db_failure_in_panic_triggers_filesystem_fallback(
        self,
        tmp_path: Path,
    ) -> None:
        """DB failure during Panic → falls back to mtime-based filesystem cleanup."""
        from silvasonic.processor.janitor import run_cleanup_safe

        settings = StorageSettings()

        # Create WAV files to delete
        sensor_dir = tmp_path / "mic" / "data" / "processed"
        sensor_dir.mkdir(parents=True)
        (sensor_dir / "old.wav").write_bytes(b"\x00" * 100)

        with (
            patch("silvasonic.processor.janitor.get_disk_usage", return_value=95.0),
            patch("shutil.disk_usage", return_value=_usage(1000, 950)),
            patch(
                "silvasonic.core.database.session.get_session",
                side_effect=ConnectionError("DB unreachable"),
            ),
        ):
            result = await run_cleanup_safe(tmp_path, settings)

        assert result.mode == RetentionMode.PANIC
        assert result.recordings_deleted == 1
        assert not (sensor_dir / "old.wav").exists()

    async def test_db_failure_in_housekeeping_skips_safely(self) -> None:
        """DB failure during Housekeeping → skips cycle, no data loss."""
        from silvasonic.processor.janitor import run_cleanup_safe

        settings = StorageSettings()

        with (
            patch("silvasonic.processor.janitor.get_disk_usage", return_value=75.0),
            patch(
                "silvasonic.core.database.session.get_session",
                side_effect=ConnectionError("DB unreachable"),
            ),
        ):
            result = await run_cleanup_safe(Path("/data"), settings)

        assert result.mode == RetentionMode.HOUSEKEEPING
        assert result.recordings_deleted == 0

    async def test_cleanup_error_is_reported_not_swallowed(self) -> None:
        """An error from run_cleanup with a working DB is counted and named (X-10)."""
        from silvasonic.processor.janitor import run_cleanup_safe
        from sqlalchemy.exc import IntegrityError

        mock_ctx = MagicMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=AsyncMock())
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        for pct, mode in ((75.0, RetentionMode.HOUSEKEEPING), (85.0, RetentionMode.DEFENSIVE)):
            with (
                patch("silvasonic.processor.janitor.get_disk_usage", return_value=pct),
                patch("silvasonic.core.database.session.get_session", return_value=mock_ctx),
                patch(
                    "silvasonic.processor.janitor.run_cleanup",
                    side_effect=IntegrityError("UPDATE recordings", {}, Exception("constraint")),
                ),
            ):
                result = await run_cleanup_safe(Path("/data"), StorageSettings())

            assert result.mode == mode
            assert result.errors == 1
            assert result.error == "IntegrityError"

    async def test_database_error_inside_the_cycle_reaches_the_result(self) -> None:
        """run_cleanup's own database error leaves the result unhealthy, never green."""
        from silvasonic.processor.janitor import run_cleanup_safe

        mock_ctx = MagicMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=AsyncMock())
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        failed = JanitorResult(
            mode=RetentionMode.DEFENSIVE,
            disk_usage_percent=85.0,
            errors=1,
            error="OperationalError",
        )
        with (
            patch("silvasonic.processor.janitor.get_disk_usage", return_value=85.0),
            patch("silvasonic.core.database.session.get_session", return_value=mock_ctx),
            patch("silvasonic.processor.janitor.run_cleanup", return_value=failed),
            patch("silvasonic.processor.janitor.panic_filesystem_fallback") as fallback,
        ):
            result = await run_cleanup_safe(Path("/data"), StorageSettings())

        assert (result.errors, result.error) == (1, "OperationalError")
        fallback.assert_not_called()

    async def test_db_failure_in_defensive_skips_safely(self) -> None:
        """DB failure during Defensive → skips cycle, no data loss."""
        from silvasonic.processor.janitor import run_cleanup_safe

        settings = StorageSettings()

        with (
            patch("silvasonic.processor.janitor.get_disk_usage", return_value=85.0),
            patch(
                "silvasonic.core.database.session.get_session",
                side_effect=ConnectionError("DB unreachable"),
            ),
        ):
            result = await run_cleanup_safe(Path("/data"), settings)

        assert result.mode == RetentionMode.DEFENSIVE
        assert result.recordings_deleted == 0


class TestFilesystemFallbackReason:
    """When Panic deletes past the database (filesystem_fallback_reason)."""

    @pytest.mark.parametrize(
        ("result", "disk_after", "expected"),
        [
            # The database pass ran out of rows, the disk is still full
            (
                JanitorResult(RetentionMode.PANIC, 95.0, rows_exhausted=True),
                95.0,
                "no_deletable_rows",
            ),
            (
                JanitorResult(RetentionMode.PANIC, 95.0, rows_exhausted=True),
                90.0,
                "no_deletable_rows",
            ),
            # ... even after deleting the fresh rows of another microphone
            (
                JanitorResult(RetentionMode.PANIC, 95.0, 6, batches=1, rows_exhausted=True),
                95.0,
                "no_deletable_rows",
            ),
            # Below emergency again by the time the cycle ended: no fallback
            (JanitorResult(RetentionMode.PANIC, 95.0, rows_exhausted=True), 89.9, None),
            # Rows left when the pass ended (its budget): the next cycle goes on
            (JanitorResult(RetentionMode.PANIC, 95.0, recordings_deleted=5, batches=1), 95.0, None),
            # Rows found but none removable (workspace not writable): no fallback
            (JanitorResult(RetentionMode.PANIC, 95.0, errors=2, batches=1), 95.0, None),
            # Database error before anything was deleted
            (JanitorResult(RetentionMode.PANIC, 95.0, errors=1, error="X"), 95.0, "db_unavailable"),
            # Database error after some deletions: next cycle tries again
            (
                JanitorResult(RetentionMode.PANIC, 95.0, 2, errors=1, error="X", batches=1),
                95.0,
                None,
            ),
            # Never outside Panic
            (JanitorResult(RetentionMode.DEFENSIVE, 85.0, rows_exhausted=True), 95.0, None),
            (JanitorResult(RetentionMode.DEFENSIVE, 85.0, errors=1, error="X"), 85.0, None),
            (JanitorResult(RetentionMode.HOUSEKEEPING, 75.0), 95.0, None),
        ],
    )
    def test_reason(self, result: JanitorResult, disk_after: float, expected: str | None) -> None:
        """Only a Panic cycle the database could not free space in falls back."""
        from silvasonic.processor.janitor import filesystem_fallback_reason

        assert filesystem_fallback_reason(result, StorageSettings(), disk_after) == expected


def _usage(total: int, used: int) -> object:
    """What ``shutil.disk_usage`` returns."""
    from collections import namedtuple

    return namedtuple("usage", "total used free")(total, used, total - used)


def _cleanup_ctx() -> MagicMock:
    """A ``get_session()`` context manager whose session is never used."""
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=AsyncMock())
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


class TestNoDeletableRowsFallback:
    """Panic with a healthy database that holds no deletable row: files the Indexer never booked."""

    async def test_falls_back_and_names_the_reason(self, tmp_path: Path) -> None:
        """No row, disk still full → oldest segments deleted by mtime, reason logged."""
        from silvasonic.processor.janitor import run_cleanup_safe

        data = tmp_path / "mic" / "data" / "raw"
        data.mkdir(parents=True)
        (data / "old.wav").write_bytes(b"\x00" * 10)
        no_rows = JanitorResult(RetentionMode.PANIC, 95.0, rows_exhausted=True)
        # The booking runs for real against a session whose query finds no row
        ctx = _cleanup_ctx()
        session = ctx.__aenter__.return_value
        session.execute.return_value = MagicMock(fetchall=MagicMock(return_value=[]))
        with (
            patch("silvasonic.processor.janitor.get_disk_usage", return_value=95.0),
            patch("shutil.disk_usage", return_value=_usage(1000, 905)),
            patch("silvasonic.core.database.session.get_session", return_value=ctx),
            patch("silvasonic.processor.janitor.run_cleanup", return_value=no_rows),
            patch("silvasonic.processor.janitor.log") as mock_log,
        ):
            result = await run_cleanup_safe(tmp_path, StorageSettings())

        assert result.filesystem_fallback == "no_deletable_rows"
        assert (result.recordings_deleted, result.errors, result.error) == (1, 0, None)
        assert result.bytes_freed == 10
        assert not (data / "old.wav").exists()
        critical = mock_log.critical.call_args_list
        assert [c.args[0] for c in critical] == ["janitor.no_deletable_rows_panic_fallback"]
        assert critical[0].kwargs["reason"] == "no_deletable_rows"
        complete = [
            c
            for c in mock_log.warning.call_args_list
            if c.args[0] == "janitor.panic_fallback_complete"
        ]
        assert [c.kwargs["reason"] for c in complete] == ["no_deletable_rows"]
        assert complete[0].kwargs["oldest_file"] == "mic/data/raw/old.wav"
        assert "janitor.db_unavailable_skipped" not in str(mock_log.warning.call_args_list)
        # The booking looked up the deleted file's row, found none and booked nothing
        [booking] = session.execute.await_args_list
        assert booking.args[1] == {"paths": ["mic/data/raw/old.wav"]}
        assert complete[0].kwargs["rows_booked"] == 0
        assert "janitor.fallback_booking_failed" not in str(mock_log.error.call_args_list)

    async def test_disk_below_emergency_after_the_cycle_keeps_files(self, tmp_path: Path) -> None:
        """No row, but the disk measured after the cycle is below emergency → no fallback."""
        from silvasonic.processor.janitor import run_cleanup_safe

        data = tmp_path / "mic" / "data" / "raw"
        data.mkdir(parents=True)
        (data / "old.wav").write_bytes(b"\x00" * 10)
        with (
            patch("silvasonic.processor.janitor.get_disk_usage", side_effect=[95.0, 89.0]),
            patch("silvasonic.core.database.session.get_session", return_value=_cleanup_ctx()),
            patch(
                "silvasonic.processor.janitor.run_cleanup",
                return_value=JanitorResult(RetentionMode.PANIC, 95.0, rows_exhausted=True),
            ),
        ):
            result = await run_cleanup_safe(tmp_path, StorageSettings())

        assert result.filesystem_fallback is None
        assert (data / "old.wav").exists()

    async def test_rows_left_means_no_fallback(self, tmp_path: Path) -> None:
        """The pass ended with rows left (budget) → no fallback, even at 95 %."""
        from silvasonic.processor.janitor import run_cleanup_safe

        data = tmp_path / "mic" / "data" / "raw"
        data.mkdir(parents=True)
        (data / "old.wav").write_bytes(b"\x00" * 10)
        with (
            patch("silvasonic.processor.janitor.get_disk_usage", return_value=95.0),
            patch("silvasonic.core.database.session.get_session", return_value=_cleanup_ctx()),
            patch(
                "silvasonic.processor.janitor.run_cleanup",
                return_value=JanitorResult(RetentionMode.PANIC, 95.0, 50, batches=1),
            ),
        ):
            result = await run_cleanup_safe(tmp_path, StorageSettings())

        assert result.filesystem_fallback is None
        assert (data / "old.wav").exists()

    async def test_booking_failure_is_logged_not_raised(self, tmp_path: Path) -> None:
        """The database is down: files go, booking them fails, the cycle still reports."""
        from silvasonic.processor.janitor import run_cleanup_safe

        data = tmp_path / "mic" / "data" / "raw"
        data.mkdir(parents=True)
        (data / "old.wav").write_bytes(b"\x00" * 10)
        with (
            patch("silvasonic.processor.janitor.get_disk_usage", return_value=95.0),
            patch("shutil.disk_usage", return_value=_usage(1000, 905)),
            patch(
                "silvasonic.core.database.session.get_session",
                side_effect=ConnectionError("DB unreachable"),
            ),
            patch("silvasonic.processor.janitor.log") as mock_log,
        ):
            result = await run_cleanup_safe(tmp_path, StorageSettings())

        assert (result.filesystem_fallback, result.recordings_deleted) == ("db_unavailable", 1)
        assert not (data / "old.wav").exists()
        errors = [c.args[0] for c in mock_log.error.call_args_list]
        assert "janitor.fallback_booking_failed" in errors
        complete = [
            c
            for c in mock_log.warning.call_args_list
            if c.args[0] == "janitor.panic_fallback_complete"
        ]
        assert complete[0].kwargs["rows_booked"] is None

    async def test_db_error_reason_is_db_unavailable(self, tmp_path: Path) -> None:
        """The database-error fallback keeps its own reason."""
        from silvasonic.processor.janitor import run_cleanup_safe

        with (
            patch("silvasonic.processor.janitor.get_disk_usage", return_value=95.0),
            patch(
                "silvasonic.core.database.session.get_session",
                side_effect=ConnectionError("DB unreachable"),
            ),
            patch("silvasonic.processor.janitor.log") as mock_log,
        ):
            result = await run_cleanup_safe(tmp_path, StorageSettings())

        assert result.filesystem_fallback == "db_unavailable"
        assert [c.args[0] for c in mock_log.critical.call_args_list] == [
            "janitor.db_unavailable_panic_fallback"
        ]


class TestFallbackTouchesOnlyFinishedSegments:
    """The filesystem fallback deletes finished segments under the workspace only."""

    async def test_buffer_is_never_touched(self, tmp_path: Path) -> None:
        """The segment the Recorder writes lies in .buffer/, never a candidate, even if oldest."""
        writing = tmp_path / "mic" / ".buffer" / "raw" / "run_00000007.wav"
        writing.parent.mkdir(parents=True)
        writing.write_bytes(b"\x00" * 10)
        os.utime(writing, (100, 100))
        finished = tmp_path / "mic" / "data" / "raw" / "2026-12-06T08-00-00Z.wav"
        finished.parent.mkdir(parents=True)
        finished.write_bytes(b"\x00" * 10)
        os.utime(finished, (5000, 5000))

        deleted = await panic_filesystem_fallback(tmp_path, batch_size=50, reason="x")

        assert deleted == 1
        assert writing.exists()
        assert not finished.exists()

    async def test_symlink_out_of_the_workspace_is_skipped(self, tmp_path: Path) -> None:
        """A workspace symlinked elsewhere is not followed out of recordings_dir."""
        recordings = tmp_path / "recorder"
        recordings.mkdir()
        outside = tmp_path / "elsewhere" / "data" / "raw"
        outside.mkdir(parents=True)
        (outside / "precious.wav").write_bytes(b"\x00" * 10)
        (recordings / "mic").symlink_to(tmp_path / "elsewhere", target_is_directory=True)

        deleted = await panic_filesystem_fallback(recordings, batch_size=50)

        assert deleted == 0
        assert (outside / "precious.wav").exists()

    async def test_pair_is_deleted_together(self, tmp_path: Path) -> None:
        """Raw and processed of one segment count as one and go together."""
        for stream in ("raw", "processed"):
            path = tmp_path / "mic" / "data" / stream / "seg.wav"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"\x00" * 10)

        assert await panic_filesystem_fallback(tmp_path, batch_size=1) == 1
        assert not list(tmp_path.glob("mic/data/*/*.wav"))

    @staticmethod
    def _segments(tmp_path: Path, count: int) -> Path:
        data = tmp_path / "mic" / "data" / "raw"
        data.mkdir(parents=True)
        for i in range(count):
            path = data / f"seg_{i}.wav"
            path.write_bytes(b"\x00" * 10)
            os.utime(path, (1000 + i, 1000 + i))
        return data

    async def test_batch_after_batch_until_below_the_threshold(self, tmp_path: Path) -> None:
        """Batches go on while the disk stays full and stop once it is below the threshold."""
        data = self._segments(tmp_path, 6)
        # 950 of 1000 used: 90 % needs 50 bytes, five segments of 10 bytes
        with patch("shutil.disk_usage", return_value=_usage(1000, 950)):
            deleted = await panic_filesystem_fallback(
                tmp_path, batch_size=2, stop_below_percent=90.0
            )

        # The estimate from the bytes freed: 930, 910, 890 → three batches
        assert deleted == 6
        assert not list(data.glob("*.wav"))

    async def test_threshold_is_a_share_of_the_writable_space(self, tmp_path: Path) -> None:
        """With root's reserve, 88 % of the total is 92.6 % of what can be written."""
        data = self._segments(tmp_path, 6)
        # 880 used, 70 free, 50 reserved: 90 % of 950 needs 25 bytes
        reserved = SimpleNamespace(total=1000, used=880, free=70)
        with patch("shutil.disk_usage", return_value=reserved):
            deleted = await panic_filesystem_fallback(
                tmp_path, batch_size=2, stop_below_percent=90.0
            )

        # 860 of 950 is 90.5 %, 840 is 88.4 %: two batches
        assert deleted == 4
        assert sorted(p.name for p in data.glob("*.wav")) == ["seg_4.wav", "seg_5.wav"]

    async def test_stops_below_the_threshold_leaving_the_rest(self, tmp_path: Path) -> None:
        """Once below the threshold the newest segments stay."""
        data = self._segments(tmp_path, 6)
        with patch("shutil.disk_usage", return_value=_usage(1000, 925)):
            deleted = await panic_filesystem_fallback(
                tmp_path, batch_size=2, stop_below_percent=90.0
            )

        # 925 → 905 → 885: two batches, the two newest stay
        assert deleted == 4
        assert sorted(p.name for p in data.glob("*.wav")) == ["seg_4.wav", "seg_5.wav"]

    async def test_first_batch_runs_even_without_budget(self, tmp_path: Path) -> None:
        """No time left: the first batch is still deleted, then the budget is logged."""
        data = self._segments(tmp_path, 3)

        with (
            patch("shutil.disk_usage", return_value=_usage(1000, 920)),
            patch("silvasonic.processor.janitor.log") as mock_log,
        ):
            deleted = await panic_filesystem_fallback(
                tmp_path,
                batch_size=1,
                reason="no_deletable_rows",
                stop_below_percent=90.0,
                time_budget_s=0.0,
            )

        assert deleted == 1
        assert sorted(p.name for p in data.glob("*.wav")) == ["seg_1.wav", "seg_2.wav"]
        budget = [
            c for c in mock_log.warning.call_args_list if c.args[0] == "janitor.cycle_budget_used"
        ]
        assert budget[0].kwargs["filesystem_fallback"] == "no_deletable_rows"

    async def test_slow_walk_does_not_use_the_budget(self, tmp_path: Path) -> None:
        """A walk slower than the budget still deletes: the budget starts after it."""
        import time as time_module

        import silvasonic.processor.janitor as janitor

        self._segments(tmp_path, 2)
        walk = janitor._finished_segment_files

        def slow_walk(
            recordings_dir: Path, streams_of: dict[str, list[Path]], totals: list[int]
        ) -> Iterator[Any]:
            time_module.sleep(0.2)
            yield from walk(recordings_dir, streams_of, totals)

        with (
            patch("shutil.disk_usage", return_value=_usage(1000, 915)),
            patch.object(janitor, "_finished_segment_files", slow_walk),
        ):
            deleted = await panic_filesystem_fallback(
                tmp_path, batch_size=2, stop_below_percent=90.0, time_budget_s=0.05
            )

        assert deleted == 2

    async def test_disk_full_of_something_else_deletes_nothing(self, tmp_path: Path) -> None:
        """All segments together cannot free enough: nothing is deleted, CRITICAL logged."""
        data = self._segments(tmp_path, 3)
        # 90 % needs 100 bytes, the segments hold 30
        with (
            patch("shutil.disk_usage", return_value=_usage(1000, 1000)),
            patch("silvasonic.processor.janitor.log") as mock_log,
        ):
            deleted = await panic_filesystem_fallback(
                tmp_path, batch_size=10, reason="no_deletable_rows", stop_below_percent=90.0
            )

        assert deleted == 0
        assert len(list(data.glob("*.wav"))) == 3
        critical = mock_log.critical.call_args_list
        assert [c.args[0] for c in critical] == ["janitor.disk_full_not_by_recordings"]
        assert (critical[0].kwargs["segment_bytes"], critical[0].kwargs["needed_bytes"]) == (
            30,
            100,
        )

    async def test_outcome_names_workspace_and_stream(self, tmp_path: Path) -> None:
        """Each deleted file is recorded with its path below recordings_dir, oldest first."""
        from silvasonic.processor.janitor import filesystem_fallback

        self._segments(tmp_path, 2)
        outcome = await filesystem_fallback(tmp_path, batch_size=2)

        assert outcome.deleted_paths == ["mic/data/raw/seg_0.wav", "mic/data/raw/seg_1.wav"]
        assert (outcome.segments, outcome.bytes_freed) == (2, 20)

    async def test_file_symlink_is_skipped(self, tmp_path: Path) -> None:
        """A file that is a symlink is never a candidate, nor is its target touched."""
        data = self._segments(tmp_path, 1)
        target = tmp_path / "elsewhere.wav"
        target.write_bytes(b"\x00" * 10)
        link = data / "linked.wav"
        link.symlink_to(target)
        os.utime(link, (1, 1), follow_symlinks=False)

        deleted = await panic_filesystem_fallback(tmp_path, batch_size=50)

        assert deleted == 1  # seg_0 only
        assert link.is_symlink()
        assert target.exists()

    async def test_below_the_threshold_by_now_deletes_nothing(self, tmp_path: Path) -> None:
        """The disk fell below the threshold before the thread measured: no batch."""
        data = self._segments(tmp_path, 3)
        with patch("shutil.disk_usage", return_value=_usage(1000, 899)):
            deleted = await panic_filesystem_fallback(
                tmp_path, batch_size=2, stop_below_percent=90.0
            )

        assert deleted == 0
        assert len(list(data.glob("*.wav"))) == 3


# ---------------------------------------------------------------------------
# run_cleanup — Deletion loop error handling
# ---------------------------------------------------------------------------


def _row(rec_id: str, name: str) -> tuple[str, str, str, int, int]:
    """A row of the deletable query: id, raw, processed, size, started_at."""
    return (rec_id, f"raw/{name}", f"proc/{name}", 200, 0)


def _cycle_session(rows: list[tuple[str, str, str, int, int]], *later: object) -> AsyncMock:
    """A session for one Housekeeping cycle that finds ``rows`` and no clips."""
    cloud_sync_result = MagicMock()
    cloud_sync_result.fetchone.return_value = None
    analysis_result = MagicMock()
    analysis_result.fetchone.return_value = (1,)
    find_result = MagicMock()
    find_result.fetchall.return_value = rows
    clips_result = MagicMock()
    clips_result.fetchall.return_value = []
    session = AsyncMock()
    session.execute.side_effect = [
        cloud_sync_result,
        analysis_result,
        find_result,
        clips_result,
        *later,
    ]
    return session


class TestRunCleanupErrorHandling:
    """Failures in a cycle are isolated, counted and reported (P-08, X-10).

    Domain invariants:
    - a recording whose files cannot be removed counts as an error and is
      not booked; the others of its batch are deleted and booked
    - a database error ends the cycle; it is counted and named, never raised
    - a worker-clip failure is counted, the recording is deleted all the same
    """

    async def _run(self, session: AsyncMock) -> JanitorResult:
        return await run_cleanup(
            session,
            Path("/data/recorder"),
            StorageSettings(),
            mode=RetentionMode.HOUSEKEEPING,
            disk_pct=75.0,
        )

    async def test_database_error_is_reported_not_raised(self) -> None:
        """A failing query ends the cycle with ``error`` set and one error counted."""
        from sqlalchemy.exc import OperationalError

        session = AsyncMock()
        session.execute.side_effect = OperationalError("SELECT", {}, Exception("locked"))

        result = await self._run(session)

        assert result.error == "OperationalError"
        assert result.errors == 1
        assert result.recordings_deleted == 0
        session.rollback.assert_awaited()
        session.commit.assert_not_awaited()

    async def test_failing_booking_is_reported(self) -> None:
        """The batch's transaction fails after the unlinks: reported, not raised."""
        from sqlalchemy.exc import OperationalError

        session = _cycle_session(
            [_row("1", "a.wav")], OperationalError("UPDATE", {}, Exception("disk full"))
        )
        with patch(
            "silvasonic.processor.janitor._unlink_recording_files", return_value=2
        ) as unlink:
            result = await self._run(session)

        unlink.assert_called_once()
        assert result.error == "OperationalError"
        assert result.errors == 1
        assert result.recordings_deleted == 0

    async def test_failing_recording_does_not_hold_up_the_others(self) -> None:
        """A recording whose files cannot be removed is not booked; the others are."""
        session = _cycle_session([_row("1", "a.wav"), _row("2", "b.wav")], MagicMock())

        def failing_first(_dir: Path, raw_path: str, _processed: str | None) -> int:
            if raw_path == "raw/a.wav":
                raise PermissionError("read-only")
            return 2

        with patch(
            "silvasonic.processor.janitor._unlink_recording_files", side_effect=failing_first
        ):
            result = await self._run(session)

        assert result.recordings_deleted == 1
        assert result.errors == 1
        assert result.error is None
        assert "proc/a.wav" in result.error_details
        update = session.execute.await_args_list[-1].args
        assert "UPDATE recordings" in str(update[0])
        assert update[1]["ids"] == ["2"]
        session.commit.assert_awaited_once()

    async def test_worker_clip_failure_does_not_abort_recording_deletion(self) -> None:
        """Worker-clip error is counted but the recording is deleted and booked."""
        session = _cycle_session([_row("1", "a.wav")], MagicMock())
        clip = _Clip("d1", "1", "birdnet", "clips/x.wav")

        with (
            patch("silvasonic.processor.janitor._find_clips", return_value=[clip]),
            patch("silvasonic.processor.janitor._unlink_recording_files", return_value=2),
            patch(
                "silvasonic.processor.janitor._unlink_clips",
                return_value=([], [(clip, OSError("clip locked"))]),
            ),
        ):
            result = await self._run(session)

        # Recording WAS deleted despite clip error
        assert result.recordings_deleted == 1
        # But clip error was counted
        assert result.errors == 1
        assert "proc/a.wav" in result.error_details
        session.commit.assert_awaited_once()


# ---------------------------------------------------------------------------
# Soft delete and the cloud_sync module switch
# ---------------------------------------------------------------------------


class TestSoftDeleteAndModuleSwitch:
    """soft_delete records time and cause; the fallback reads the modules table."""

    async def test_soft_delete_sets_deleted_at_and_retention_reason(self) -> None:
        """The Janitor's deletion sets deleted_at and deletion_reason 'retention'."""
        from silvasonic.processor.janitor import soft_delete

        session = AsyncMock()
        rec_id = uuid.UUID(int=7)
        await soft_delete(session, rec_id)

        args = session.execute.await_args_list[-1].args
        assert "deleted_at = :now" in str(args[0])
        params = dict(args[1])
        assert params.pop("now").tzinfo is not None
        assert params == {"id": rec_id, "reason": "retention"}

    @pytest.mark.parametrize(
        ("row", "expected"),
        [(None, False), ((False,), False), ((True,), True)],
    )
    async def test_cloud_sync_switch_from_modules(
        self, row: tuple[bool] | None, expected: bool
    ) -> None:
        """Absent, disabled or targetless cloud_sync → fallback; enabled with a target → none."""
        from silvasonic.processor.janitor import is_cloud_sync_enabled

        result = MagicMock()
        result.fetchone.return_value = row
        session = AsyncMock()
        session.execute = AsyncMock(return_value=result)

        assert await is_cloud_sync_enabled(session) is expected
        query = str(session.execute.await_args_list[-1].args[0])
        assert "FROM modules" in query
        assert "remote_type" in query


# ---------------------------------------------------------------------------
# Analysis-Fallback — no analyzer module switched on (N-07)
# ---------------------------------------------------------------------------


def _housekeeping_session(analyzers: list[str]) -> AsyncMock:
    """A session for one Housekeeping cycle: cloud_sync on, *analyzers* switched on."""
    cloud_sync_result = MagicMock()
    cloud_sync_result.fetchone.return_value = (True,)
    analysis_result = MagicMock()
    analysis_result.fetchall.return_value = [(a,) for a in analyzers]
    find_result = MagicMock()
    find_result.fetchall.return_value = []
    session = AsyncMock()
    session.execute.side_effect = [cloud_sync_result, analysis_result, find_result]
    return session


class TestAnalysisFallback:
    """Without an enabled analyzer, Housekeeping skips the fully-analysed condition."""

    @pytest.fixture(autouse=True)
    def _reset_logged_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import silvasonic.processor.janitor as janitor

        monkeypatch.setattr(janitor, "_logged_fallback", {})

    @pytest.mark.parametrize(("rows", "expected"), [([], []), ([("birdnet",)], ["birdnet"])])
    async def test_analysis_switch_from_modules(
        self, rows: list[tuple[str]], expected: list[str]
    ) -> None:
        """The enabled analyzer modules, empty when none is on (→ fallback)."""
        from silvasonic.core.schemas.analysis import ANALYZER_MODULES
        from silvasonic.processor.janitor import enabled_analyzers

        result = MagicMock()
        result.fetchall.return_value = rows
        session = AsyncMock()
        session.execute = AsyncMock(return_value=result)

        assert await enabled_analyzers(session) == expected
        args = session.execute.await_args_list[-1].args
        assert "FROM modules" in str(args[0])
        assert args[1] == {"ids": list(ANALYZER_MODULES)}
        assert "birdnet" in ANALYZER_MODULES

    @pytest.mark.parametrize("cloud_sync_active", [True, False])
    @pytest.mark.parametrize("analyzers", [["birdnet"], []])
    async def test_housekeeping_query_drops_analysed_condition(
        self, cloud_sync_active: bool, analyzers: list[str]
    ) -> None:
        """The analysed condition is in the Housekeeping query only while an analyzer is on."""
        from silvasonic.processor.janitor import find_deletable

        result = MagicMock()
        result.fetchall.return_value = []
        session = AsyncMock()
        session.execute = AsyncMock(return_value=result)

        await find_deletable(session, RetentionMode.HOUSEKEEPING, 10, cloud_sync_active, analyzers)

        sql = str(session.execute.await_args_list[-1].args[0])
        assert ("json_extract(analysis_state" in sql) is bool(analyzers)
        assert ("uploaded_at IS NOT NULL" in sql) is cloud_sync_active

    async def test_fallback_logged_once_per_change(self) -> None:
        """The fallback warning comes once when it starts, not every cycle."""
        from silvasonic.processor.janitor import run_cleanup

        sessions = [_housekeeping_session([]), _housekeeping_session([])]
        sessions.append(_housekeeping_session(["birdnet"]))
        with patch("silvasonic.processor.janitor.log") as mock_log:
            results = [
                await run_cleanup(
                    session,
                    Path("/data/recorder"),
                    StorageSettings(),
                    mode=RetentionMode.HOUSEKEEPING,
                    disk_pct=75.0,
                )
                for session in sessions
            ]

        assert [r.analysis_fallback for r in results] == [True, True, False]
        warnings = [c.args[0] for c in mock_log.warning.call_args_list]
        assert warnings.count("janitor.analysis_fallback_active") == 1
        infos = [c.args[0] for c in mock_log.info.call_args_list]
        assert infos.count("janitor.analysis_fallback_cleared") == 1
        # Fallback cycle: the find query carries no analysed condition
        fallback_sql = str(sessions[0].execute.await_args_list[2].args[0])
        assert "json_extract(analysis_state" not in fallback_sql
        assert "uploaded_at IS NOT NULL" in fallback_sql

    async def test_defensive_does_not_read_analyzer_modules(self) -> None:
        """Defensive ignores analysis state, so no analyzer check runs there."""
        from silvasonic.processor.janitor import run_cleanup

        cloud_sync_result = MagicMock()
        cloud_sync_result.fetchone.return_value = (True,)
        find_result = MagicMock()
        find_result.fetchall.return_value = []
        session = AsyncMock()
        session.execute.side_effect = [cloud_sync_result, find_result]

        result = await run_cleanup(
            session,
            Path("/data/recorder"),
            StorageSettings(),
            mode=RetentionMode.DEFENSIVE,
            disk_pct=85.0,
        )

        assert result.analysis_fallback is False
        assert session.execute.await_count == 2


class TestCloudSyncFallbackLog:
    """The Cloud-Sync-Fallback warning comes once per change, like the Analysis-Fallback."""

    @pytest.fixture(autouse=True)
    def _reset_logged_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import silvasonic.processor.janitor as janitor

        monkeypatch.setattr(janitor, "_logged_fallback", {})

    @staticmethod
    def _defensive_session(cloud_sync_active: bool) -> AsyncMock:
        cloud_sync_result = MagicMock()
        cloud_sync_result.fetchone.return_value = (cloud_sync_active,)
        find_result = MagicMock()
        find_result.fetchall.return_value = []
        session = AsyncMock()
        session.execute.side_effect = [cloud_sync_result, find_result]
        return session

    async def test_logged_once_per_change(self) -> None:
        """Off, off, on: one warning, one cleared line; the result field every cycle."""
        from silvasonic.processor.janitor import run_cleanup

        sessions = [self._defensive_session(active) for active in (False, False, True)]
        with patch("silvasonic.processor.janitor.log") as mock_log:
            results = [
                await run_cleanup(
                    session,
                    Path("/data/recorder"),
                    StorageSettings(),
                    mode=RetentionMode.DEFENSIVE,
                    disk_pct=85.0,
                )
                for session in sessions
            ]

        assert [r.cloud_sync_fallback for r in results] == [True, True, False]
        warnings = [c.args[0] for c in mock_log.warning.call_args_list]
        assert warnings.count("janitor.cloud_sync_fallback_active") == 1
        infos = [c.args[0] for c in mock_log.info.call_args_list]
        assert infos.count("janitor.cloud_sync_fallback_cleared") == 1
        completes = [
            c for c in mock_log.info.call_args_list if c.args[0] == "janitor.cycle_complete"
        ]
        assert [c.kwargs["cloud_sync_fallback"] for c in completes] == [True, True, False]


# ---------------------------------------------------------------------------
# Closed-day segment journal pruning (Ruling E-3, ADR-0042 §2.10)
# ---------------------------------------------------------------------------


def _journal_line(
    stem: str,
    *,
    started_at: str = "2026-12-01T06:30:00Z",
    run_id: str = "1a2b3c4d",
    sequence: int = 0,
    include_processed: bool = True,
    v: int = 1,
) -> str:
    import json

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
    payload = {
        "v": v,
        "segment": stem,
        "run_id": run_id,
        "sequence": sequence,
        "started_at": started_at,
        "clock_synced": True,
        "frames_lost_before": 0,
        "files": files,
    }
    return json.dumps(payload, separators=(",", ":")) + "\n"


def _db_session_returning(rows: list[tuple[str, Any]]) -> AsyncMock:
    session = AsyncMock()
    res = MagicMock()
    res.all.return_value = rows
    session.execute.return_value = res
    return session


class TestClosedJournalPruning:
    """R2 / E-3: Closed-day journal pruning with one dedicated test per refusal."""

    NOW = None  # resolved per test via datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    @staticmethod
    def _now() -> Any:
        from datetime import UTC, datetime

        return datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    async def test_prunes_closed_journal_older_than_7_days_when_indexed_and_deleted(
        self, tmp_path: Path
    ) -> None:
        """Eligible journal strictly before today - 7 days with all segments deleted is pruned."""
        from datetime import UTC, datetime

        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        ws = "mic-01"
        stem = "2026-12-04T06-30-00Z_10s_1a2b3c4d_00000000"
        jpath = tmp_path / ws / "journal" / "segments-2026-12-04.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text(_journal_line(stem, started_at="2026-12-04T06:30:00Z"), encoding="utf-8")

        raw_rel = f"{ws}/data/raw/{stem}.flac"
        session = _db_session_returning([(raw_rel, datetime(2026, 12, 6, 0, 0, tzinfo=UTC))])

        with structlog.testing.capture_logs() as logs:
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 1
        assert result.pruned_files == [f"{ws}/journal/segments-2026-12-04.jsonl"]
        assert not jpath.exists()
        assert any(evt.get("event") == "janitor.journal_pruned" for evt in logs)

    async def test_refuses_journal_within_7_day_buffer(self, tmp_path: Path) -> None:
        """Past-day journal 6 days old (inside 7-day buffer) is kept without querying DB."""
        from silvasonic.processor.janitor import prune_closed_journals

        jpath = tmp_path / "mic-01" / "journal" / "segments-2026-12-06.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text(
            _journal_line(
                "2026-12-06T06-30-00Z_10s_1a2b3c4d_00000000",
                started_at="2026-12-06T06:30:00Z",
            ),
            encoding="utf-8",
        )
        session = AsyncMock()
        result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.kept_within_buffer == 1
        assert jpath.exists()
        session.execute.assert_not_awaited()

    async def test_refuses_journal_at_exact_7_day_boundary(self, tmp_path: Path) -> None:
        """Exact today - 7 days date is still inside the buffer (cutoff is strictly before)."""
        from silvasonic.processor.janitor import prune_closed_journals

        jpath = tmp_path / "mic-01" / "journal" / "segments-2026-12-05.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text(
            _journal_line(
                "2026-12-05T06-30-00Z_10s_1a2b3c4d_00000000",
                started_at="2026-12-05T06:30:00Z",
            ),
            encoding="utf-8",
        )
        session = AsyncMock()
        result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.kept_within_buffer == 1
        assert jpath.exists()
        session.execute.assert_not_awaited()

    async def test_refuses_todays_utc_journal(self, tmp_path: Path) -> None:
        """Today's UTC journal is never pruned."""
        from silvasonic.processor.janitor import prune_closed_journals

        jpath = tmp_path / "mic-01" / "journal" / "segments-2026-12-12.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text(
            _journal_line(
                "2026-12-12T06-30-00Z_10s_1a2b3c4d_00000000",
                started_at="2026-12-12T06:30:00Z",
            ),
            encoding="utf-8",
        )
        session = AsyncMock()
        result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.kept_within_buffer == 1
        assert jpath.exists()

    async def test_refuses_future_dated_journal(self, tmp_path: Path) -> None:
        """A future-dated journal (clock skew) is never pruned."""
        from silvasonic.processor.janitor import prune_closed_journals

        jpath = tmp_path / "mic-01" / "journal" / "segments-2026-12-13.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text(
            _journal_line(
                "2026-12-13T06-30-00Z_10s_1a2b3c4d_00000000",
                started_at="2026-12-13T06:30:00Z",
            ),
            encoding="utf-8",
        )
        session = AsyncMock()
        result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.kept_within_buffer == 1
        assert jpath.exists()

    async def test_refuses_journal_when_raw_audio_still_on_disk(self, tmp_path: Path) -> None:
        """Journal referencing a raw audio file still on disk is kept and audio untouched."""
        from silvasonic.processor.janitor import prune_closed_journals

        ws = "mic-01"
        stem = "2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000"
        jpath = tmp_path / ws / "journal" / "segments-2026-12-01.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text(_journal_line(stem, include_processed=False), encoding="utf-8")
        raw_audio = tmp_path / ws / "data" / "raw" / f"{stem}.flac"
        raw_audio.parent.mkdir(parents=True)
        raw_audio.write_bytes(b"audio-bytes")

        session = AsyncMock()
        result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.kept_audio_on_disk == 1
        assert jpath.exists()
        assert raw_audio.exists()  # Never deletes audio!

    async def test_refuses_journal_when_processed_audio_still_on_disk(self, tmp_path: Path) -> None:
        """Journal referencing a processed audio file still on disk is kept and audio untouched."""
        from silvasonic.processor.janitor import prune_closed_journals

        ws = "mic-01"
        stem = "2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000"
        jpath = tmp_path / ws / "journal" / "segments-2026-12-01.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text(_journal_line(stem, include_processed=True), encoding="utf-8")
        proc_audio = tmp_path / ws / "data" / "processed" / f"{stem}.flac"
        proc_audio.parent.mkdir(parents=True)
        proc_audio.write_bytes(b"processed-audio-bytes")

        session = AsyncMock()
        result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.kept_audio_on_disk == 1
        assert jpath.exists()
        assert proc_audio.exists()  # Never deletes audio!

    async def test_refuses_journal_when_any_segment_unindexed(self, tmp_path: Path) -> None:
        """Journal with an unindexed segment (absent from recordings) is never pruned."""
        from datetime import UTC, datetime

        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        ws = "mic-01"
        stem1 = "2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000"
        stem2 = "2026-12-01T06-30-10Z_10s_1a2b3c4d_00000001"
        jpath = tmp_path / ws / "journal" / "segments-2026-12-01.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text(
            _journal_line(stem1, sequence=0, started_at="2026-12-01T06:30:00Z")
            + _journal_line(stem2, sequence=1, started_at="2026-12-01T06:30:10Z"),
            encoding="utf-8",
        )
        # Only stem1 exists in DB; stem2 is unindexed
        session = _db_session_returning(
            [(f"{ws}/data/raw/{stem1}.flac", datetime(2026, 12, 3, tzinfo=UTC))]
        )

        with structlog.testing.capture_logs() as logs:
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.kept_unindexed == 1
        assert jpath.exists()
        assert any(evt.get("event") == "janitor.journal_kept_unindexed" for evt in logs)

    async def test_refuses_journal_when_segment_indexed_but_not_deleted(
        self, tmp_path: Path
    ) -> None:
        """Journal whose recording still has deleted_at IS NULL is kept until reconciled."""
        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        ws = "mic-01"
        stem = "2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000"
        jpath = tmp_path / ws / "journal" / "segments-2026-12-01.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text(_journal_line(stem), encoding="utf-8")
        session = _db_session_returning([(f"{ws}/data/raw/{stem}.flac", None)])

        with structlog.testing.capture_logs() as logs:
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.kept_not_deleted == 1
        assert jpath.exists()
        assert any(evt.get("event") == "janitor.journal_kept_not_deleted" for evt in logs)

    async def test_refuses_unreadable_invalid_utf8_journal(self, tmp_path: Path) -> None:
        """Unreadable (invalid UTF-8) journal is left alone and logged."""
        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        jpath = tmp_path / "mic-01" / "journal" / "segments-2026-12-01.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_bytes(b"\xff\xfe\x00invalid\n")
        session = AsyncMock()

        with structlog.testing.capture_logs() as logs:
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.skipped_unreadable == 1
        assert jpath.exists()
        assert any(evt.get("event") == "janitor.journal_unreadable" for evt in logs)

    async def test_refuses_unreadable_oserror_journal(self, tmp_path: Path) -> None:
        """Journal raising OSError on read is left alone and logged."""
        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        jpath = tmp_path / "mic-01" / "journal" / "segments-2026-12-01.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text(
            _journal_line("2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000"), encoding="utf-8"
        )
        session = AsyncMock()

        with (
            structlog.testing.capture_logs() as logs,
            patch.object(Path, "read_bytes", side_effect=PermissionError("denied")),
        ):
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.skipped_unreadable == 1
        assert jpath.exists()
        assert any(evt.get("event") == "janitor.journal_unreadable" for evt in logs)

    async def test_refuses_corrupt_json_journal(self, tmp_path: Path) -> None:
        """Journal with malformed JSON is left alone and logged."""
        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        jpath = tmp_path / "mic-01" / "journal" / "segments-2026-12-01.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text("{corrupt json\n", encoding="utf-8")
        session = AsyncMock()

        with structlog.testing.capture_logs() as logs:
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.skipped_unreadable == 1
        assert jpath.exists()
        assert any(evt.get("event") == "janitor.journal_unreadable" for evt in logs)

    async def test_refuses_higher_major_version_journal(self, tmp_path: Path) -> None:
        """Journal containing a v > 1 line is left alone and logged."""
        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        jpath = tmp_path / "mic-01" / "journal" / "segments-2026-12-01.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text(
            _journal_line("2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000", v=2), encoding="utf-8"
        )
        session = AsyncMock()

        with structlog.testing.capture_logs() as logs:
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.skipped_unreadable == 1
        assert jpath.exists()
        assert any(evt.get("event") == "janitor.journal_unsupported_version" for evt in logs)

    async def test_refuses_truncated_journal_missing_trailing_newline(self, tmp_path: Path) -> None:
        """Truncated journal without trailing newline is left alone and logged."""
        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        jpath = tmp_path / "mic-01" / "journal" / "segments-2026-12-01.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text(
            _journal_line("2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000").rstrip("\n"),
            encoding="utf-8",
        )
        session = AsyncMock()

        with structlog.testing.capture_logs() as logs:
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.skipped_truncated == 1
        assert jpath.exists()
        assert any(evt.get("event") == "janitor.journal_truncated" for evt in logs)

    async def test_refuses_empty_zero_byte_journal(self, tmp_path: Path) -> None:
        """Zero-byte journal file is treated as truncated/empty, left alone and logged."""
        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        jpath = tmp_path / "mic-01" / "journal" / "segments-2026-12-01.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_bytes(b"")
        session = AsyncMock()

        with structlog.testing.capture_logs() as logs:
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.skipped_truncated == 1
        assert jpath.exists()
        assert any(evt.get("event") == "janitor.journal_truncated" for evt in logs)

    async def test_refuses_foreign_files_in_journal_dir(self, tmp_path: Path) -> None:
        """Foreign filenames and invalid calendar dates in journal/ are left alone and logged."""
        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        jdir = tmp_path / "mic-01" / "journal"
        jdir.mkdir(parents=True)
        foreign_files = [
            jdir / "notes.txt",
            jdir / "segments-2026-12-01.jsonl.bak",
            jdir / "segments-2026-02-30.jsonl",
        ]
        for f in foreign_files:
            f.write_text("keep me\n", encoding="utf-8")

        session = AsyncMock()
        with structlog.testing.capture_logs() as logs:
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.skipped_foreign == len(foreign_files)
        for f in foreign_files:
            assert f.exists()
        assert sum(1 for evt in logs if evt.get("event") == "janitor.journal_foreign_file") == len(
            foreign_files
        )

    async def test_refuses_subdirectory_and_symlink_in_journal_dir(self, tmp_path: Path) -> None:
        """Subdirectories and symlinks in journal/ are left alone and logged."""
        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        jdir = tmp_path / "mic-01" / "journal"
        jdir.mkdir(parents=True)
        subdir = jdir / "segments-2026-12-01.jsonl"
        subdir.mkdir()
        target = tmp_path / "outside.jsonl"
        target.write_text("do not delete\n", encoding="utf-8")
        symlink = jdir / "segments-2026-12-02.jsonl"
        symlink.symlink_to(target)

        session = AsyncMock()
        with structlog.testing.capture_logs() as logs:
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.skipped_foreign == 2
        assert subdir.is_dir()
        assert symlink.is_symlink()
        assert target.exists()
        assert sum(1 for evt in logs if evt.get("event") == "janitor.journal_foreign_file") == 2

    async def test_refuses_symlinked_journal_directory_outside_workspace(
        self, tmp_path: Path
    ) -> None:
        """A journal/ symlink escaping recordings_dir is skipped and logged."""
        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        recordings_dir = tmp_path / "recorder"
        outside = tmp_path / "outside"
        outside.mkdir(parents=True)
        outside_journal = outside / "segments-2026-12-01.jsonl"
        outside_journal.write_text(
            _journal_line("2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000"), encoding="utf-8"
        )
        ws_dir = recordings_dir / "mic-01"
        ws_dir.mkdir(parents=True)
        (ws_dir / "journal").symlink_to(outside)

        session = AsyncMock()
        with structlog.testing.capture_logs() as logs:
            result = await prune_closed_journals(session, recordings_dir, now=self._now())

        assert result.pruned == 0
        assert result.skipped_foreign == 1
        assert outside_journal.exists()
        assert any(evt.get("event") == "janitor.journal_outside_workspace" for evt in logs)

    async def test_refuses_journal_modified_concurrently_before_unlink(
        self, tmp_path: Path
    ) -> None:
        """TOCTOU guard: a journal appended between read and unlink is skipped."""
        from datetime import UTC, datetime

        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        ws = "mic-01"
        stem1 = "2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000"
        stem2 = "2026-12-01T06-30-10Z_10s_1a2b3c4d_00000001"
        jpath = tmp_path / ws / "journal" / "segments-2026-12-01.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text(_journal_line(stem1, sequence=0), encoding="utf-8")

        raw_rel = f"{ws}/data/raw/{stem1}.flac"
        session = AsyncMock()

        async def _execute_and_mutate(*_args: Any, **_kwargs: Any) -> MagicMock:
            # Simulate Recorder rescue appending a new line while DB query runs
            with jpath.open("a", encoding="utf-8") as fh:
                fh.write(_journal_line(stem2, sequence=1, started_at="2026-12-01T06:30:10Z"))
            res = MagicMock()
            res.all.return_value = [(raw_rel, datetime(2026, 12, 3, tzinfo=UTC))]
            return res

        session.execute.side_effect = _execute_and_mutate

        with structlog.testing.capture_logs() as logs:
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert jpath.exists()
        assert any(evt.get("event") == "janitor.journal_modified_during_prune" for evt in logs)

    @pytest.mark.parametrize(
        ("case_id", "content"),
        [
            (
                "blank_line",
                _journal_line("2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000") + "\n",
            ),
            (
                "non_object_json",
                _journal_line("2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000") + "[1, 2]\n",
            ),
            (
                "invalid_v_zero",
                _journal_line("2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000", v=0),
            ),
            (
                "invalid_v_string",
                _journal_line("2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000").replace(
                    '"v":1', '"v":"1"'
                ),
            ),
            (
                "invalid_v_bool",
                _journal_line("2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000").replace(
                    '"v":1', '"v":true'
                ),
            ),
            (
                "schema_validation_error",
                '{"v":1,"segment":"2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000"}\n',
            ),
            (
                "raw_stem_mismatch",
                _journal_line("2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000").replace(
                    '"2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000.flac"',
                    '"2026-12-01T06-30-10Z_10s_1a2b3c4d_00000001.flac"',
                    1,
                ),
            ),
            (
                "processed_stem_mismatch",
                _journal_line(
                    "2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000", include_processed=True
                ).replace(
                    '"processed":{"name":"2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000.flac"',
                    '"processed":{"name":"2026-12-01T06-30-10Z_10s_1a2b3c4d_00000001.flac"',
                ),
            ),
        ],
    )
    async def test_refuses_malformed_or_mismatched_journal_lines(
        self, tmp_path: Path, case_id: str, content: str
    ) -> None:
        """L4 / Addendum 3: Blank, non-object, bad-version, invalid, or mismatched lines refuse."""
        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        jpath = tmp_path / "mic-01" / "journal" / "segments-2026-12-01.jsonl"
        jpath.parent.mkdir(parents=True)
        jpath.write_text(content, encoding="utf-8")
        session = AsyncMock()

        with structlog.testing.capture_logs() as logs:
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0, case_id
        assert result.skipped_unreadable == 1, case_id
        assert jpath.exists(), case_id
        session.execute.assert_not_awaited()
        assert any(evt.get("event") == "janitor.journal_unreadable" for evt in logs), case_id

    async def test_refuses_regular_file_at_journal_dir_path(self, tmp_path: Path) -> None:
        """L4 / Addendum 3: A regular file named 'journal' is left alone and logged."""
        import structlog.testing
        from silvasonic.processor.janitor import prune_closed_journals

        ws_dir = tmp_path / "mic-01"
        ws_dir.mkdir(parents=True)
        journal_file = ws_dir / "journal"
        journal_file.write_text("not a directory\n", encoding="utf-8")
        session = AsyncMock()

        with structlog.testing.capture_logs() as logs:
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.skipped_foreign == 1
        assert journal_file.is_file()
        session.execute.assert_not_awaited()
        assert any(
            evt.get("event") == "janitor.journal_foreign_file"
            and evt.get("reason") == "not_a_directory"
            for evt in logs
        )


class TestClosedJournalPruningEfficiency:
    """F2: Closed-day journal pruning skips audio-present days and memoizes unchanged refusals."""

    @staticmethod
    def _now() -> Any:
        from datetime import UTC, datetime

        return datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    async def test_audio_on_disk_short_circuits_before_pydantic_validation(
        self, tmp_path: Path
    ) -> None:
        """Closed days whose audio is still on disk perform zero Pydantic validations."""
        from silvasonic.core.schemas.segment_journal import SegmentJournalEntry
        from silvasonic.processor.janitor import prune_closed_journals

        ws = "mic-01"
        jdir = tmp_path / ws / "journal"
        raw_dir = tmp_path / ws / "data" / "raw"
        proc_dir = tmp_path / ws / "data" / "processed"
        jdir.mkdir(parents=True)
        raw_dir.mkdir(parents=True)
        proc_dir.mkdir(parents=True)

        for day_num, target_dir in [(1, raw_dir), (2, proc_dir), (3, raw_dir)]:
            day = f"2026-12-0{day_num}"
            lines: list[str] = []
            for seq in range(50):
                stem = f"{day}T06-00-{seq % 60:02d}Z_10s_1a2b3c4d_{seq:08d}"
                lines.append(
                    _journal_line(
                        stem,
                        sequence=seq,
                        started_at=f"{day}T06:00:{seq % 60:02d}Z",
                        include_processed=(target_dir is proc_dir),
                    )
                )
            (jdir / f"segments-{day}.jsonl").write_text("".join(lines), encoding="utf-8")
            # Keep only the last segment on disk (raw or processed)
            (target_dir / f"{day}T06-00-49Z_10s_1a2b3c4d_00000049.flac").write_bytes(b"audio")

        session = AsyncMock()
        with patch.object(
            SegmentJournalEntry,
            "model_validate",
            wraps=SegmentJournalEntry.model_validate,
        ) as spy_validate:
            r1 = await prune_closed_journals(session, tmp_path, now=self._now())
            r2 = await prune_closed_journals(session, tmp_path, now=self._now())

        assert r1.pruned == 0
        assert r1.kept_audio_on_disk == 3
        assert r2.pruned == 0
        assert r2.kept_audio_on_disk == 3
        assert spy_validate.call_count == 0
        session.execute.assert_not_awaited()

    async def test_cross_date_audio_short_circuits_streaming_parse(self, tmp_path: Path) -> None:
        """If audio for a referenced cross-date segment exists, stop parsing on the first hit."""
        from silvasonic.core.schemas.segment_journal import SegmentJournalEntry
        from silvasonic.processor.janitor import prune_closed_journals

        ws = "mic-01"
        jdir = tmp_path / ws / "journal"
        raw_dir = tmp_path / ws / "data" / "raw"
        jdir.mkdir(parents=True)
        raw_dir.mkdir(parents=True)

        # Journal dated 2026-12-01, first line references a 2026-12-02 file still on disk,
        # followed by 19 more lines.
        cross_stem = "2026-12-02T00-00-00Z_10s_1a2b3c4d_00000000"
        lines = [_journal_line(cross_stem, sequence=0, started_at="2026-12-02T00:00:00Z")]
        for seq in range(1, 20):
            stem = f"2026-12-01T06-00-{seq:02d}Z_10s_1a2b3c4d_{seq:08d}"
            lines.append(
                _journal_line(stem, sequence=seq, started_at=f"2026-12-01T06:00:{seq:02d}Z")
            )
        (jdir / "segments-2026-12-01.jsonl").write_text("".join(lines), encoding="utf-8")
        (raw_dir / f"{cross_stem}.flac").write_bytes(b"cross-date-audio")

        session = AsyncMock()
        with patch.object(
            SegmentJournalEntry,
            "model_validate",
            wraps=SegmentJournalEntry.model_validate,
        ) as spy_validate:
            result = await prune_closed_journals(session, tmp_path, now=self._now())

        assert result.pruned == 0
        assert result.kept_audio_on_disk == 1
        assert spy_validate.call_count == 1
        session.execute.assert_not_awaited()

    async def test_repeated_service_prune_cycles_memoize_unchanged_refusals_and_log_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unchanged refused/unindexed journals are neither re-parsed nor re-warned every 60 s."""
        from contextlib import asynccontextmanager
        from datetime import UTC, datetime

        import structlog.testing
        from silvasonic.core.schemas.segment_journal import SegmentJournalEntry
        from silvasonic.processor.__main__ import ProcessorService

        ws = "mic-01"
        jdir = tmp_path / ws / "journal"
        jdir.mkdir(parents=True)

        # 1. Foreign file
        (jdir / "notes.txt").write_text("foreign\n", encoding="utf-8")
        # 2. Truncated journal (missing trailing newline)
        stem_trunc = "2025-01-01T06-30-00Z_10s_1a2b3c4d_00000000"
        trunc_path = jdir / "segments-2025-01-01.jsonl"
        trunc_path.write_text(
            _journal_line(stem_trunc, started_at="2025-01-01T06:30:00Z").rstrip("\n"),
            encoding="utf-8",
        )
        # 3. Corrupt JSON journal
        (jdir / "segments-2025-01-02.jsonl").write_text("{corrupt\n", encoding="utf-8")
        # 4. Unindexed journal (segment absent from recordings table)
        stem_unidx = "2025-01-03T06-30-00Z_10s_1a2b3c4d_00000000"
        (jdir / "segments-2025-01-03.jsonl").write_text(
            _journal_line(stem_unidx, started_at="2025-01-03T06:30:00Z"),
            encoding="utf-8",
        )

        db_rows: list[tuple[str, datetime | None]] = []
        db_calls = 0

        @asynccontextmanager
        async def fake_get_session() -> Any:
            session = AsyncMock()

            async def fake_execute(*_args: Any, **_kwargs: Any) -> MagicMock:
                nonlocal db_calls
                db_calls += 1
                res = MagicMock()
                res.all.return_value = list(db_rows)
                return res

            session.execute.side_effect = fake_execute
            yield session

        monkeypatch.setenv("SILVASONIC_RECORDINGS_DIR", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path / "data_root"))
        svc = ProcessorService()

        with (
            patch("silvasonic.core.database.session.get_session", fake_get_session),
            patch.object(
                SegmentJournalEntry,
                "model_validate",
                wraps=SegmentJournalEntry.model_validate,
            ) as spy_validate,
        ):
            # Pass 1: logs each refusal once and queries DB for the unindexed journal
            with structlog.testing.capture_logs() as logs1:
                await svc._run_journal_pruning()

            pass1_events = {evt.get("event") for evt in logs1 if evt.get("log_level") == "warning"}
            assert {
                "janitor.journal_foreign_file",
                "janitor.journal_truncated",
                "janitor.journal_unreadable",
                "janitor.journal_kept_unindexed",
            }.issubset(pass1_events)
            assert db_calls == 1
            assert spy_validate.call_count == 1

            # Pass 2 on unchanged tree: zero warnings, zero Pydantic parses, zero DB queries
            spy_validate.reset_mock()
            db_calls = 0
            with structlog.testing.capture_logs() as logs2:
                await svc._run_journal_pruning()

            pass2_warnings = [evt for evt in logs2 if evt.get("log_level") == "warning"]
            assert pass2_warnings == []
            assert spy_validate.call_count == 0
            assert db_calls == 0

            # Repair the truncated journal on disk + mark deleted in DB -> invalidated & pruned!
            trunc_path.write_text(
                _journal_line(stem_trunc, started_at="2025-01-01T06:30:00Z"),
                encoding="utf-8",
            )
            db_rows.append((f"{ws}/data/raw/{stem_trunc}.flac", datetime(2025, 1, 4, tzinfo=UTC)))
            with structlog.testing.capture_logs() as logs3:
                await svc._run_journal_pruning()

            assert not trunc_path.exists()
            assert any(evt.get("event") == "janitor.journal_pruned" for evt in logs3)
            # Still zero repeated warnings for the unchanged foreign/corrupt/unindexed files
            assert [evt for evt in logs3 if evt.get("log_level") == "warning"] == []

    async def test_e3_scan_reports_on_progress_for_each_closed_journal_before_db_phase(
        self, tmp_path: Path
    ) -> None:
        """L2: E-3 scan invokes on_progress per past-day journal before DB verification starts."""
        from contextlib import asynccontextmanager
        from datetime import UTC, datetime

        from silvasonic.processor.janitor import prune_closed_journals_safe

        ws = "mic-01"
        jdir = tmp_path / ws / "journal"
        jdir.mkdir(parents=True)

        db_rows: list[tuple[str, datetime | None]] = []
        for day_num in (1, 2, 3):
            day = f"2026-12-0{day_num}"
            stem = f"{day}T06-00-00Z_10s_1a2b3c4d_00000000"
            (jdir / f"segments-{day}.jsonl").write_text(
                _journal_line(stem, sequence=0, started_at=f"{day}T06:00:00Z"),
                encoding="utf-8",
            )
            db_rows.append((f"{ws}/data/raw/{stem}.flac", datetime(2026, 12, 5, tzinfo=UTC)))

        touches = 0
        touches_before_db: int | None = None

        def on_progress() -> None:
            nonlocal touches
            touches += 1

        @asynccontextmanager
        async def fake_get_session() -> Any:
            nonlocal touches_before_db
            touches_before_db = touches
            session = AsyncMock()

            async def fake_execute(*_args: Any, **_kwargs: Any) -> MagicMock:
                res = MagicMock()
                res.all.return_value = list(db_rows)
                return res

            session.execute.side_effect = fake_execute
            yield session

        with patch("silvasonic.core.database.session.get_session", fake_get_session):
            result = await prune_closed_journals_safe(
                tmp_path, now=self._now(), on_progress=on_progress
            )

        assert result.pruned == 3
        assert touches_before_db is not None
        assert touches_before_db >= 3
        assert touches > touches_before_db

    async def test_e3_scan_reports_on_progress_even_when_all_journals_fail_scan(
        self, tmp_path: Path
    ) -> None:
        """L2: E-3 scan invokes on_progress per inspected file even with zero DB candidates."""
        from silvasonic.processor.janitor import prune_closed_journals_safe

        ws = "mic-01"
        jdir = tmp_path / ws / "journal"
        jdir.mkdir(parents=True)
        for day_num in (1, 2, 3):
            (jdir / f"segments-2026-12-0{day_num}.jsonl").write_text("{corrupt\n", encoding="utf-8")

        touches = 0

        def on_progress() -> None:
            nonlocal touches
            touches += 1

        result = await prune_closed_journals_safe(
            tmp_path, now=self._now(), on_progress=on_progress
        )

        assert result.pruned == 0
        assert result.skipped_unreadable == 3
        assert touches >= 3

    async def test_kept_unindexed_rechecks_at_most_once_per_24h_when_unchanged(
        self, tmp_path: Path
    ) -> None:
        """L3: An unchanged kept_unindexed journal is re-read at most once per 24 h."""
        from silvasonic.core.schemas.segment_journal import SegmentJournalEntry
        from silvasonic.processor.janitor import JournalPruneState, prune_closed_journals

        ws = "mic-01"
        jdir = tmp_path / ws / "journal"
        jdir.mkdir(parents=True)
        stem = "2026-12-01T06-30-00Z_10s_1a2b3c4d_00000000"
        (jdir / "segments-2026-12-01.jsonl").write_text(
            _journal_line(stem, started_at="2026-12-01T06:30:00Z"),
            encoding="utf-8",
        )

        session = AsyncMock()
        empty_res = MagicMock()
        empty_res.all.return_value = []
        session.execute.return_value = empty_res

        state = JournalPruneState()
        clock = [1_000.0]

        with (
            patch("silvasonic.processor.janitor.time.monotonic", side_effect=lambda: clock[0]),
            patch.object(
                SegmentJournalEntry,
                "model_validate",
                wraps=SegmentJournalEntry.model_validate,
            ) as spy_validate,
        ):
            # Initial pass at t=0: parses and queries DB once.
            r1 = await prune_closed_journals(session, tmp_path, now=self._now(), state=state)
            assert r1.kept_unindexed == 1
            assert spy_validate.call_count == 1
            assert session.execute.call_count == 1

            # 1 hour later and 23h59m59s later: unchanged file identity -> zero re-reads/queries.
            for delta_s in (3_600.0, 86_399.0):
                spy_validate.reset_mock()
                session.execute.reset_mock()
                clock[0] = 1_000.0 + delta_s
                r_mid = await prune_closed_journals(session, tmp_path, now=self._now(), state=state)
                assert r_mid.kept_unindexed == 1
                assert spy_validate.call_count == 0
                assert session.execute.call_count == 0

            # At 24h: re-reads and re-checks DB once, then stays silent again 1h later.
            spy_validate.reset_mock()
            session.execute.reset_mock()
            clock[0] = 1_000.0 + 86_400.0
            r_24h = await prune_closed_journals(session, tmp_path, now=self._now(), state=state)
            assert r_24h.kept_unindexed == 1
            assert spy_validate.call_count == 1
            assert session.execute.call_count == 1

            spy_validate.reset_mock()
            session.execute.reset_mock()
            clock[0] = 1_000.0 + 86_400.0 + 3_600.0
            r_25h = await prune_closed_journals(session, tmp_path, now=self._now(), state=state)
            assert r_25h.kept_unindexed == 1
            assert spy_validate.call_count == 0
            assert session.execute.call_count == 0

    # Asserts memory, not speed: 8640 segments take ~10 s locally and 22-30+ s
    # on a shared CI runner, so the default 30 s limit made it flaky.
    @pytest.mark.timeout(120)
    async def test_e3_prune_many_closed_dual_stream_journals_stays_memory_bounded(
        self, tmp_path: Path
    ) -> None:
        """F1: Pruning many 8,640-line dual-stream journals processes incrementally in O(1) RAM."""
        import gc
        import tracemalloc
        from datetime import UTC, date, datetime

        from silvasonic.processor import janitor
        from silvasonic.processor.janitor import prune_closed_journals

        days = 6
        mics = 2
        lines_per_day = 8640
        base_ord = date(2026, 11, 1).toordinal()
        for m in range(mics):
            ws = tmp_path / f"mic-{m:02d}"
            (ws / "data" / "raw").mkdir(parents=True, exist_ok=True)
            (ws / "data" / "processed").mkdir(parents=True, exist_ok=True)
            jdir = ws / "journal"
            jdir.mkdir(parents=True, exist_ok=True)
            for d in range(days):
                day = date.fromordinal(base_ord + d).isoformat()
                with (jdir / f"segments-{day}.jsonl").open("w", encoding="utf-8") as fh:
                    for i in range(lines_per_day):
                        h = (i * 10) // 3600
                        mi = ((i * 10) % 3600) // 60
                        sec = (i * 10) % 60
                        seq = d * lines_per_day + i
                        stem = f"{day}T{h:02d}-{mi:02d}-{sec:02d}Z_10s_1a2b3c4d_{seq:08d}"
                        fh.write(
                            f'{{"v":1,"segment":"{stem}","run_id":"1a2b3c4d","sequence":{seq},'
                            f'"started_at":"{day}T{h:02d}:{mi:02d}:{sec:02d}Z","clock_synced":true,'
                            f'"frames_lost_before":0,"files":{{"raw":{{"name":"{stem}.flac",'
                            f'"sample_rate_hz":384000,"channels":1,"frames":3840000,'
                            f'"size_bytes":3921024,"sha256":"{"0" * 64}"}},'
                            f'"processed":{{"name":"{stem}.flac","sample_rate_hz":48000,'
                            f'"channels":1,"frames":480000,"size_bytes":412000,'
                            f'"sha256":"{"f" * 64}"}}}}}}\n'
                        )

        first_journal = tmp_path / "mic-00" / "journal" / "segments-2026-11-01.jsonl"
        deleted_at = datetime(2026, 11, 20, tzinfo=UTC)

        class _NoOpDeletedSession:
            async def execute(self, stmt: Any, *_args: Any, **_kwargs: Any) -> Any:
                paths = next(iter(stmt.compile().params.values()))
                res = MagicMock()
                res.all.return_value = [(p, deleted_at) for p in paths]
                return res

            async def rollback(self) -> None:
                pass

        real_parse = janitor._parse_and_check_closed_journal
        parse_calls = 0
        first_unlinked_before_last_parse = False

        def spy_parse(*args: Any, **kwargs: Any) -> Any:
            nonlocal parse_calls, first_unlinked_before_last_parse
            parse_calls += 1
            if parse_calls == days * mics:
                first_unlinked_before_last_parse = not first_journal.exists()
            return real_parse(*args, **kwargs)

        session: Any = _NoOpDeletedSession()
        gc.collect()
        tracemalloc.start()
        try:
            with patch.object(janitor, "_parse_and_check_closed_journal", new=spy_parse):
                result = await prune_closed_journals(session, tmp_path, now=self._now())
            _cur_b, peak_b = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert result.pruned == days * mics
        assert peak_b < 16 * 1024 * 1024, (
            f"peak traced memory {peak_b / (1024 * 1024):.1f} MiB exceeds 16 MiB bound"
        )
        assert first_unlinked_before_last_parse is True, (
            "first journal must be verified and unlinked before all remaining journals are parsed"
        )


# ---------------------------------------------------------------------------
# Targeted path removal (ADR-0044 §5.6 thinning, A-29)
# ---------------------------------------------------------------------------


class TestRemoveRecordingsByPaths:
    """Tests for remove_recordings_by_paths() and its CLI entrypoint."""

    async def _make_db(self, db_path: Path) -> Any:
        """Create a real SQLite station database with all tables migrated."""
        import sqlite3

        from silvasonic.core.database.schema import ensure_schema
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        raw_conn = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            ensure_schema(raw_conn)
        finally:
            raw_conn.close()
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        return engine, async_sessionmaker(engine, expire_on_commit=False)

    async def _seed_recording(
        self,
        session: Any,
        recordings_dir: Path,
        *,
        mic_id: uuid.UUID,
        raw_rel: str,
        proc_rel: str | None = None,
        analysis_state: dict[str, Any] | None = None,
        review_state: str | None = None,
        clip_rel: str | None = None,
        deleted: bool = False,
    ) -> uuid.UUID:
        from datetime import UTC, datetime

        from silvasonic.core.database.models.analysis import AnalysisModel
        from silvasonic.core.database.models.detections import Detection
        from silvasonic.core.database.models.recordings import Recording
        from silvasonic.core.database.models.system import Microphone

        if await session.get(Microphone, mic_id) is None:
            session.add(
                Microphone(
                    id=mic_id,
                    hardware_id=f"hw-{mic_id.hex[:8]}",
                    name="Test Mic",
                    serial_number=f"sn-{mic_id.hex[:8]}",
                    model="TestModel",
                )
            )
            await session.flush()

        raw_file = recordings_dir / raw_rel
        raw_file.parent.mkdir(parents=True, exist_ok=True)
        raw_file.write_bytes(b"fLaC" + b"\x00" * 1020)

        proc_size = 0
        if proc_rel is not None:
            proc_file = recordings_dir / proc_rel
            proc_file.parent.mkdir(parents=True, exist_ok=True)
            proc_file.write_bytes(b"fLaC" + b"\x00" * 508)
            proc_size = 512

        rec_id = uuid.uuid4()
        now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
        session.add(
            Recording(
                id=rec_id,
                started_at=now,
                microphone_id=mic_id,
                raw_path=raw_rel,
                processed_path=proc_rel,
                duration_s=10.0,
                sample_rate_hz=48000,
                channels=1,
                raw_size_bytes=1024,
                processed_size_bytes=proc_size,
                deleted_at=now if deleted else None,
                deletion_reason="retention" if deleted else None,
                analysis_state=analysis_state or {},
            )
        )
        await session.flush()

        if review_state is not None or clip_rel is not None:
            model_id = "birdnet-test-v1"
            if await session.get(AnalysisModel, model_id) is None:
                session.add(
                    AnalysisModel(
                        id=model_id,
                        analyzer="birdnet",
                        name="BirdNET Test",
                        version="1.0",
                        weights_sha256="0" * 64,
                        license="MIT",
                        label_set="birdnet-test",
                    )
                )
                await session.flush()
            if clip_rel is not None:
                clip_file = recordings_dir.parent / "birdnet" / clip_rel
                clip_file.parent.mkdir(parents=True, exist_ok=True)
                clip_file.write_bytes(b"CLIP")
            session.add(
                Detection(
                    id=uuid.uuid4(),
                    started_at=now,
                    ended_at=now,
                    recording_id=rec_id,
                    analyzer="birdnet",
                    model_id=model_id,
                    confidence=0.9,
                    label="Turdus merula",
                    clip_path=clip_rel,
                    review_state=review_state or "unreviewed",
                )
            )
        await session.commit()
        return rec_id

    async def test_removes_eligible_recordings_and_clips_leaving_no_dangling_rows(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.core.database.models.detections import Detection
        from silvasonic.core.database.models.recordings import Recording
        from silvasonic.processor.janitor import remove_recordings_by_paths
        from sqlalchemy import select

        data_root = tmp_path / "data"
        recordings_dir = data_root / "recorder"
        db_path = data_root / "database" / "silvasonic.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)

        engine, factory = await self._make_db(db_path)
        try:
            mic_id = uuid.uuid4()
            raw_rel = "mic1/data/raw/2026-12-10T12-00-00Z_10s.flac"
            proc_rel = "mic1/data/processed/2026-12-10T12-00-00Z_10s.flac"
            clip_rel = "clips/c1.wav"

            async with factory() as session:
                rec_id = await self._seed_recording(
                    session,
                    recordings_dir,
                    mic_id=mic_id,
                    raw_rel=raw_rel,
                    proc_rel=proc_rel,
                    review_state="unreviewed",
                    clip_rel=clip_rel,
                )

            async with factory() as session:
                res = await remove_recordings_by_paths(session, recordings_dir, [raw_rel])

            assert res.recordings_deleted == 1
            assert res.errors == 0
            assert not (recordings_dir / raw_rel).exists()
            assert not (recordings_dir / proc_rel).exists()
            assert not (data_root / "birdnet" / clip_rel).exists()

            async with factory() as session:
                rec = await session.get(Recording, rec_id)
                assert rec is not None
                assert rec.deleted_at is not None
                assert rec.deletion_reason == "retention"
                det = (
                    await session.execute(select(Detection).where(Detection.recording_id == rec_id))
                ).scalar_one()
                assert det.clip_path is None
        finally:
            await engine.dispose()

    async def test_protects_reviewed_running_buffer_kept_and_unindexed(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.processor.janitor import remove_recordings_by_paths

        data_root = tmp_path / "data"
        recordings_dir = data_root / "recorder"
        db_path = data_root / "database" / "silvasonic.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)

        engine, factory = await self._make_db(db_path)
        try:
            mic_id = uuid.uuid4()
            reviewed_rel = "mic1/data/raw/2026-12-10T12-01-00Z_10s.flac"
            running_rel = "mic1/data/raw/2026-12-10T12-02-00Z_10s.flac"
            kept_raw = "mic1/data/raw/2026-12-05T08-00-00Z_10s.flac"
            kept_proc = "mic1/data/processed/2026-12-05T08-00-00Z_10s.flac"
            eligible_rel = "mic1/data/raw/2026-12-10T12-03-00Z_10s.flac"
            buffer_rel = "mic1/.buffer/raw/2026-12-10T12-04-00Z_10s.flac"
            unindexed_rel = "mic1/data/raw/2026-12-10T12-05-00Z_10s.flac"

            (recordings_dir / buffer_rel).parent.mkdir(parents=True, exist_ok=True)
            (recordings_dir / buffer_rel).write_bytes(b"INPROGRESS")
            (recordings_dir / unindexed_rel).parent.mkdir(parents=True, exist_ok=True)
            (recordings_dir / unindexed_rel).write_bytes(b"UNINDEXED")

            async with factory() as session:
                await self._seed_recording(
                    session,
                    recordings_dir,
                    mic_id=mic_id,
                    raw_rel=reviewed_rel,
                    review_state="confirmed",
                    clip_rel="clips/kept.wav",
                )
                await self._seed_recording(
                    session,
                    recordings_dir,
                    mic_id=mic_id,
                    raw_rel=running_rel,
                    analysis_state={"birdnet": {"state": "running"}},
                )
                await self._seed_recording(
                    session,
                    recordings_dir,
                    mic_id=mic_id,
                    raw_rel=kept_raw,
                    proc_rel=kept_proc,
                )
                await self._seed_recording(
                    session,
                    recordings_dir,
                    mic_id=mic_id,
                    raw_rel=eligible_rel,
                )

            keep_file = recordings_dir / kept_raw
            async with factory() as session:
                res = await remove_recordings_by_paths(
                    session,
                    recordings_dir,
                    [
                        reviewed_rel,
                        running_rel,
                        kept_proc,  # passing the processed sibling of a kept raw file
                        eligible_rel,
                        buffer_rel,
                        unindexed_rel,
                    ],
                    keep_paths=[keep_file],
                )

            assert res.recordings_deleted == 1
            assert not (recordings_dir / eligible_rel).exists()
            # Every protected, kept, in-buffer, and unindexed file MUST survive
            assert (recordings_dir / reviewed_rel).exists()
            assert (data_root / "birdnet" / "clips" / "kept.wav").exists()
            assert (recordings_dir / running_rel).exists()
            assert (recordings_dir / kept_raw).exists()
            assert (recordings_dir / kept_proc).exists()
            assert (recordings_dir / buffer_rel).exists()
            assert (recordings_dir / unindexed_rel).exists()
            assert len(res.skipped_protected) == 2
            assert len(res.skipped_kept) == 1
            assert len(res.skipped_in_buffer) == 1
            assert len(res.skipped_unindexed) == 1
        finally:
            await engine.dispose()

    async def test_cli_entrypoint_removes_listed_paths(self, tmp_path: Path) -> None:
        import json
        import subprocess
        import sys

        data_root = tmp_path / "data"
        recordings_dir = data_root / "recorder"
        db_path = data_root / "database" / "silvasonic.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)

        engine, factory = await self._make_db(db_path)
        try:
            mic_id = uuid.uuid4()
            eligible_rel = "mic1/data/raw/2026-12-10T13-00-00Z_10s.flac"
            kept_rel = "mic1/data/raw/2026-12-05T09-00-00Z_10s.flac"
            async with factory() as session:
                await self._seed_recording(
                    session, recordings_dir, mic_id=mic_id, raw_rel=eligible_rel
                )
                await self._seed_recording(session, recordings_dir, mic_id=mic_id, raw_rel=kept_rel)
        finally:
            await engine.dispose()

        paths_file = tmp_path / "paths.json"
        paths_file.write_text(json.dumps([eligible_rel, kept_rel]), encoding="utf-8")

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "silvasonic.processor.janitor",
                "remove-paths",
                "--db-path",
                str(db_path),
                "--recordings-dir",
                str(recordings_dir),
                "--paths-file",
                str(paths_file),
                "--keep",
                str(recordings_dir / kept_rel),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["recordings_deleted"] == 1
        assert not (recordings_dir / eligible_rel).exists()
        assert (recordings_dir / kept_rel).exists()

    async def test_remove_recordings_by_paths_refuses_nonexistent_keep_path(
        self, tmp_path: Path
    ) -> None:
        """Review 3 M1: a non-existent --keep path (typo/wrong base) must fail before deleting."""
        from silvasonic.processor.janitor import remove_recordings_by_paths

        data_root = tmp_path / "data"
        recordings_dir = data_root / "recorder"
        db_path = data_root / "database" / "silvasonic.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        engine, factory = await self._make_db(db_path)
        try:
            mic_id = uuid.uuid4()
            rec_rel = "mic1/data/raw/2026-12-05T10-00-00Z_10s.flac"
            async with factory() as session:
                await self._seed_recording(session, recordings_dir, mic_id=mic_id, raw_rel=rec_rel)

            async with factory() as session:
                with pytest.raises(ValueError, match="does not exist"):
                    await remove_recordings_by_paths(
                        session,
                        recordings_dir,
                        [rec_rel],
                        keep_paths=[recordings_dir / "mic1/data/raw/2026-12-5"],
                    )

            # Recording MUST still exist on disk and remain active in DB!
            assert (recordings_dir / rec_rel).exists()
        finally:
            await engine.dispose()
