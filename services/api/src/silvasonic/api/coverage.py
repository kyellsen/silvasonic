"""Recording coverage: how much of each hour or day a microphone recorded.

The Recorder writes contiguous segments, so a well-running microphone has a
few long *islands* of recordings, separated by the gaps the coverage exists
to show.  SQLite finds the islands with window functions (a segment that
starts more than :data:`GAP_TOLERANCE` after the previous one ended begins a
new island), so the database returns a handful of rows instead of one per
segment; Python then spreads the islands over the buckets.

Definitions, per microphone and bucket:

*   ``recorded_s`` — seconds covered by recordings, whether or not retention
    has deleted their audio since: what was recorded.
*   ``expected_s`` — seconds the microphone was enrolled and switched on,
    connected or not and the station running or not: a station that was off
    is a gap.  It begins no earlier than enrollment and ends at unenrollment
    or switch-off, as far as the database records them.  The station keeps no
    history of either, so this assumes the *current* state held since the
    microphone was first seen: an enrolled and enabled microphone is expected
    from ``first_seen_at`` on, any other one never.
*   ``gap_count`` — stretches of the expected time without recordings
    longer than :data:`GAP_TOLERANCE`, counted in every bucket they touch.

Segment start times have a resolution of one second, hence the tolerance.
The window and its number of buckets are settled before the islands are
read: with ``from`` without the database, without it from the first
recording and first sight.  A request beyond :data:`MAX_BUCKETS` is
refused before the islands are read.
The newest :data:`LIVE_LAG` is not judged: its segment is still being
written and indexed.  A bucket in which a microphone was neither expected
nor recorded is left out.
"""

from __future__ import annotations

import bisect
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from silvasonic.core.database.models import Microphone, Recording
from silvasonic.core.database.types import from_epoch_us, to_epoch_us
from silvasonic.core.schemas import api as v1
from sqlalchemy import ColumnElement, Integer, case, cast, func, or_, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import UnaryExpression

#: A pause between two segments longer than this is a gap.
GAP_TOLERANCE = timedelta(seconds=2)

#: The newest stretch that is not judged yet (segment in progress, indexing).
LIVE_LAG = timedelta(minutes=2)

#: A segment longer than this may start before ``from`` unnoticed.
MAX_SEGMENT = timedelta(hours=1)

#: The most buckets one request may ask for: a leap year of hours.
MAX_BUCKETS = 366 * 24

_US = 1_000_000
_TOLERANCE_US = int(GAP_TOLERANCE.total_seconds() * _US)


def _without_index(column: ColumnElement[Any]) -> ColumnElement[Any]:
    """``+column``: the same value, but SQLite will not use an index on it.

    How SQLite lets a query choose between ``ix_recordings_started_at`` and
    ``ix_recordings_microphone_id``; SQLAlchemy renders no ``INDEXED BY``.

    Only while the schema has no ``(microphone_id, started_at)`` index.
    Migration 0002 adds ``ix_recordings_microphone_id_started_at``; this
    helper and its uses must go with it, or that index is not used (a
    microphone's first recording turns from a seek into a walk).
    """
    return UnaryExpression(column, operator=operators.custom_op("+"), type_=column.type)


@dataclass(frozen=True)
class Island:
    """Recordings of one microphone without a gap between them (epoch µs)."""

    start_us: int
    end_us: int
    recorded_us: int

    @property
    def density(self) -> float:
        """Share of the island's span covered by audio, at most 1."""
        span = self.end_us - self.start_us
        return min(self.recorded_us / span, 1.0) if span > 0 else 1.0


def bucket_starts(
    start: datetime, end: datetime, bucket: str, zone: ZoneInfo, *, limit: int | None = None
) -> list[datetime]:
    """The starts (UTC) of the local hours or days that overlap ``[start, end)``.

    With ``limit`` it stops after ``limit + 1`` starts: enough to tell a
    window that is too long, without counting all of it.
    """
    starts: list[datetime] = []
    current = floor_to_bucket(start, bucket, zone)
    while current < end and (limit is None or len(starts) <= limit):
        starts.append(current)
        current = next_bucket(current, bucket, zone)
    return starts


def floor_to_bucket(moment: datetime, bucket: str, zone: ZoneInfo) -> datetime:
    """The start (UTC) of the local hour or day that holds ``moment``."""
    local = moment.astimezone(zone)
    if bucket == "hour":
        return local.replace(minute=0, second=0, microsecond=0).astimezone(UTC)
    return datetime.combine(local.date(), time(0), tzinfo=zone).astimezone(UTC)


def next_bucket(start: datetime, bucket: str, zone: ZoneInfo) -> datetime:
    """The start (UTC) of the bucket after the one that starts at ``start``."""
    if bucket == "hour":
        return floor_to_bucket(start + timedelta(hours=1), bucket, zone)
    day = start.astimezone(zone).date() + timedelta(days=1)
    return datetime.combine(day, time(0), tzinfo=zone).astimezone(UTC)


def _overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> int:
    return max(0, min(a_end, b_end) - max(a_start, b_start))


