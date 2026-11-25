"""Hourly detection rollups (ADR-0037).

The station keeps detections in full for a limited horizon and its
statistics indefinitely.  The statistics are counters per hour, microphone
and species in ``detection_rollups``.  Whoever writes detections increments
them in the same transaction, so a counter and the rows it counted cannot
disagree: :func:`store_detections` is that write path, for every analyzer.

The hour comes from the detection's own ``started_at`` in UTC, not from the
recording's start or the time of analysis.  A detection without a
``species_id`` has no species to be counted under and is not rolled up.
"""

import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime

from silvasonic.core.database.models.detections import Detection, DetectionRollup
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.types import from_epoch_us, to_epoch_us
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import Insert, insert
from sqlalchemy.ext.asyncio import AsyncSession

HOUR_US = 3_600_000_000

# Hour (UTC), microphone, species: the key of one row in ``detection_rollups``.
type RollupKey = tuple[datetime, uuid.UUID, str]


def hour_bucket(moment: datetime) -> datetime:
    """Return the start of the UTC hour that contains ``moment``.

    A naive datetime is taken as UTC, as the ``UTCDateTime`` column type
    takes it.
    """
    epoch_us = to_epoch_us(moment)
    return from_epoch_us(epoch_us - epoch_us % HOUR_US)


def count_detections(
    detections: Iterable[Detection],
    microphone_ids: Mapping[uuid.UUID, uuid.UUID],
) -> dict[RollupKey, int]:
    """Count detections per hour, microphone and species.

    Args:
        detections: The detections to count; one without ``species_id`` is
            left out.
        microphone_ids: The microphone of each recording the detections
            belong to, by recording id.

    Returns:
        The number of detections under each rollup key.

    Raises:
        KeyError: If a detection's recording is missing from ``microphone_ids``.
    """
    counts: Counter[RollupKey] = Counter()
    for detection in detections:
        if detection.species_id is None:
            continue
        key = (
            hour_bucket(detection.started_at),
            microphone_ids[detection.recording_id],
            detection.species_id,
        )
        counts[key] += 1
    return dict(counts)


def rollup_upsert(counts: Mapping[RollupKey, int]) -> Insert:
    """Build the statement that adds ``counts`` to ``detection_rollups``.

    A key without a row gets one; a key with a row has its counter raised
    (``ON CONFLICT … DO UPDATE``).  ``counts`` must not be empty.
    """
    statement = insert(DetectionRollup).values(
        [
            {
                "hour_started_at": hour,
                "microphone_id": microphone_id,
                "species_id": species_id,
                "detection_count": count,
            }
            for (hour, microphone_id, species_id), count in sorted(counts.items())
        ]
    )
    return statement.on_conflict_do_update(
        index_elements=[
            DetectionRollup.hour_started_at,
            DetectionRollup.microphone_id,
            DetectionRollup.species_id,
        ],
        set_={
            "detection_count": DetectionRollup.detection_count + statement.excluded.detection_count
        },
    )


async def store_detections(session: AsyncSession, detections: Sequence[Detection]) -> None:
    """Insert ``detections`` and count them in the hourly rollups.

    Both happen in the transaction ``session`` has open, and the caller
    commits it: a rollback takes the detections and their counts with it.
    The detections are inserted first, so a detection the database refuses
    never reaches a counter.

    Args:
        session: A session inside its (short) write transaction.
        detections: New ``Detection`` objects, not yet in a session.
    """
    if not detections:
        return
    session.add_all(detections)
    await session.flush()

    recording_ids = {detection.recording_id for detection in detections}
    rows = await session.execute(
        select(Recording.id, Recording.microphone_id).where(Recording.id.in_(recording_ids))
    )
    counts = count_detections(detections, {row.id: row.microphone_id for row in rows})
    if counts:
        await session.execute(rollup_upsert(counts))
