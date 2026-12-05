"""Contracts of the bat analysis worker (ADR-0046, milestone v0.15.0).

The worker's section of the ``settings`` table, its entry in
``recordings.analysis_state`` and the ``details`` field of the detections it
writes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field
from silvasonic.core.schemas.analysis import AnalysisState

#: SHA-256 as lowercase hex.
SHA256_PATTERN = r"^[0-9a-f]{64}$"


class BatsSettings(BaseModel):
    """Bat analysis settings (section: ``bats``, v0.15.0).

    Lifecycle toggle (``enabled``) is in ``modules`` (ADR-0029).
    """

    #: Probability a species must reach in a window to be reported. The
    #: model's own default is 0.5 (a logit above 0).
    min_confidence: float = Field(0.5, ge=0.01, le=0.99)
    #: Audio kept before and after a detection in its clip.
    clip_padding_s: float = Field(0.25, ge=0.0, le=5.0)
    thread_count: int = Field(1, ge=1)
    processing_order: Literal["oldest_first", "newest_first"] = "oldest_first"
    #: Activity trigger: a window is active when it rises above the
    #: recording's own noise floor by at least this many decibels. Lower
    #: keeps and analyses more, higher less.
    trigger_threshold_db: float = Field(16.0, ge=3.0, le=60.0)
    #: Activity trigger: lower edge of the band it listens in. The default is
    #: the lower edge of the model's band; sound below this frequency neither
    #: reaches the model nor counts as ultrasonic activity.
    trigger_min_frequency_hz: float = Field(9000.0, ge=9000.0, le=100000.0)


class BatsAnalysisState(AnalysisState):
    """The ``bats`` entry of ``recordings.analysis_state`` for an analysed recording.

    Beside what every analyzer records, it keeps what the activity trigger
    found, apart from what the model made of it. The storage rule reads
    ``ultrasonic_activity`` (ADR-0040): a recording with ultrasonic activity
    is kept whether or not today's model names a species in it.

    Only a ``done`` entry carries these fields. A recording the worker
    skipped or failed on has a plain ``AnalysisState``.
    """

    #: The activity trigger fired on at least one window.
    ultrasonic_activity: bool
    #: Level of the recording's strongest window, in decibels above the noise
    #: floor: the highest ``trigger_threshold_db`` at which the trigger would
    #: still have fired. It does not depend on the threshold in force, so it
    #: tells what another threshold would have decided.
    activity_db: float
    #: Analysis windows of the recording.
    windows: int = Field(..., ge=0)
    #: Windows the trigger found active; these reached the model.
    windows_active: int = Field(..., ge=0)
    #: Lower edge of the band the trigger listened in for this recording: the
    #: ``trigger_min_frequency_hz`` in force when it was analysed. The level
    #: is a level in that band, so levels compare only between recordings
    #: with the same edge.
    trigger_min_frequency_hz: float = Field(..., gt=0.0)

    @classmethod
    def analysed(
        cls,
        *,
        detection_count: int,
        activity_db: float,
        windows: int,
        windows_active: int,
        trigger_min_frequency_hz: float,
    ) -> BatsAnalysisState:
        """Analysis finished; the trigger was active in *windows_active* windows."""
        return cls(
            state="done",
            finished_at=datetime.now(UTC),
            detection_count=detection_count,
            ultrasonic_activity=windows_active > 0,
            activity_db=round(activity_db, 1),
            windows=windows,
            windows_active=windows_active,
            trigger_min_frequency_hz=trigger_min_frequency_hz,
        )


class BatsDetectionDetails(BaseModel):
    """Data contract for the ``details`` field of a bat detection.

    The four ``model_*`` keys are the provenance ADR-0046 asks for with every
    result. They live here until ``detections`` has columns for them.
    """

    model_name: str = Field(..., min_length=1)
    model_version: str = Field(..., min_length=1)
    model_sha256: str = Field(..., pattern=SHA256_PATTERN)
    #: SPDX identifier of the licence the weights are under.
    model_licence: str = Field(..., min_length=1)
    min_confidence: float
    #: Analysis windows merged into this detection.
    window_count: int = Field(..., ge=1)
    #: Mean of those windows' probabilities; ``confidence`` is their maximum.
    mean_confidence: float
