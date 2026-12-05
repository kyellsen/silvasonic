"""Work poller for discovering recordings the archive still has to upload.

A recording is pending while it is neither settled (``uploaded_at``) nor
deleted.  Which of its files go up is decided by
:mod:`silvasonic.processor.modules.archive_selection` (ADR-0040); this
module reads what that decision needs, in one query.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from silvasonic.core.archive import AUDIBLE_MAX_RATE_HZ, BAT_ANALYZER
from silvasonic.core.database.types import from_epoch_us, to_epoch_us
from silvasonic.processor.modules.audit_logger import NEUTRAL_KINDS
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

#: How long a recording held back after ``max_retries`` failures waits for
#: its next attempt.
RETRY_COOLDOWN = timedelta(hours=6)

#: The failure kinds that do not count, as SQL literals.
_NEUTRAL = ", ".join(f"'{kind}'" for kind in NEUTRAL_KINDS)

#: Pending recordings, oldest first.  A failure counts against a recording
#: unless its kind says the target, not the recording, was at fault
#: (``NEUTRAL_KINDS``: unreachable, full, or failing for a streak of them).  A raw
#: ultrasonic file of a microphone opted in to ``release_silent`` waits for
#: the bat analysis and keeps its whole recording back, so that one decision
#: covers both of its files; past the wait it goes up whatever the analysis.
_PENDING_SQL = f"""
    WITH failed AS (
        SELECT recording_id, count(*) AS attempt_count, max(attempted_at) AS last_failed_at
        FROM uploads
        WHERE success = 0
          AND coalesce(CASE WHEN json_valid(error_message)
                            THEN json_extract(error_message, '$.kind') END, '')
              NOT IN ({_NEUTRAL})
        GROUP BY recording_id
    )
    SELECT r.id, r.raw_path, r.raw_size_bytes, r.processed_path, r.sample_rate_hz, r.started_at,
           m.hardware_id, m.profile_slug,
           json_extract(r.analysis_state, '$.{BAT_ANALYZER}.state'),
           json_extract(r.analysis_state, '$.{BAT_ANALYZER}.ultrasonic_activity'),
           json_extract(r.analysis_state, '$.{BAT_ANALYZER}.detection_count'),
           (SELECT group_concat(DISTINCT u.stream) FROM uploads u
            WHERE u.recording_id = r.id AND u.success = 1 AND u.stream IS NOT NULL)
    FROM recordings r
    JOIN microphones m ON m.id = r.microphone_id
    LEFT JOIN failed f ON f.recording_id = r.id
    WHERE r.uploaded_at IS NULL
      AND r.deleted_at IS NULL
      AND (f.attempt_count IS NULL
           OR f.attempt_count < :max_retries
           OR f.last_failed_at <= :retry_after)
      AND NOT (
          :wait_for_bats
          AND m.hardware_id IN (SELECT value FROM json_each(:release_silent))
          AND r.sample_rate_hz > {AUDIBLE_MAX_RATE_HZ}
          AND coalesce(json_extract(r.analysis_state, '$.{BAT_ANALYZER}.state'), 'running')
              = 'running'
          AND r.started_at > :wait_cutoff
      )
    ORDER BY r.started_at ASC, r.id ASC
    LIMIT :batch_size
