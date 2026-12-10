"""Unit tests for the Janitor's database maintenance (ADR-0037).

Covers:
- the retention horizon and the batch-size clamp
- the batching loop of the detection retention (database calls mocked)
- clip removal ahead of the rows
- the decision whether a WAL checkpoint is due, and how its result is logged
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.core.database.maintenance import WalCheckpointResult
from silvasonic.processor import database_maintenance as dm
from silvasonic.processor.database_maintenance import (
    BATCH_PAUSE_S,
    WAL_SIZE_WARNING_BYTES,
    ExpiredDetection,
    delete_clips,
    delete_expired_detections,
    detection_cutoff,
    finalize_clips,
    is_checkpoint_due,
    run_wal_checkpoint,
    stage_clips,
)

pytestmark = [pytest.mark.unit]

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
CUTOFF = NOW - timedelta(days=30)


def _rows(count: int, *, start: int = 0, clip: bool = False) -> list[ExpiredDetection]:
    """Build ``count`` expired detections with ascending times and ids."""
    return [
        ExpiredDetection(
            id=f"{i:032x}",
            started_at_us=1_000_000 + i,
            analyzer="birdnet",
            clip_path=f"clips/{i}.wav" if clip else None,
        )
        for i in range(start, start + count)
    ]


@asynccontextmanager
async def _session_factory() -> Any:
    """Stand in for ``get_session``: the session itself is never used."""
    yield MagicMock()


class _Patched:
    """The I/O steps of a batch, replaced by mocks."""

    def __init__(self, batches: list[list[ExpiredDetection]]) -> None:
        self.find = AsyncMock(side_effect=batches)
        self.stage = AsyncMock(return_value=({}, set()))
        self.delete = AsyncMock(side_effect=lambda _session, ids: set(ids))
        self.finalize = AsyncMock(
            side_effect=lambda staged, deleted_ids: sum(1 for key in staged if key in deleted_ids)
        )
        self.sleep = AsyncMock()

    def __enter__(self) -> _Patched:
        self._patches = [
            patch.object(dm, "find_expired_detections", self.find),
            patch.object(dm, "stage_clips", self.stage),
            patch.object(dm, "delete_unreviewed_detections", self.delete),
            patch.object(dm, "finalize_clips", self.finalize),
            patch.object(dm.asyncio, "sleep", self.sleep),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for p in self._patches:
            p.stop()


# ---------------------------------------------------------------------------
# Retention horizon and batch size
# ---------------------------------------------------------------------------


class TestDetectionCutoff:
    """Tests for detection_cutoff()."""

    def test_off_without_setting(self) -> None:
        """No setting → no cutoff, the retention is off."""
        assert detection_cutoff(NOW, None) is None

    def test_off_for_zero_days(self) -> None:
        """0 days is the model's "never delete": the retention is off."""
        assert detection_cutoff(NOW, 0) is None

    def test_off_for_negative_days(self) -> None:
        """A negative horizon, which the model refuses, never deletes everything."""
        assert detection_cutoff(NOW, -1) is None

    def test_cutoff_is_now_minus_days(self) -> None:
        """30 days → detections that started before now - 30 d are expired."""
        assert detection_cutoff(NOW, 30) == NOW - timedelta(days=30)

    @pytest.mark.parametrize("days", [800_000, 999_999_999, 10**9, 10**30])
    def test_off_for_a_horizon_beyond_the_first_date(self, days: int) -> None:
        """A horizon past year 1 (or past what timedelta holds) is off, not a crash."""
        assert detection_cutoff(NOW, days) is None

    def test_largest_representable_horizon_still_works(self) -> None:
        """A horizon that still fits gives a cutoff, which no detection precedes."""
        cutoff = detection_cutoff(NOW, 735_000)

        assert cutoff is not None
        assert cutoff.year < 100


# ---------------------------------------------------------------------------
# Batching
# ---------------------------------------------------------------------------


