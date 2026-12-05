"""Unit tests for the detection row of a bat pass and its provenance."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from silvasonic.bats.detections import build_detection, pass_bounds_s
from silvasonic.bats.model import (
    LABELS,
    MODEL_LICENCE,
    MODEL_NAME,
    MODEL_SHA256,
    MODEL_VERSION,
    ModelProvenance,
)
from silvasonic.bats.passes import BatPass
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.schemas.bats import BatsDetectionDetails

PROVENANCE = ModelProvenance(
    name=MODEL_NAME, version=MODEL_VERSION, sha256=MODEL_SHA256, licence=MODEL_LICENCE
)
STARTED_AT = datetime(2027, 4, 12, 20, 30, 0, tzinfo=UTC)


def _pass(start_frame: int = 1500, end_frame: int = 2512) -> BatPass:
    return BatPass(
        label_index=LABELS.index("Pipistrellus pipistrellus"),
        start_frame=start_frame,
        end_frame=end_frame,
        confidence=0.93,
        mean_confidence=0.81,
        window_count=3,
    )


def _detection(bat_pass: BatPass | None = None, clip_path: str | None = "clips/a.wav") -> Detection:
    return build_detection(
        recording_id=uuid.UUID(int=7),
        recording_started_at=STARTED_AT,
        duration_s=10.0,
        bat_pass=bat_pass or _pass(),
        provenance=PROVENANCE,
        min_confidence=0.5,
        clip_path=clip_path,
    )


@pytest.mark.unit
class TestPassBounds:
    """Frames to seconds."""

    def test_frames_are_two_milliseconds(self) -> None:
        assert pass_bounds_s(_pass(1500, 2512), 10.0) == pytest.approx((3.0, 5.024))

    def test_end_is_clamped_to_the_recording(self) -> None:
        """The last frame is centred on the recording's last samples."""
        assert pass_bounds_s(_pass(4489, 5001), 10.0) == pytest.approx((8.978, 10.0))


@pytest.mark.unit
class TestBuildDetection:
    """What the worker stores for one pass."""

    def test_species_and_label(self) -> None:
        detection = _detection()
        assert detection.analyzer == "bats"
        assert detection.label == "Pipistrellus pipistrellus"
        assert detection.species_id == "pipistrellus-pipistrellus"

    def test_time_span(self) -> None:
        detection = _detection()
        assert detection.started_at == STARTED_AT + timedelta(seconds=3.0)
        assert detection.ended_at == STARTED_AT + timedelta(seconds=5.024)

    def test_confidence_is_the_highest_window(self) -> None:
        assert _detection().confidence == pytest.approx(0.93)

    def test_clip_path(self) -> None:
        assert _detection().clip_path == "clips/a.wav"
        assert _detection(clip_path=None).clip_path is None

    def test_provenance_is_stored_with_the_detection(self) -> None:
        """Model, version, SHA-256 of the weights and licence (ADR-0046)."""
        details = _detection().details
        assert details["model_name"] == "BSG-BAT"
        assert details["model_version"] == "0.21"
        assert details["model_sha256"] == MODEL_SHA256
        assert details["model_licence"] == "CC-BY-4.0"

    def test_details_follow_the_contract(self) -> None:
        details = BatsDetectionDetails.model_validate(_detection().details)
        assert details.min_confidence == 0.5
        assert details.window_count == 3
        assert details.mean_confidence == pytest.approx(0.81)

    def test_provenance_comes_from_the_model_in_use(self) -> None:
        """Another model's detections name that model, not the default."""
        other = ModelProvenance(name="OTHER", version="9", sha256="cd" * 32, licence="CC0-1.0")
        detection = build_detection(
            recording_id=uuid.UUID(int=7),
            recording_started_at=STARTED_AT,
            duration_s=10.0,
            bat_pass=_pass(),
            provenance=other,
            min_confidence=0.5,
            clip_path=None,
        )
        assert detection.details["model_name"] == "OTHER"
        assert detection.details["model_sha256"] == "cd" * 32
