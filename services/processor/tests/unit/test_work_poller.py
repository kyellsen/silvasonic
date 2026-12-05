"""Unit tests for the work poller: how a result row becomes a pending recording.

The query itself runs against a real database in
``tests/integration/test_work_poller.py``.
"""

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from silvasonic.core.database.types import to_epoch_us
from silvasonic.processor.modules.work_poller import archived_bytes, find_pending_uploads

STARTED = datetime(2026, 4, 3, 18, 5, 21, tzinfo=UTC)


@pytest.fixture
def mock_session() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def recordings_dir(tmp_path: Path) -> Path:
    """Provide a realistic recordings_dir base path."""
    return tmp_path / "recorder"


def _row(**overrides: Any) -> tuple[Any, ...]:
    """A result row of the pending query, in its column order."""
    row: dict[str, Any] = {
        "id": uuid.UUID(int=42).hex,
        "raw_path": "ultramic-384-evo-034f/data/raw/2026-04-03T18-05-21Z_10s_8a4b57f5_00000000.wav",
        "raw_size_bytes": 7_680_044,
        "processed_path": (
            "ultramic-384-evo-034f/data/processed/2026-04-03T18-05-21Z_10s_8a4b57f5_00000000.wav"
        ),
        "sample_rate_hz": 384_000,
        "started_at": to_epoch_us(STARTED),
        "hardware_id": "0869-0389-00000000034F",
        "profile_slug": "ultramic_384_evo",
        "bat_state": "done",
        "bat_activity": 1,
        "bat_detection_count": 2,
        "uploaded_streams": "processed,raw",
    }
    row.update(overrides)
    return tuple(row.values())


def _result(rows: list[tuple[Any, ...]]) -> MagicMock:
    result = MagicMock()
    result.all.return_value = rows
    return result


@pytest.mark.unit
async def test_row_becomes_pending_recording(mock_session: AsyncMock, recordings_dir: Path) -> None:
    """Every column reaches its field, paths absolute below recordings_dir."""
    mock_session.execute.return_value = _result([_row()])

    [rec] = await find_pending_uploads(mock_session, recordings_dir)

    assert rec.recording_id == uuid.UUID(int=42)
    assert rec.raw_path.is_absolute()
    assert rec.raw_path.parts[-4:] == (
        "ultramic-384-evo-034f",
        "data",
        "raw",
        "2026-04-03T18-05-21Z_10s_8a4b57f5_00000000.wav",
    )
    assert rec.processed_path is not None
    assert rec.processed_path.parent.name == "processed"
    assert rec.sample_rate_hz == 384_000
    assert rec.started_at == STARTED
    assert rec.hardware_id == "0869-0389-00000000034F"
    assert rec.profile_slug == "ultramic_384_evo"
    assert rec.bat_state == "done"
    assert rec.bat_activity is True
    assert rec.bat_detection_count == 2
    assert rec.uploaded_streams == {"processed", "raw"}
    assert rec.raw_indexed is True
    assert rec.station_name == ""


@pytest.mark.unit
async def test_absent_values_become_defaults(mock_session: AsyncMock, recordings_dir: Path) -> None:
    """A raw-only microphone without profile and without bat analysis."""
    mock_session.execute.return_value = _result(
        [
            _row(
                processed_path=None,
                profile_slug=None,
                bat_state=None,
                bat_activity=None,
                bat_detection_count=None,
                uploaded_streams=None,
            )
        ]
    )

    [rec] = await find_pending_uploads(mock_session, recordings_dir)

    assert rec.processed_path is None
    assert rec.profile_slug is None
    assert rec.bat_state is None
    assert rec.bat_activity is None
    assert rec.bat_detection_count is None
    assert rec.uploaded_streams == set()


@pytest.mark.unit
async def test_parameters_reach_the_query(mock_session: AsyncMock, recordings_dir: Path) -> None:
    """Batch size, retries and the bat wait are bound, not formatted into the SQL."""
    mock_session.execute.return_value = _result([])
    now = datetime(2026, 12, 5, 12, tzinfo=UTC)

    pending = await find_pending_uploads(
        mock_session,
        recordings_dir,
        batch_size=5,
        max_retries=3,
        now=now,
        wait_for_bats=True,
        release_silent=["u1", "u2"],
    )

    assert pending == []
    params = mock_session.execute.call_args.args[1]
    assert params["batch_size"] == 5
    assert params["max_retries"] == 3
    assert params["wait_for_bats"] is True
    assert params["release_silent"] == '["u1", "u2"]'
    assert params["wait_cutoff"] == to_epoch_us(datetime(2026, 12, 4, 12, tzinfo=UTC))


@pytest.mark.unit
async def test_archived_bytes_reads_the_sum(mock_session: AsyncMock) -> None:
    """The period's bytes come back as an int."""
    result = MagicMock()
    result.scalar_one.return_value = 1234
    mock_session.execute.return_value = result

    assert await archived_bytes(mock_session, STARTED, STARTED) == 1234