class TestDeleteExpiredDetectionsBatching:
    """Tests for the batch loop of delete_expired_detections()."""

    async def test_no_expired_detections(self) -> None:
        """Nothing expired → one read, no delete, cycle complete."""
        with _Patched([[]]) as io:
            result = await delete_expired_detections(
                _session_factory, Path("/data"), cutoff=CUTOFF, batch_rows=100
            )

        assert result.detections_deleted == 0
        assert result.batches == 0
        assert result.complete is True
        io.delete.assert_not_awaited()
        io.sleep.assert_not_awaited()

    async def test_several_batches_until_short_batch(self) -> None:
        """250 rows at 100 per batch → three batches, each deleted on its own."""
        batches = [_rows(100), _rows(100, start=100), _rows(50, start=200)]
        with _Patched(batches) as io:
            result = await delete_expired_detections(
                _session_factory, Path("/data"), cutoff=CUTOFF, batch_rows=100
            )

        assert result.detections_deleted == 250
        assert result.batches == 3
        assert result.complete is True
        assert io.find.await_count == 3
        assert [len(call.args[1]) for call in io.delete.await_args_list] == [100, 100, 50]

    async def test_pause_between_batches_not_before_first(self) -> None:
        """Three batches → two pauses, so a waiting writer gets the lock."""
        batches = [_rows(100), _rows(100, start=100), _rows(50, start=200)]
        with _Patched(batches) as io:
            await delete_expired_detections(
                _session_factory, Path("/data"), cutoff=CUTOFF, batch_rows=100
            )

        assert [call.args[0] for call in io.sleep.await_args_list] == [BATCH_PAUSE_S] * 2

    async def test_full_last_batch_needs_one_more_read(self) -> None:
        """200 rows at 100 per batch → the third read finds nothing and ends the cycle."""
        with _Patched([_rows(100), _rows(100, start=100), []]) as io:
            result = await delete_expired_detections(
                _session_factory, Path("/data"), cutoff=CUTOFF, batch_rows=100
            )

        assert result.detections_deleted == 200
        assert result.batches == 2
        assert result.complete is True
        assert io.find.await_count == 3

    async def test_stops_at_batch_limit(self) -> None:
        """A backlog larger than the cycle's limit is left for the next cycle."""
        batches = [_rows(100), _rows(100, start=100), _rows(100, start=200)]
        with _Patched(batches) as io:
            result = await delete_expired_detections(
                _session_factory, Path("/data"), cutoff=CUTOFF, batch_rows=100, max_batches=2
            )

        assert result.detections_deleted == 200
        assert result.batches == 2
        assert result.complete is False
        assert io.find.await_count == 2

    async def test_next_batch_continues_behind_previous(self) -> None:
        """The second read starts behind the last row of the first batch."""
        first = _rows(100)
        with _Patched([first, []]) as io:
            await delete_expired_detections(
                _session_factory, Path("/data"), cutoff=CUTOFF, batch_rows=100
            )

        assert io.find.await_args_list[0].args[3] is None
        assert io.find.await_args_list[1].args[3] == (first[-1].started_at_us, first[-1].id)

    async def test_cutoff_and_batch_size_reach_the_query(self) -> None:
        """The read gets the cutoff and the batch size as configured."""
        with _Patched([[]]) as io:
            await delete_expired_detections(
                _session_factory, Path("/data"), cutoff=CUTOFF, batch_rows=1000
            )

        assert io.find.await_args_list[0].args[1] == CUTOFF
        assert io.find.await_args_list[0].args[2] == 1000

    async def test_detection_with_undeletable_clip_stays(self) -> None:
        """A row whose clip could not be removed is not deleted and counts as error."""
        rows = _rows(3, clip=True)
        staged = {
            rows[0].id: (
                Path("/data/birdnet/clips/0.wav"),
                Path("/data/birdnet/clips/.0.deleting"),
            ),
            rows[2].id: (
                Path("/data/birdnet/clips/2.wav"),
                Path("/data/birdnet/clips/.2.deleting"),
            ),
        }
        with _Patched([rows]) as io:
            io.stage.return_value = (staged, {rows[1].id})
            result = await delete_expired_detections(
                _session_factory, Path("/data"), cutoff=CUTOFF, batch_rows=100
            )

        assert io.delete.await_args_list[0].args[1] == [rows[0].id, rows[2].id]
        assert result.detections_deleted == 2
        assert result.clips_deleted == 2
        assert result.errors == 1

    async def test_batch_without_deletable_rows_ends_the_cycle(self) -> None:
        """Every clip of a full batch failed → no DELETE and no further batch."""
        rows = _rows(2, clip=True)
        with _Patched([rows, _rows(2, start=2)]) as io:
            io.stage.return_value = ({}, {row.id for row in rows})
            result = await delete_expired_detections(
                _session_factory, Path("/data"), cutoff=CUTOFF, batch_rows=2
            )

        io.delete.assert_not_awaited()
        assert io.find.await_count == 1
        assert result.detections_deleted == 0
        assert result.errors == 2
        assert result.batches == 1
        assert result.complete is False

    async def test_cycle_continues_behind_a_row_that_stays(self) -> None:
        """One undeletable clip does not block the detections behind it."""
        first = _rows(2, clip=True)
        second = _rows(1, start=2)
        staged_first = {
            first[1].id: (
                Path("/data/birdnet/clips/1.wav"),
                Path("/data/birdnet/clips/.1.deleting"),
            )
        }
        with _Patched([first, second]) as io:
            io.stage.side_effect = [(staged_first, {first[0].id}), ({}, set())]
            result = await delete_expired_detections(
                _session_factory, Path("/data"), cutoff=CUTOFF, batch_rows=2
            )

        assert [call.args[1] for call in io.delete.await_args_list] == [
            [first[1].id],
            [second[0].id],
        ]
        assert io.find.await_args_list[1].args[3] == (first[1].started_at_us, first[1].id)
        assert result.detections_deleted == 2
        assert result.errors == 1
        assert result.complete is True

    async def test_mid_batch_reviewed_row_passes_only_deleted_ids_to_finalize(self) -> None:
        """When DELETE skips a mid-batch reviewed row, finalize receives only deleted ids."""
        rows = _rows(2, clip=True)
        staged = {
            row.id: (
                Path(f"/data/birdnet/{row.clip_path}"),
                Path(f"/data/birdnet/clips/.{row.id}.deleting"),
            )
            for row in rows
        }
        with _Patched([rows]) as io:
            io.stage.return_value = (staged, set())
            io.delete.side_effect = None
            io.delete.return_value = {rows[1].id}
            result = await delete_expired_detections(
                _session_factory, Path("/data"), cutoff=CUTOFF, batch_rows=100
            )

        io.finalize.assert_awaited_once_with(staged, {rows[1].id})
        assert result.detections_deleted == 1
        assert result.clips_deleted == 1

    async def test_delete_exception_still_restores_staged_clips(self) -> None:
        """A DB failure during DELETE restores every staged clip via finalize_clips."""
        rows = _rows(2, clip=True)
        staged = {
            row.id: (
                Path(f"/data/birdnet/{row.clip_path}"),
                Path(f"/data/birdnet/clips/.{row.id}.deleting"),
            )
            for row in rows
        }
        with _Patched([rows]) as io:
            io.stage.return_value = (staged, set())
            io.delete.side_effect = RuntimeError("database is locked")
            with pytest.raises(RuntimeError, match="database is locked"):
                await delete_expired_detections(
                    _session_factory, Path("/data"), cutoff=CUTOFF, batch_rows=100
                )

        io.finalize.assert_awaited_once_with(staged, set())