"""


@dataclass
class PendingRecording:
    """A recording whose archive decision or upload is still open."""

    recording_id: uuid.UUID
    raw_path: Path
    processed_path: Path | None
    #: Native sample rate of the microphone (the raw file's rate).
    sample_rate_hz: int
    started_at: datetime
    hardware_id: str
    profile_slug: str | None
    #: State of the bat analyzer's ``analysis_state`` entry, ``None`` if absent.
    bat_state: str | None = None
    #: The bat worker's activity trigger fired; ``None`` if the entry lacks it.
    bat_activity: bool | None = None
    #: Detections the bat worker's model found; ``None`` if the entry lacks it.
    bat_detection_count: int | None = None
    #: Streams already uploaded successfully.
    uploaded_streams: set[str] = field(default_factory=set)
    #: The Indexer had registered the raw file (``raw_size_bytes > 0``) when
    #: the row was read; a row registered with its processed file alone has not.
    raw_indexed: bool = True
    station_name: str = ""


async def find_pending_uploads(
    session: AsyncSession,
    recordings_dir: Path,
    batch_size: int = 50,
    max_retries: int = 3,
    retry_cooldown: timedelta = RETRY_COOLDOWN,
    now: datetime | None = None,
    *,
    wait_for_bats: bool = False,
    analysis_wait: timedelta = timedelta(hours=24),
    release_silent: Sequence[str] = (),
) -> list[PendingRecording]:
    """Find recordings neither settled nor deleted, oldest first.

    A recording that failed ``max_retries`` times is held back, so a file
    the remote refuses does not block every batch.  Only failures at the
    recording count: an attempt that never reached the remote (``"kind":
    "connection"`` in its ``error_message``) says nothing about it.  A held
    back recording gets another attempt once ``retry_cooldown`` has passed
    since its last counted failure; failing again holds it back again.

    Args:
        session: Active database session.
        recordings_dir: Root of the Recorder workspace.  Prepended to the
            relative paths of the recording.
        batch_size: Max number of recordings to return.
        max_retries: Counted failures after which a recording is held back.
        retry_cooldown: How long a held back recording waits for its next attempt.
        now: The current time (tests).
        wait_for_bats: Leave out an ultrasonic recording of a microphone in
            ``release_silent`` the bat analyzer has not finished, while it is
            younger than ``analysis_wait``.
        analysis_wait: How long such a recording waits.
        release_silent: Hardware IDs of the microphones opted in to leave
            silent raw ultrasonic files out (ADR-0040 §2.2).

    Returns:
        The pending recordings with what the archive decision needs.
    """
    now = now if now is not None else datetime.now(UTC)
    result = await session.execute(
        text(_PENDING_SQL),
        {
            "max_retries": max_retries,
            "retry_after": to_epoch_us(now - retry_cooldown),
            "wait_for_bats": wait_for_bats,
            "wait_cutoff": to_epoch_us(now - analysis_wait),
            "release_silent": json.dumps(list(release_silent)),
            "batch_size": batch_size,
        },
    )
    pending = []
    for row in result.all():
        (
            rec_id,
            raw_path,
            raw_size_bytes,
            processed_path,
            sample_rate_hz,
            started_at,
            hardware_id,
            profile_slug,
            bat_state,
            bat_activity,
            bat_detection_count,
            uploaded_streams,
        ) = row
        pending.append(
            PendingRecording(
                recording_id=uuid.UUID(str(rec_id)),
                raw_path=recordings_dir / raw_path,
                processed_path=recordings_dir / processed_path if processed_path else None,
                sample_rate_hz=int(sample_rate_hz),
                started_at=from_epoch_us(int(started_at)),
                hardware_id=hardware_id,
                profile_slug=profile_slug,
                bat_state=bat_state,
                bat_activity=None if bat_activity is None else bool(bat_activity),
                bat_detection_count=None
                if bat_detection_count is None
                else int(bat_detection_count),
                uploaded_streams=set(uploaded_streams.split(",")) if uploaded_streams else set(),
                raw_indexed=bool(raw_size_bytes),
            )
        )
    return pending


async def archived_bytes(session: AsyncSession, start: datetime, end: datetime) -> int:
    """FLAC bytes uploaded successfully from ``start`` up to ``end`` (ADR-0040 §2.4)."""
    result = await session.execute(
        text(
            "SELECT coalesce(sum(size_bytes), 0) FROM uploads "
            "WHERE success = 1 AND attempted_at >= :start AND attempted_at < :end"
        ),
        {"start": to_epoch_us(start), "end": to_epoch_us(end)},
    )
    return int(result.scalar_one())
