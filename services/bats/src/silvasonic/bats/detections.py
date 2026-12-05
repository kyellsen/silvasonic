"""Build the ``detections`` row of a bat pass.

The one place that knows where a detection's model provenance is stored
(ADR-0046: model, version, SHA-256 of the weights, licence). Today that is
the ``details`` field, under the contract ``BatsDetectionDetails``; once the
``detections`` table has columns for it, only :func:`build_detection` changes.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from silvasonic.bats.model import LABELS, ModelProvenance
from silvasonic.bats.passes import BatPass
from silvasonic.bats.species import ANALYZER, label_species_id
from silvasonic.bats.spectrogram import FRAME_S
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.schemas.bats import BatsDetectionDetails


def pass_bounds_s(bat_pass: BatPass, duration_s: float) -> tuple[float, float]:
    """Return start and end of a pass in seconds from the recording's start."""
    return bat_pass.start_frame * FRAME_S, min(bat_pass.end_frame * FRAME_S, duration_s)


def build_detection(
    *,
    recording_id: uuid.UUID,
    recording_started_at: datetime,
    duration_s: float,
    bat_pass: BatPass,
    provenance: ModelProvenance,
    min_confidence: float,
    clip_path: str | None,
) -> Detection:
    """Build the detection of one pass, with the model's provenance.

    Args:
        recording_id: The recording the pass was found in.
        recording_started_at: Wall-clock time of the recording's first sample.
        duration_s: Length of the recording; the detection ends there at the latest.
        bat_pass: The pass.
        provenance: The model that found it.
        min_confidence: The threshold the pass was found with.
        clip_path: The clip, relative to the worker's workspace, if one was written.

    Returns:
        A new ``Detection``, not yet in a session.
    """
    label = LABELS[bat_pass.label_index]
    start_s, end_s = pass_bounds_s(bat_pass, duration_s)
    details = BatsDetectionDetails(
        model_name=provenance.name,
        model_version=provenance.version,
        model_sha256=provenance.sha256,
        model_licence=provenance.licence,
        min_confidence=min_confidence,
        window_count=bat_pass.window_count,
        mean_confidence=bat_pass.mean_confidence,
    )
    return Detection(
        recording_id=recording_id,
        analyzer=ANALYZER,
        started_at=recording_started_at + timedelta(seconds=start_s),
        ended_at=recording_started_at + timedelta(seconds=end_s),
        label=label,
        species_id=label_species_id(label),
        confidence=bat_pass.confidence,
        details=details.model_dump(),
        clip_path=clip_path,
    )