# ---------------------------------------------------------------------------
# Clips
# ---------------------------------------------------------------------------


class TestDeleteClips:
    """Tests for delete_clips()."""

    async def test_rows_without_clip_touch_nothing(self, tmp_path: Path) -> None:
        """No clip paths → nothing removed, nothing failed."""
        assert await delete_clips(tmp_path, _rows(3)) == (0, set())

    async def test_removes_clip_from_analyzer_workspace(self, tmp_path: Path) -> None:
        """The clip lies at {workspace}/{analyzer}/{clip_path} and is removed."""
        rows = _rows(1, clip=True)
        clip = tmp_path / "birdnet" / "clips" / "0.wav"
        clip.parent.mkdir(parents=True)
        clip.write_bytes(b"RIFF")

        removed, failed = await delete_clips(tmp_path, rows)

        assert (removed, failed) == (1, set())
        assert not clip.exists()

    async def test_missing_clip_is_not_an_error(self, tmp_path: Path) -> None:
        """A clip that is already gone does not keep its row."""
        assert await delete_clips(tmp_path, _rows(1, clip=True)) == (0, set())

    async def test_path_outside_workspace_is_not_touched(self, tmp_path: Path) -> None:
        """A clip path that leaves the workspace names no file of ours."""
        workspace = tmp_path / "data"
        (workspace / "birdnet").mkdir(parents=True)
        outside = tmp_path / "outside.wav"
        outside.write_bytes(b"RIFF")
        row = ExpiredDetection("a" * 32, 1, "birdnet", "../../outside.wav")

        removed, failed = await delete_clips(workspace, [row])

        assert (removed, failed) == (0, set())
        assert outside.exists()

    async def test_unlink_error_reports_the_detection(self, tmp_path: Path) -> None:
        """An OSError on unlink → the detection id comes back as failed."""
        rows = _rows(2, clip=True)
        for row in rows:
            clip = tmp_path / "birdnet" / str(row.clip_path)
            clip.parent.mkdir(parents=True, exist_ok=True)
            clip.write_bytes(b"RIFF")

        real_unlink = Path.unlink

        def _unlink(self: Path, missing_ok: bool = False) -> None:
            if self.name == "0.wav":
                raise PermissionError("read-only")
            real_unlink(self, missing_ok=missing_ok)

        with patch.object(Path, "unlink", _unlink):
            removed, failed = await delete_clips(tmp_path, rows)

        assert removed == 1
        assert failed == {rows[0].id}

    async def test_unlink_errors_are_logged_once_per_batch(self, tmp_path: Path) -> None:
        """A workspace that is not writable gives one log line, not one per clip."""
        rows = _rows(5, clip=True)

        def _unlink(self: Path, missing_ok: bool = False) -> None:
            raise PermissionError("read-only")

        with patch.object(Path, "unlink", _unlink), patch.object(dm, "log") as mock_log:
            removed, failed = await delete_clips(tmp_path, rows)

        assert removed == 0
        assert failed == {row.id for row in rows}
        mock_log.warning.assert_called_once()
        assert mock_log.warning.call_args.args[0] == "janitor.detection_clips_not_deleted"
        assert mock_log.warning.call_args.kwargs["count"] == 5


