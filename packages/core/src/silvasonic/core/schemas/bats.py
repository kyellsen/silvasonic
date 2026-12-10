"""Contracts of the bat analysis worker (ADR-0046, milestone v0.15.0).

The worker's section of the ``settings`` table, its entry in
``recordings.analysis_state`` and the ``details`` field of the detections it
writes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator
from silvasonic.core.schemas.analysis import AnalysisState


class BatsSettings(BaseModel):
    """Bat analysis settings (section: ``bats``, v0.15.0).

    Lifecycle toggle (``enabled``) is in ``modules`` (ADR-0029).
    """

    #: Probability a species must reach in a window to be reported. The
    #: model's own default is 0.5 (a logit above 0).
    min_confidence: float = Field(0.5, ge=0.01, le=0.99)
    #: Audio kept before and after a detection's strongest window in its clip.
    clip_padding_s: float = Field(0.25, ge=0.0, le=5.0)
    #: Inference threads of the model's session, read when the worker starts.
    #: At most the reference station's four cores; above the worker's CPU
    #: limit (one CPU, ADR-0020) more threads are only throttled.
    thread_count: int = Field(1, ge=1, le=4)
    processing_order: Literal["oldest_first", "newest_first"] = "oldest_first"
    #: Activity trigger: a window is active when it rises above the
    #: background of each mel bin by at least this many decibels. On real
    #: recordings that background is mostly the model's log offset, so the
    #: level is then the power over it and follows the microphone's gain.
    #: Lower sends more windows to the model, higher fewer. 23 dB is
    #: provisional: measured on reference recordings and one quiet room, not
    #: yet on a station's nights.
    trigger_threshold_db: float = Field(23.0, ge=3.0, le=60.0)
    #: Activity trigger: lower edge of the band it listens in. The default
    #: (15 kHz) keeps audible sound below 15 kHz out of the trigger while the
    #: model itself listens from 9 kHz on; sound below this frequency neither
    #: reaches the model nor counts as ultrasonic activity.
    trigger_min_frequency_hz: float = Field(15000.0, ge=9000.0, le=100000.0)


#: The rule of the activity trigger the worker computes ``activity_db`` with
#: (``silvasonic.bats.trigger``). Rule 3, since 2026-12-06: each cell over the
#: bin's averaged floor, bounded to 8 dB above the plain floor unless the bin
#: repeats like a pulse train, or over its plain floor where it stays above
#: that; the plain floor is bounded to 12 dB above the bin's gaps. Rule 2
#: (2026-12-06) had neither bound, rule 1 took the plain floor alone. A worker
#: that changes how the level is computed raises it.
TRIGGER_RULE = 3


class BatsAnalysisState(AnalysisState):
    """The ``bats`` entry of ``recordings.analysis_state`` for an analysed recording.

    Beside what every analyzer records, it keeps what the activity trigger
    found, apart from what the model made of it. ``ultrasonic_activity`` and
    ``detection_count`` are the input of the storage rule
    ``sync.archive.release_silent`` (ADR-0040, with the storage work): a
    microphone that opts in leaves out of the archive the Raw files that
    both the trigger and the model found silent. The Janitor does not read
    them.

    Every ``done`` entry carries both, ``detection_count`` 0 included: a
    reader takes a missing field for unknown, never for silent. A recording
    the worker skipped or failed on has a plain ``AnalysisState``.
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
    #: Rule of the activity trigger that computed ``activity_db``
    #: (:data:`TRIGGER_RULE`). Levels compare only between entries of one
    #: rule. An entry without the key was written under rule 1, before the
    #: key existed.
    trigger_rule: int = Field(1, ge=1)

    @model_validator(mode="after")
    def _counts_its_detections(self) -> Self:
        """``detection_count`` is required here, unlike in a plain entry."""
        if self.detection_count is None or self.detection_count < 0:
            msg = "a bats entry names its detection_count, 0 or more"
            raise ValueError(msg)
        return self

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
        """Analysis finished under :data:`TRIGGER_RULE`; *windows_active* windows were active."""
        return cls(
            state="done",
            finished_at=datetime.now(UTC),
            detection_count=detection_count,
            ultrasonic_activity=windows_active > 0,
            activity_db=round(activity_db, 1),
            windows=windows,
            windows_active=windows_active,
            trigger_min_frequency_hz=trigger_min_frequency_hz,
            trigger_rule=TRIGGER_RULE,
        )


class BatsDetectionDetails(BaseModel):
    """Data contract for the ``details`` field of a bat detection.

    What the pass was found with, and where its clip lies.  The model itself
    is not repeated here: ``detections.model_id`` names it (ADR-0046).

    The detection's ``started_at`` and ``ended_at`` span the whole pass. Its
    clip is an excerpt of that span: the window the model scored highest,
    with ``clip_padding_s`` on either side, within the recording.

    Rows written before the clip span existed (worker before 2026-12-06,
    406 of them on the first station) have neither ``clip_start_s`` nor
    ``clip_end_s``; both read as ``None``. With a ``clip_path`` such a row's
    clip is the whole pass with the ``clip_padding_s`` of that time on either
    side, which the row does not store; the clip file's length tells it.
    """

    min_confidence: float
    #: Analysis windows merged into this detection.
    window_count: int = Field(..., ge=1)
    #: Mean of those windows' probabilities; ``confidence`` is their maximum.
    mean_confidence: float
    #: Start of the clip in seconds from the recording's start; ``None`` when
    #: no clip was written (``clip_path`` is empty) or the row is older than
    #: the clip span (``clip_path`` is set, see above).
    clip_start_s: float | None = Field(None, ge=0.0)
    #: End of the clip in seconds from the recording's start; ``None`` with
    #: ``clip_start_s``.
    clip_end_s: float | None = Field(None, ge=0.0)

    @model_validator(mode="after")
    def _clip_span(self) -> Self:
        """A clip has both ends, the end after the start, or neither."""
        start, end = self.clip_start_s, self.clip_end_s
        if (start is None) != (end is None):
            msg = "clip_start_s and clip_end_s are both set or both None"
            raise ValueError(msg)
        if start is not None and end is not None and not start < end:
            msg = "a clip ends after it starts"
            raise ValueError(msg)
        return self
