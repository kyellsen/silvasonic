"""Build the ``detections`` row of a bat pass.

A detection names the model that found it by ``detections.model_id``, the
row of ``analysis_models`` the worker registers at start (ADR-0046: model,
version, SHA-256 of the weights, licence). ``details`` holds what the pass
was found with, under the contract ``BatsDetectionDetails``.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from silvasonic.bats.model import LABELS
from silvasonic.bats.passes import BatPass
from silvasonic.bats.species import ANALYZER, label_species_id
from silvasonic.bats.spectrogram import FRAME_S, WINDOW_FRAMES
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.schemas.bats import BatsDetectionDetails


def pass_bounds_s(bat_pass: BatPass, duration_s: float) -> tuple[float, float]:
    """Return start and end of a pass in seconds from the recording's start."""
    return bat_pass.start_frame * FRAME_S, min(bat_pass.end_frame * FRAME_S, duration_s)


def clip_bounds_s(bat_pass: BatPass, duration_s: float, padding_s: float) -> tuple[float, float]:
    """Return the span of a pass's clip: its strongest window, padded, within the recording.

    A clip is the evidence to check a detection by eye, and one window holds
    what the model scored highest. The whole pass would make the clip as long
    as the recording whenever a bat hunts through a segment, once per species.
    """
    start_s = bat_pass.peak_frame * FRAME_S
    end_s = min((bat_pass.peak_frame + WINDOW_FRAMES) * FRAME_S, duration_s)
    return max(0.0, start_s - padding_s), min(duration_s, end_s + padding_s)


def build_detection(
    *,
    recording_id: uuid.UUID,
    recording_started_at: datetime,
    duration_s: float,
    bat_pass: BatPass,
    model_id: str,
    min_confidence: float,
    clip_path: str | None,
    clip_span_s: tuple[float, float] | None,
) -> Detection:
    """Build the detection of one pass, naming the model that found it.

    Args:
        recording_id: The recording the pass was found in.
        recording_started_at: Wall-clock time of the recording's first sample.
        duration_s: Length of the recording; the detection ends there at the latest.
        bat_pass: The pass.
        model_id: The ``analysis_models.id`` of the model that found it.
        min_confidence: The threshold the pass was found with.
        clip_path: The clip, relative to the worker's workspace, if one was written.
        clip_span_s: Where that clip lies in the recording, in seconds from its
            start (:func:`clip_bounds_s`); ``None`` without a clip.

    Returns:
        A new ``Detection``, not yet in a session.
    """
    label = LABELS[bat_pass.label_index]
    start_s, end_s = pass_bounds_s(bat_pass, duration_s)
    details = BatsDetectionDetails(
        min_confidence=min_confidence,
        window_count=bat_pass.window_count,
        mean_confidence=bat_pass.mean_confidence,
        clip_start_s=None if clip_span_s is None else round(clip_span_s[0], 6),
        clip_end_s=None if clip_span_s is None else round(clip_span_s[1], 6),
    )
    return Detection(
        recording_id=recording_id,
        analyzer=ANALYZER,
        model_id=model_id,
        started_at=recording_started_at + timedelta(seconds=start_s),
        ended_at=recording_started_at + timedelta(seconds=end_s),
        label=label,
        species_id=label_species_id(label),
        confidence=bat_pass.confidence,
        details=details.model_dump(),
        clip_path=clip_path,
    )