class TestStageAndFinalizeClips:
    """Tests for stage_clips() and finalize_clips()."""

    async def test_finalize_unlinks_deleted_and_restores_kept_clips(self, tmp_path: Path) -> None:
        """Deleted rows have staged clips unlinked; kept rows have clips restored intact."""
        rows = _rows(2, clip=True)
        clips_dir = tmp_path / "birdnet" / "clips"
        clips_dir.mkdir(parents=True)
        clip0 = clips_dir / "0.wav"
        clip1 = clips_dir / "1.wav"
        clip0.write_bytes(b"RIFF-keep")
        clip1.write_bytes(b"RIFF-drop")

        staged, failed = await stage_clips(tmp_path, rows)

        assert failed == set()
        assert set(staged) == {rows[0].id, rows[1].id}
        assert not clip0.exists()
        assert not clip1.exists()

        removed = await finalize_clips(staged, {rows[1].id})

        assert removed == 1
        assert clip0.exists()
        assert clip0.read_bytes() == b"RIFF-keep"
        assert not clip1.exists()
        assert not list(clips_dir.glob("*.deleting"))

    async def test_stage_recovers_preexisting_staged_clip(self, tmp_path: Path) -> None:
        """A leftover .deleting file from an interrupted batch is picked up cleanly."""
        rows = _rows(1, clip=True)
        clips_dir = tmp_path / "birdnet" / "clips"
        clips_dir.mkdir(parents=True)
        leftover = clips_dir / f".{rows[0].id}.deleting"
        leftover.write_bytes(b"RIFF-leftover")

        staged, failed = await stage_clips(tmp_path, rows)

        assert failed == set()
        assert rows[0].id in staged
        removed = await finalize_clips(staged, {rows[0].id})
        assert removed == 1
        assert not leftover.exists()

    async def test_stage_error_reports_detection_and_logs_once(self, tmp_path: Path) -> None:
        """An OSError on rename marks the detection failed and emits one batch warning."""
        rows = _rows(3, clip=True)

        def _rename(self: Path, target: Path) -> Path:
            raise PermissionError("read-only")

        with patch.object(Path, "rename", _rename), patch.object(dm, "log") as mock_log:
            staged, failed = await stage_clips(tmp_path, rows)

        assert staged == {}
        assert failed == {row.id for row in rows}
        mock_log.warning.assert_called_once()
        assert mock_log.warning.call_args.args[0] == "janitor.detection_clips_not_deleted"
        assert mock_log.warning.call_args.kwargs["count"] == 3

    async def test_stage_skips_path_outside_workspace(self, tmp_path: Path) -> None:
        """A clip path leaving the analyzer workspace is never renamed."""
        workspace = tmp_path / "data"
        (workspace / "birdnet").mkdir(parents=True)
        outside = tmp_path / "outside.wav"
        outside.write_bytes(b"RIFF")
        row = ExpiredDetection("a" * 32, 1, "birdnet", "../../outside.wav")

        staged, failed = await stage_clips(workspace, [row])

        assert (staged, failed) == ({}, set())
        assert outside.exists()


