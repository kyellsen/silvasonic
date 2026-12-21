"""Unit tests for the Reconciliation Audit module.

Tests the startup audit that heals Split-Brain state by marking
orphaned recordings as deleted (``deleted_at``, ``deletion_reason = missing``),
and that it marks nothing it cannot know is gone (bug hunt P-04).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from silvasonic.processor import reconciliation


def _session(rows: list[tuple[object, str | None, str | None]]) -> AsyncMock:
    """A session whose SELECT returns ``rows``; every later statement succeeds."""
    select_result = MagicMock()
    select_result.fetchall.return_value = rows
    session = AsyncMock()
    session.execute = AsyncMock(return_value=select_result)
    session.commit = AsyncMock()
    return session


def _wav(base: Path, rel_path: str) -> None:
    path = base / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"RIFF" + b"\x00" * 100)


def _marked(session: AsyncMock) -> list[object]:
    """The ids the audit marked, from its UPDATE statements."""
    ids: list[object] = []
    for call in session.execute.await_args_list[1:]:
        ids.extend(call.args[1]["ids"])
    return ids


@pytest.mark.unit
class TestReconciliationAudit:
    """Verify Reconciliation Audit logic."""

    async def test_missing_file_marked_deleted(self, tmp_path: Path) -> None:
        """DB row with deleted_at IS NULL, file absent → sets deleted_at, reason missing."""
        _wav(tmp_path, "mic-01/data/processed/other.wav")
        session = _session([(42, "mic-01/data/processed/missing.wav", None)])

        count = await reconciliation.run_audit(session, tmp_path)

        assert count == 1
        session.commit.assert_called_once()
        update_sql, update_params = session.execute.await_args_list[1].args
        assert "deleted_at = :now" in str(update_sql)
        now = update_params.pop("now")
        assert isinstance(now, datetime)
        assert now.tzinfo is not None
        assert update_params == {"ids": [42], "reason": "missing"}

    async def test_existing_file_unchanged(self, tmp_path: Path) -> None:
        """DB row with deleted_at IS NULL, file present → no change."""
        _wav(tmp_path, "mic-01/data/processed/exists.wav")
        session = _session([(1, "mic-01/data/processed/exists.wav", None)])

        count = await reconciliation.run_audit(session, tmp_path)

        assert count == 0
        session.commit.assert_not_called()

    async def test_already_deleted_row_skipped(self, tmp_path: Path) -> None:
        """Rows with deleted_at set are not returned by the query at all."""
        session = _session([])

        assert await reconciliation.run_audit(session, tmp_path) == 0

    async def test_reconciled_count_reported(self, tmp_path: Path) -> None:
        """Returns correct count of reconciled (missing) rows."""
        _wav(tmp_path, "mic-01/data/processed/kept.wav")
        session = _session(
            [
                (1, "mic-01/data/processed/gone1.wav", None),
                (2, "mic-01/data/processed/gone2.wav", None),
                (3, "mic-01/data/processed/gone3.wav", None),
                (4, "mic-01/data/processed/kept.wav", None),
            ]
        )

        assert await reconciliation.run_audit(session, tmp_path) == 3
        assert _marked(session) == [1, 2, 3]

    async def test_raw_only_recording_file_checked(self, tmp_path: Path) -> None:
        """Raw-only recording (processed_path=NULL) uses raw_path for check.

        Regression test for raw-only microphones: the audit must not crash
        with TypeError (PosixPath / NoneType).

        See: Processor Logs 2026-03-30 — reconciliation_failed TypeError.
        """
        _wav(tmp_path, "rode-nt-usb-p3d6/data/raw/audio.wav")
        session = _session([(10, None, "rode-nt-usb-p3d6/data/raw/audio.wav")])

        count = await reconciliation.run_audit(session, tmp_path)

        assert count == 0  # File exists, no reconciliation needed
        session.commit.assert_not_called()

    async def test_null_check_file_skipped(self, tmp_path: Path) -> None:
        """Row where both processed_path and raw_path are NULL is skipped."""
        _wav(tmp_path, "mic-01/data/raw/other.wav")
        session = _session([(99, None, None)])

        assert await reconciliation.run_audit(session, tmp_path) == 0

    @pytest.mark.parametrize("surviving", ["processed", "raw"])
    async def test_surviving_file_keeps_the_row(self, tmp_path: Path, surviving: str) -> None:
        """One file of a twin-stream segment gone, the other still there → row kept (P-04).

        Marked as missing, the surviving file would never be uploaded or deleted.
        """
        _wav(tmp_path, f"mic-01/data/{surviving}/valid.wav")
        gone = "raw" if surviving == "processed" else "processed"
        _wav(tmp_path, f"mic-01/data/{gone}/other.wav")
        session = _session([(44, "mic-01/data/processed/valid.wav", "mic-01/data/raw/valid.wav")])

        assert await reconciliation.run_audit(session, tmp_path) == 0
        session.commit.assert_not_called()

    async def test_twin_stream_both_exist_unchanged(self, tmp_path: Path) -> None:
        """Twin stream where both files exist → unchanged."""
        _wav(tmp_path, "mic-01/data/processed/valid.wav")
        _wav(tmp_path, "mic-01/data/raw/valid.wav")
        session = _session([(44, "mic-01/data/processed/valid.wav", "mic-01/data/raw/valid.wav")])

        assert await reconciliation.run_audit(session, tmp_path) == 0
        session.commit.assert_not_called()

    async def test_twin_stream_both_missing_marked_deleted(self, tmp_path: Path) -> None:
        """Twin stream where both files are missing → marked deleted."""
        _wav(tmp_path, "mic-01/data/processed/other.wav")
        _wav(tmp_path, "mic-01/data/raw/other.wav")
        session = _session(
            [(45, "mic-01/data/processed/missing.wav", "mic-01/data/raw/missing.wav")]
        )

        assert await reconciliation.run_audit(session, tmp_path) == 1
        session.commit.assert_called_once()


def _inventory(count: int) -> list[tuple[object, str | None, str | None]]:
    return [
        (i, f"mic-01/data/processed/seg{i}.wav", f"mic-01/data/raw/seg{i}.wav")
        for i in range(count)
    ]


@pytest.mark.unit
class TestNothingMarkedWithoutKnowing:
    """A missing, empty or unreadable workspace marks nothing (P-04)."""

    async def test_missing_recordings_dir(self, tmp_path: Path) -> None:
        """The mount is not there: nothing is marked."""
        session = _session(_inventory(500))

        assert await reconciliation.run_audit(session, tmp_path / "not-mounted") == 0
        session.commit.assert_not_called()

    async def test_empty_recordings_dir(self, tmp_path: Path) -> None:
        """An empty mountpoint while recordings are live: nothing is marked."""
        session = _session(_inventory(500))

        assert await reconciliation.run_audit(session, tmp_path) == 0
        session.commit.assert_not_called()

    async def test_unreadable_stream_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A directory that cannot be listed (SELinux label, I/O error) leaves its rows alone."""
        (tmp_path / "mic-01" / "data" / "raw").mkdir(parents=True)
        (tmp_path / "mic-01" / "data" / "processed").mkdir(parents=True)
        real_scandir = reconciliation.os.scandir

        def denied(path: Path) -> object:
            if str(path).endswith("/data/raw") or str(path).endswith("/data/processed"):
                raise PermissionError(13, "Permission denied")
            return real_scandir(path)

        monkeypatch.setattr(reconciliation.os, "scandir", denied)
        session = _session(_inventory(5))

        assert await reconciliation.run_audit(session, tmp_path) == 0

    async def test_whole_inventory_gone_is_not_believed(self, tmp_path: Path) -> None:
        """Directories exist but hold none of 500 live recordings: nothing is marked."""
        _wav(tmp_path, "mic-01/data/processed/2099-new.wav")
        _wav(tmp_path, "mic-01/data/raw/2099-new.wav")
        session = _session(_inventory(500))

        assert await reconciliation.run_audit(session, tmp_path) == 0
        session.commit.assert_not_called()

    async def test_a_few_rows_all_gone_are_marked(self, tmp_path: Path) -> None:
        """Below the plausibility floor a fully missing inventory is believed."""
        _wav(tmp_path, "mic-01/data/processed/other.wav")
        _wav(tmp_path, "mic-01/data/raw/other.wav")
        session = _session(_inventory(reconciliation.IMPLAUSIBLE_MIN_ROWS - 1))

        assert (
            await reconciliation.run_audit(session, tmp_path)
            == reconciliation.IMPLAUSIBLE_MIN_ROWS - 1
        )

    async def test_multi_batch_pagination_reconciles_across_pages(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Keyset pagination checks every page and marks missing rows across all batches."""
        _wav(tmp_path, "mic-01/data/raw/keep1.wav")
        _wav(tmp_path, "mic-01/data/raw/keep2.wav")

        pages = [
            [
                ("id-1", None, "mic-01/data/raw/gone1.wav", 100),
                ("id-2", None, "mic-01/data/raw/keep1.wav", 200),
                ("id-3", None, "mic-01/data/raw/gone2.wav", 300),
            ],
            [
                ("id-4", None, "mic-01/data/raw/keep2.wav", 400),
                ("id-5", None, "mic-01/data/raw/gone3.wav", 500),
            ],
        ]
        results = [MagicMock(fetchall=MagicMock(return_value=p)) for p in pages]
        update_res = MagicMock()
        session = AsyncMock()
        session.execute = AsyncMock(side_effect=[*results, update_res])
        session.commit = AsyncMock()
        monkeypatch.setattr(reconciliation, "_SCAN_BATCH", 3)

        count = await reconciliation.run_audit(session, tmp_path)

        assert count == 3
        assert session.execute.await_count == 3
        # Second SELECT uses keyset cursor from page 1's last row
        second_stmt = session.execute.await_args_list[1].args[0]
        second_params = list(second_stmt.compile().params.values())
        assert 300 in second_params
        assert "id-3" in second_params
        update_params = session.execute.await_args_list[2].args[1]
        assert update_params["ids"] == ["id-1", "id-3", "id-5"]
