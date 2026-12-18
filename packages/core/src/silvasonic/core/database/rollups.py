"""Hourly detection rollups (ADR-0037).

The station keeps detections in full for a limited horizon and its
statistics indefinitely.  The statistics are counters per hour, microphone,
species, model, clock state and confidence band in ``detection_rollups``.  Whoever writes detections
increments them in the same transaction, so a counter and the rows it counted
cannot disagree: :func:`store_detections` is that write path, for every
analyzer.

The hour comes from the detection's own ``started_at`` in UTC, not from the
recording's start or the time of analysis.  A detection without a
``species_id`` has no species to be counted under and is not rolled up.

The model is part of the key because a count is a statement of one model:
two models, or two versions of one, report different classes with different
scores, and their counts must not be added up unseen (ADR-0046).  The model
row names the label set, so a rollup row says which list of classes its
species belongs to.

Two more key columns keep what the counts could not regain once the
detections are gone (decided by Kyell on 2026-12-05, before the v0.9.0
baseline froze):

*   ``clock_synced``: the recording's clock state, so counts of hours whose
    time is uncertain can be left out later.
*   ``confidence_band``: the tenth of the confidence, 0 to 9
    (:func:`confidence_band`), so the counts answer a minimum confidence at
    any tenth exactly.

What a rollup row is keyed by is decided in one place: :class:`RollupKey`
names the key columns and :func:`rollup_key` fills them from a detection.
"""

import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import NamedTuple

from silvasonic.core.database.models.detections import Detection, DetectionRollup
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.types import from_epoch_us, to_epoch_us
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import Insert, insert
from sqlalchemy.ext.asyncio import AsyncSession

HOUR_US = 3_600_000_000


class RollupKey(NamedTuple):
    """The key of one row in ``detection_rollups``.

    The fields are the primary-key columns of the table, in key order.
    """

    hour_started_at: datetime
    microphone_id: uuid.UUID
    species_id: str
    model_id: str
    clock_synced: bool
    confidence_band: int


class RecordingFacts(NamedTuple):
    """What a rollup row takes from the recording a detection belongs to."""

    microphone_id: uuid.UUID
    clock_synced: bool


#: Bands of a tenth each: band b holds a confidence c with b/10 <= c < (b+1)/10,
#: band 9 holds 1.0 as well.
CONFIDENCE_BANDS = 10


def confidence_band(confidence: float) -> int:
    """Return the tenth of ``confidence``, 0 to 9.

    The band is the number of tenths from 0.1 to 0.9 that ``confidence``
    reaches, compared as a query compares it (``confidence >= 0.7``).  So the
    rows of bands 7 to 9 hold exactly the detections such a query finds, also
    for a value whose product with 10 would round across the boundary.  1.0
    falls into band 9; a value outside 0 to 1 into the band at that end.
    """
    return sum(confidence >= tenth / CONFIDENCE_BANDS for tenth in range(1, CONFIDENCE_BANDS))


def hour_bucket(moment: datetime) -> datetime:
    """Return the start of the UTC hour that contains ``moment``.

    A naive datetime is taken as UTC, as the ``UTCDateTime`` column type
    takes it.
    """
    epoch_us = to_epoch_us(moment)
    return from_epoch_us(epoch_us - epoch_us % HOUR_US)


def rollup_key(detection: Detection, recording: RecordingFacts, species_id: str) -> RollupKey:
    """Return the rollup row a detection of ``species_id`` is counted in."""
    return RollupKey(
        hour_started_at=hour_bucket(detection.started_at),
        microphone_id=recording.microphone_id,
        species_id=species_id,
        model_id=detection.model_id,
        clock_synced=recording.clock_synced,
        confidence_band=confidence_band(detection.confidence),
    )


def count_detections(
    detections: Iterable[Detection],
    recordings: Mapping[uuid.UUID, RecordingFacts],
) -> dict[RollupKey, int]:
    """Count detections per rollup key (:class:`RollupKey`).

    Args:
        detections: The detections to count; one without ``species_id`` is
            left out.
        recordings: Microphone and clock state of each recording the
            detections belong to, by recording id.

    Returns:
        The number of detections under each rollup key.

    Raises:
        KeyError: If a detection's recording is missing from ``recordings``.
    """
    counts: Counter[RollupKey] = Counter()
    for detection in detections:
        if detection.species_id is None:
            continue
        key = rollup_key(detection, recordings[detection.recording_id], detection.species_id)
        counts[key] += 1
    return dict(counts)