# ---------------------------------------------------------------------------
# WAL checkpoint
# ---------------------------------------------------------------------------


class TestIsCheckpointDue:
    """Tests for is_checkpoint_due()."""

    @pytest.mark.parametrize("interval_s", [0, 0.0, -1])
    def test_never_due_when_switched_off(self, interval_s: float) -> None:
        """An interval of 0 or less switches the Janitor's checkpoint off."""
        assert is_checkpoint_due(interval_s, None, 1000.0) is False
        assert is_checkpoint_due(interval_s, 0.0, 1000.0) is False

    def test_due_on_first_cycle(self) -> None:
        """No checkpoint yet → due at once, a leftover WAL is checkpointed at start."""
        assert is_checkpoint_due(300, None, 5.0) is True

    def test_not_due_before_interval(self) -> None:
        """299 s after the last checkpoint at a 300 s interval → not due."""
        assert is_checkpoint_due(300, 1000.0, 1299.0) is False

    def test_due_when_interval_has_passed(self) -> None:
        """300 s and more after the last checkpoint → due."""
        assert is_checkpoint_due(300, 1000.0, 1300.0) is True
        assert is_checkpoint_due(300, 1000.0, 5000.0) is True


class TestRunWalCheckpoint:
    """Tests for run_wal_checkpoint() logging."""

    async def _run(self, result: WalCheckpointResult) -> MagicMock:
        with (
            patch.object(dm, "checkpoint_wal", AsyncMock(return_value=result)),
            patch.object(dm, "log") as mock_log,
        ):
            assert await run_wal_checkpoint() is result
        return mock_log

    async def test_complete_checkpoint_is_logged_at_debug(self) -> None:
        """The normal case leaves no line in a station's log."""
        mock_log = await self._run(WalCheckpointResult(False, 0, 0, 0))

        mock_log.debug.assert_called_once()
        mock_log.warning.assert_not_called()

    async def test_busy_with_small_wal_is_not_a_warning(self) -> None:
        """A reader was in the way but the WAL is small → next time."""
        mock_log = await self._run(WalCheckpointResult(False, 40, 10, 164_832))

        mock_log.warning.assert_not_called()

    async def test_busy_with_large_wal_warns(self) -> None:
        """A WAL past the limit that cannot be checkpointed is worth a warning."""
        mock_log = await self._run(WalCheckpointResult(False, 20_000, 10, WAL_SIZE_WARNING_BYTES))

        mock_log.warning.assert_called_once()
        assert mock_log.warning.call_args.args[0] == "janitor.wal_checkpoint_blocked"
        assert mock_log.warning.call_args.kwargs["wal_size_bytes"] == WAL_SIZE_WARNING_BYTES