def gaps_of(islands: Sequence[Island], start_us: int, end_us: int) -> list[tuple[int, int]]:
    """Stretches of ``[start_us, end_us)`` no island covers, longer than the tolerance."""
    gaps: list[tuple[int, int]] = []
    cursor = start_us
    for island in islands:
        if island.end_us <= cursor:
            continue
        if island.start_us >= end_us:
            break
        if island.start_us - cursor > _TOLERANCE_US:
            gaps.append((cursor, island.start_us))
        cursor = max(cursor, island.end_us)
    if end_us - cursor > _TOLERANCE_US:
        gaps.append((cursor, end_us))
    return gaps


def spread(
    islands: Sequence[Island],
    expected: tuple[int, int] | None,
    buckets: Sequence[tuple[int, int]],
) -> list[tuple[float, float, int]]:
    """``(recorded_s, expected_s, gap_count)`` per bucket for one microphone.

    Args:
        islands: The microphone's islands, ordered by start.
        expected: When the microphone should have recorded, clipped to the
            judged window; ``None`` if never.
        buckets: ``(start_us, end_us)`` of each bucket, clipped to the window.
    """
    starts = [island.start_us for island in islands]
    gaps = gaps_of(islands, *expected) if expected is not None else []
    gap_ends = [end for _, end in gaps]
    result: list[tuple[float, float, int]] = []
    for b_start, b_end in buckets:
        recorded = 0.0
        # Islands are disjoint and ordered: those that end after the bucket
        # starts and start before it ends.
        first = max(bisect.bisect_right(starts, b_start) - 1, 0)
        for island in islands[first:]:
            if island.start_us >= b_end:
                break
            recorded += _overlap(island.start_us, island.end_us, b_start, b_end) * island.density
        expected_us = _overlap(*expected, b_start, b_end) if expected is not None else 0
        gap_count = 0
        for gap_start, _ in gaps[bisect.bisect_right(gap_ends, b_start) :]:
            if gap_start >= b_end:
                break
            gap_count += 1
        result.append((recorded / _US, expected_us / _US, gap_count))
    return result


async def islands_by_microphone(
    session: AsyncSession,
    start_us: int,
    end_us: int,
    microphones: Sequence[uuid.UUID],
) -> dict[uuid.UUID, list[Island]]:
    """The islands of recordings that may reach into ``[start_us, end_us)``."""
    started = type_coerce(Recording.started_at, Integer())
    ended = started + cast(Recording.duration_s * _US, Integer())
    conditions = [
        started < end_us,
        started >= start_us - int(MAX_SEGMENT.total_seconds() * _US),
    ]
    if microphones:
        # Walk the window's start times: on ix_recordings_microphone_id SQLite
        # would read every recording of those microphones.  This reads every
        # microphone's recordings in the window.  See _without_index (0002).
        conditions.append(_without_index(Recording.microphone_id.expression).in_(microphones))
    ordering = (started, Recording.id)
    window = select(
        Recording.microphone_id.label("microphone_id"),
        started.label("start_us"),
        ended.label("end_us"),
        func.lag(ended)
        .over(partition_by=Recording.microphone_id, order_by=ordering)
        .label("previous_end_us"),
        Recording.id.label("id"),
    ).where(*conditions)
    ordered = window.subquery("ordered")
    new_island = case(
        (
            or_(
                ordered.c.previous_end_us.is_(None),
                ordered.c.start_us - ordered.c.previous_end_us > _TOLERANCE_US,
            ),
            1,
        ),
        else_=0,
    )
    numbered = select(
        ordered.c.microphone_id,
        ordered.c.start_us,
        ordered.c.end_us,
        func.sum(new_island)
        .over(
            partition_by=ordered.c.microphone_id,
            order_by=(ordered.c.start_us, ordered.c.id),
            rows=(None, 0),
        )
        .label("island"),
    ).subquery("numbered")
    rows = await session.execute(
        select(
            numbered.c.microphone_id,
            func.min(numbered.c.start_us),
            func.max(numbered.c.end_us),
            func.sum(numbered.c.end_us - numbered.c.start_us),
        )
        .group_by(numbered.c.microphone_id, numbered.c.island)
        .order_by(numbered.c.microphone_id, func.min(numbered.c.start_us))
    )
    result: dict[uuid.UUID, list[Island]] = {}
    for microphone_id, first, last, recorded in rows:
        islands = result.setdefault(microphone_id, [])
        island = Island(int(first), int(last), int(recorded))
        if islands and island.start_us < islands[-1].end_us:
            # Overlapping segments (a clock that jumped back): merge.
            previous = islands.pop()
            island = Island(
                previous.start_us,
                max(previous.end_us, island.end_us),
                previous.recorded_us + island.recorded_us,
            )
        islands.append(island)
    return result


async def first_recorded(
    session: AsyncSession, end_us: int, microphones: Sequence[uuid.UUID]
) -> int | None:
    """The first recording before ``end_us`` (epoch µs) of any microphone in ``microphones``.

    One step down ``ix_recordings_started_at`` without a filter.  With one,
    the index is walked from the oldest recording until one of the
    microphones turns up: every older recording of the others is read.
    """
    started = type_coerce(Recording.started_at, Integer())
    query = select(started).where(started < end_us).order_by(started).limit(1)
    if microphones:
        # See _without_index: with 0002, one min(started_at) seek per microphone.
        query = query.where(_without_index(Recording.microphone_id.expression).in_(microphones))
    first = (await session.execute(query)).scalar_one_or_none()
    return int(first) if first is not None else None


