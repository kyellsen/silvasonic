"""Unit tests for the detection row of a bat pass and the model it names."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from silvasonic.bats.detections import build_detection, clip_bounds_s, pass_bounds_s
from silvasonic.bats.model import LABELS, MODEL_INFO
from silvasonic.bats.passes import BatPass
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.schemas.bats import BatsDetectionDetails

STARTED_AT = datetime(2027, 4, 12, 20, 30, 0, tzinfo=UTC)


def _pass(start_frame: int = 1500, end_frame: int = 2512, peak_frame: int | None = None) -> BatPass:
    return BatPass(
        label_index=LABELS.index("Pipistrellus pipistrellus"),
        start_frame=start_frame,
        end_frame=end_frame,
        confidence=0.93,
        mean_confidence=0.81,
        window_count=3,
        peak_frame=start_frame if peak_frame is None else peak_frame,
    )


def _detection(bat_pass: BatPass | None = None, clip_path: str | None = "clips/a.wav") -> Detection:
    return build_detection(
        recording_id=uuid.UUID(int=7),
        recording_started_at=STARTED_AT,
        duration_s=10.0,
        bat_pass=bat_pass or _pass(),
        model_id=MODEL_INFO.id,
        min_confidence=0.5,
        clip_path=clip_path,
        clip_span_s=None if clip_path is None else (2.75, 4.274),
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
class TestClipBounds:
    """A clip is the strongest window with its padding, however long the pass."""

    def test_the_strongest_window_with_padding(self) -> None:
        bat_pass = _pass(0, 5001, peak_frame=2500)
        assert clip_bounds_s(bat_pass, 10.0, 0.25) == pytest.approx((4.75, 6.274))

    def test_a_long_pass_gets_a_short_clip(self) -> None:
        start_s, end_s = clip_bounds_s(_pass(0, 5001, peak_frame=1000), 10.0, 0.25)
        assert end_s - start_s == pytest.approx(1.524)

    def test_padding_is_clamped_to_the_recording(self) -> None:
        assert clip_bounds_s(_pass(0, 512, peak_frame=0), 10.0, 0.25) == pytest.approx((0.0, 1.274))
        assert clip_bounds_s(_pass(4489, 5001, peak_frame=4489), 10.0, 0.25) == pytest.approx(
            (8.728, 10.0)
        )

    def test_a_recording_shorter_than_a_window(self) -> None:
        assert clip_bounds_s(_pass(0, 300, peak_frame=0), 0.6, 0.25) == pytest.approx((0.0, 0.6))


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

    def test_the_detection_names_its_model(self) -> None:
        """By the ``analysis_models`` row, not by a copy in ``details`` (ADR-0046)."""
        detection = _detection()
        assert detection.model_id == "bsg-bat-0-21-42f209d0"
        assert not [key for key in detection.details if key.startswith("model")]

    def test_details_follow_the_contract(self) -> None:
        details = BatsDetectionDetails.model_validate(_detection().details)
        assert details.min_confidence == 0.5
        assert details.window_count == 3
        assert details.mean_confidence == pytest.approx(0.81)

    def test_details_name_where_the_clip_lies(self) -> None:
        """The detection spans the pass; the clip is an excerpt of it."""
        details = BatsDetectionDetails.model_validate(_detection().details)
        assert (details.clip_start_s, details.clip_end_s) == (2.75, 4.274)

    def test_without_a_clip_its_span_is_none(self) -> None:
        details = BatsDetectionDetails.model_validate(_detection(clip_path=None).details)
        assert (details.clip_start_s, details.clip_end_s) == (None, None)

    def test_the_span_carries_no_float_noise(self) -> None:
        detection = build_detection(
            recording_id=uuid.UUID(int=7),
            recording_started_at=STARTED_AT,
            duration_s=10.0,
            bat_pass=_pass(),
            model_id=MODEL_INFO.id,
            min_confidence=0.5,
            clip_path="clips/a.wav",
            clip_span_s=clip_bounds_s(_pass(0, 5001, peak_frame=2500), 10.0, 0.25),
        )
        assert (detection.details["clip_start_s"], detection.details["clip_end_s"]) == (
            4.75,
            6.274,
        )

    def test_the_model_is_the_one_in_use(self) -> None:
        """Another model's detections name that model, not the default."""
        detection = build_detection(
            recording_id=uuid.UUID(int=7),
            recording_started_at=STARTED_AT,
            duration_s=10.0,
            bat_pass=_pass(),
            model_id="other-9-cdcdcdcd",
            min_confidence=0.5,
            clip_path=None,
            clip_span_s=None,
        )
        assert detection.model_id == "other-9-cdcdcdcd"