def rollup_upsert(counts: Mapping[RollupKey, int]) -> Insert:
    """Build the statement that adds ``counts`` to ``detection_rollups``.

    A key without a row gets one; a key with a row has its counter raised
    (``ON CONFLICT … DO UPDATE``).  ``counts`` must not be empty.
    """
    statement = insert(DetectionRollup).values(
        [
            {**dict(zip(RollupKey._fields, key, strict=True)), "detection_count": count}
            for key, count in sorted(counts.items())
        ]
    )
    return statement.on_conflict_do_update(
        index_elements=[getattr(DetectionRollup, name) for name in RollupKey._fields],
        set_={
            "detection_count": DetectionRollup.detection_count + statement.excluded.detection_count
        },
    )


def _align_detections_to_current_recording_start(
    detections: Sequence[Detection],
    rows: Iterable[object],
    recording_started_at: Mapping[uuid.UUID, datetime] | datetime,
) -> bool:
    """Shift detections when a recording's ``started_at`` changed between claim and finish.

    An analyzer claims a recording before running inference and releases the
    write lock while its model runs.  If the Indexer retroactively re-anchors
    that recording in the meantime, ``recordings.started_at`` moves from the
    pre-sync timestamp the analyzer claimed to the corrected UTC start.
    Comparing the claimed base timestamp directly against the live row's
    ``started_at`` shifts incoming detections by the exact delta (positive or
    negative, of any magnitude) with no position heuristic — so seam windows
    starting before the recording are never falsely shifted and small offsets
    inside the segment are never missed.
    """
    by_recording: dict[uuid.UUID, list[Detection]] = {}
    for det in detections:
        by_recording.setdefault(det.recording_id, []).append(det)

    shifted = False
    for row in rows:
        rec_id = getattr(row, "id", None)
        corr_dt = getattr(row, "started_at", None)
        if rec_id is None or corr_dt is None:
            continue
        claimed_dt = (
            recording_started_at
            if isinstance(recording_started_at, datetime)
            else recording_started_at.get(rec_id)
        )
        if claimed_dt is None:
            continue
        shift_us = to_epoch_us(corr_dt) - to_epoch_us(claimed_dt)
        if shift_us == 0:
            continue
        rec_dets = by_recording.get(rec_id)
        if not rec_dets:
            continue
        for det in rec_dets:
            det.started_at = from_epoch_us(to_epoch_us(det.started_at) + shift_us)
            det.ended_at = from_epoch_us(to_epoch_us(det.ended_at) + shift_us)
        shifted = True

    return shifted


async def store_detections(
    session: AsyncSession,
    detections: Sequence[Detection],
    *,
    recording_started_at: Mapping[uuid.UUID, datetime] | datetime | None = None,
) -> None:
    """Insert ``detections`` and count them in the hourly rollups.

    Both happen in the transaction ``session`` has open, and the caller
    commits it: a rollback takes the detections and their counts with it.
    The detections are inserted first, so a detection the database refuses
    never reaches a counter.  When ``recording_started_at`` is given (the
    ``recordings.started_at`` the analyzer claimed before inference), any
    difference against the live row's ``started_at`` is applied to the
    incoming detections before flushing and counting rollups.

    Args:
        session: A session inside its (short) write transaction.
        detections: New ``Detection`` objects, not yet in a session.
        recording_started_at: The ``recordings.started_at`` timestamp(s) the
            caller used when computing ``detections``; pass ``None`` when the
            timestamps are already on the current row's time base.
    """
    if not detections:
        return
    session.add_all(detections)
    await session.flush()

    recording_ids = {detection.recording_id for detection in detections}
    rows = list(
        await session.execute(
            select(
                Recording.id,
                Recording.microphone_id,
                Recording.clock_synced,
                Recording.started_at,
            ).where(Recording.id.in_(recording_ids))
        )
    )
    if recording_started_at is not None and _align_detections_to_current_recording_start(
        detections, rows, recording_started_at
    ):
        await session.flush()

    counts = count_detections(
        detections,
        {row.id: RecordingFacts(row.microphone_id, bool(row.clock_synced)) for row in rows},
    )
    if counts:
        await session.execute(rollup_upsert(counts))