async def recorded_before(session: AsyncSession, microphone_id: uuid.UUID, moment_us: int) -> bool:
    """Whether the microphone has a recording that started before ``moment_us``.

    Walks the microphone's entries of ``ix_recordings_microphone_id``, which
    are in insertion order, roughly the order of time: one with a recording
    before ``moment_us`` answers at its first entries.  One without reads
    all of its entries, i.e. every recording it made since ``moment_us``.
    With 0002's ``ix_recordings_microphone_id_started_at`` it is one seek.
    """
    started = type_coerce(Recording.started_at, Integer())
    query = (
        select(Recording.id)
        .where(Recording.microphone_id == microphone_id, started < moment_us)
        .limit(1)
    )
    return (await session.execute(query)).first() is not None


def expected_since(microphone: Microphone, first_recorded_us: int | None) -> int | None:
    """When the microphone became expected (epoch µs), or ``None`` if it is not.

    See the module docstring: its current enrollment and switch are taken to
    have held since it was first seen (or first recorded, if earlier).
    """
    if not microphone.enabled or microphone.enrollment_state != "enrolled":
        return None
    candidates = [to_epoch_us(microphone.first_seen_at)] if microphone.first_seen_at else []
    if first_recorded_us is not None:
        candidates.append(first_recorded_us)
    return min(candidates) if candidates else None


async def recording_coverage(
    session: AsyncSession,
    *,
    bucket: str,
    start: datetime | None,
    end: datetime | None,
    zone: ZoneInfo,
    microphone_ids: Sequence[uuid.UUID],
    now: datetime,
) -> list[v1.CoverageBucket] | None:
    """The coverage items, or ``None`` if the request spans more than :data:`MAX_BUCKETS`."""
    judged_end = min(end, now - LIVE_LAG) if end is not None else now - LIVE_LAG
    end_us = to_epoch_us(judged_end)
    start_us = to_epoch_us(start) if start is not None else None
    # Without ``from`` the window starts by the first recording: none is older.
    derived = start_us is None
    starts: list[datetime] = []
    if start_us is not None:
        # The window is known: count its buckets before reading anything.
        if start_us >= end_us:
            return []
        starts = bucket_starts(from_epoch_us(start_us), judged_end, bucket, zone, limit=MAX_BUCKETS)
        if len(starts) > MAX_BUCKETS:
            return None

    query = select(Microphone).order_by(Microphone.id)
    if microphone_ids:
        query = query.where(Microphone.id.in_(microphone_ids))
    microphones = list((await session.execute(query)).scalars())
    if start_us is None:
        # From the first sight of an expected microphone or the first recording.
        firsts = [since for mic in microphones if (since := expected_since(mic, None)) is not None]
        if (first := await first_recorded(session, end_us, microphone_ids)) is not None:
            firsts.append(first)
        if not firsts or min(firsts) >= end_us:
            return []
        start_us = min(firsts)
        starts = bucket_starts(from_epoch_us(start_us), judged_end, bucket, zone, limit=MAX_BUCKETS)
        if len(starts) > MAX_BUCKETS:
            return None

    islands = await islands_by_microphone(session, start_us, end_us, microphone_ids)
    expected: dict[uuid.UUID, int | None] = {}
    for mic in microphones:
        since = expected_since(mic, islands[mic.id][0].start_us if mic.id in islands else None)
        if (
            since is not None
            and since > start_us
            and not derived
            and await recorded_before(session, mic.id, start_us)
        ):
            # Recorded before the window, so expected from its start on.
            since = start_us
        expected[mic.id] = since
    included = [mic for mic in microphones if expected[mic.id] is not None or mic.id in islands]

    # Each bucket clipped to the judged window.
    bounds = [
        (
            max(to_epoch_us(b_start), start_us),
            min(to_epoch_us(next_bucket(b_start, bucket, zone)), end_us),
        )
        for b_start in starts
    ]

    items: list[v1.CoverageBucket] = []
    for mic in included:
        since = expected[mic.id]
        window = (max(since, start_us), end_us) if since is not None and since < end_us else None
        mic_islands = [
            island
            for island in islands.get(mic.id, ())
            if island.end_us > start_us and island.start_us < end_us
        ]
        for bucket_start, (recorded_s, expected_s, gap_count) in zip(
            starts, spread(mic_islands, window, bounds), strict=True
        ):
            if recorded_s == 0 and expected_s == 0:
                continue
            items.append(
                v1.CoverageBucket(
                    start=bucket_start,
                    microphone_id=mic.id,
                    recorded_s=round(recorded_s, 3),
                    expected_s=round(expected_s, 3),
                    gap_count=gap_count,
                )
            )
    items.sort(key=lambda item: (item.start, str(item.microphone_id)))
    return items
