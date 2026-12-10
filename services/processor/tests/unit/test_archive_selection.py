"""Unit tests for the archive selection: which files of a recording go up (ADR-0040)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.schemas.settings import ArchiveSettings
from silvasonic.processor.modules.archive_selection import judged_silent, select_files
from silvasonic.processor.modules.work_poller import PendingRecording

ULTRA = "0869-0389-00000000034F"
RODE = "rode-nt-usb"
DEFAULT = ArchiveSettings()
OPTED_IN = ArchiveSettings(release_silent=[ULTRA, RODE])
#: The bat worker's verdict on a silent file.
SILENT = {"bat_state": "done", "bat_activity": False, "bat_detection_count": 0}


def _ultrasonic(**overrides: Any) -> PendingRecording:
    fields: dict[str, Any] = {
        "recording_id": uuid.UUID(int=1),
        "raw_path": Path("/r/ultra/data/raw/a.flac"),
        "processed_path": Path("/r/ultra/data/processed/a.flac"),
        "sample_rate_hz": 384_000,
        "started_at": datetime(2027, 1, 5, 22, tzinfo=UTC),
        "hardware_id": ULTRA,
        "profile_slug": "ultramic_384_evo",
    }
    fields.update(overrides)
    return PendingRecording(**fields)


def _audible(**overrides: Any) -> PendingRecording:
    fields: dict[str, Any] = {
        "raw_path": Path("/r/rode/data/raw/a.flac"),
        "processed_path": None,
        "sample_rate_hz": 48_000,
        "hardware_id": RODE,
    }
    fields.update(overrides)
    return _ultrasonic(**fields)


def _picked(rec: PendingRecording, archive: ArchiveSettings = DEFAULT) -> set[str]:
    return {c.stream for c in select_files(rec, archive)}


@pytest.mark.unit
class TestDefault:
    """Every stream of every microphone goes up."""

    def test_ultrasonic_sends_both_streams(self) -> None:
        assert _picked(_ultrasonic()) == {"raw", "processed"}

    def test_silent_ultrasonic_still_sends_both(self) -> None:
        """Without the opt-in, the bat worker's verdict changes nothing."""
        assert _picked(_ultrasonic(**SILENT)) == {"raw", "processed"}

    def test_audible_sends_its_raw_file(self) -> None:
        assert _picked(_audible()) == {"raw"}

    def test_raw_only_ultrasonic_sends_its_raw_file(self) -> None:
        assert _picked(_ultrasonic(processed_path=None)) == {"raw"}

    def test_choice_carries_the_path(self) -> None:
        rec = _ultrasonic()
        paths = {c.stream: c.path for c in select_files(rec, DEFAULT)}
        assert paths == {"raw": rec.raw_path, "processed": rec.processed_path}


@pytest.mark.unit
class TestReleaseSilent:
    """An opted-in microphone leaves out raw ultrasonic files judged silent."""

    def test_silent_raw_file_is_left_out(self) -> None:
        rec = _ultrasonic(**SILENT)
        assert judged_silent(rec, OPTED_IN)
        assert _picked(rec, OPTED_IN) == {"processed"}

    def test_another_microphone_is_not_opted_in(self) -> None:
        archive = ArchiveSettings(release_silent=["someone-else"])
        assert _picked(_ultrasonic(**SILENT), archive) == {"raw", "processed"}

    @pytest.mark.parametrize(
        "verdict",
        [
            {**SILENT, "bat_activity": True},
            {**SILENT, "bat_detection_count": 1},
            {**SILENT, "bat_state": "running"},
            {**SILENT, "bat_state": "failed"},
            {**SILENT, "bat_state": "skipped"},
            {**SILENT, "bat_state": None},
            {**SILENT, "bat_activity": None},
            {**SILENT, "bat_detection_count": None},
        ],
        ids=[
            "activity",
            "detection",
            "running",
            "failed",
            "skipped",
            "no-analysis",
            "done-without-trigger-field",
            "done-without-count-field",
        ],
    )
    def test_anything_but_a_silent_verdict_goes_up(self, verdict: dict[str, Any]) -> None:
        """Unknown is not silent: only a finished analysis that found nothing releases."""
        assert _picked(_ultrasonic(**verdict), OPTED_IN) == {"raw", "processed"}

    def test_audible_microphone_is_never_released(self) -> None:
        """No audible trigger exists yet (ADR-0040 §2.2)."""
        assert _picked(_audible(**SILENT), OPTED_IN) == {"raw"}


@pytest.mark.unit
def test_uploaded_streams_are_left_out() -> None:
    """A retry after a partial upload sends only what is missing."""
    assert _picked(_ultrasonic(uploaded_streams={"processed"})) == {"raw"}
    assert _picked(_ultrasonic(uploaded_streams={"raw"})) == {"processed"}
    assert _picked(_ultrasonic(uploaded_streams={"raw", "processed"})) == set()
