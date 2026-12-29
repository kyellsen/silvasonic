"""Accepting a station's report (``POST /reports``, ADR-0047 §2.1 to §2.3).

One report does four things, in one transaction: it binds its token to the
station on first use, replaces the station's last report, appends one row
of numbers to the history and brings the daily counts up to date.
"""

import math
import unicodedata
from datetime import UTC, datetime, time, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from silvasonic.apikit.problems import ApiError
from silvasonic.core.schemas.api import TimelineBucket, TimelineCategoryCount
from silvasonic.core.schemas.fleet import TIMELINE_DAYS, StationReport
from silvasonic.core.schemas.species import SPECIES_CATEGORY_ORDER, record_type_of
from silvasonic.fleet import models
from silvasonic.fleet.judgement import report_state
from silvasonic.fleet.lifecycle import DUPLICATE_FLIP_WINDOW, Lifecycle
from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

#: Bounds on station-supplied per-day category items at report intake (R4, D5).
MAX_CATEGORY_NAME_CHARS = 64
MAX_CATEGORIES_PER_DAY = 32
MAX_CATEGORY_COUNT = 1_000_000_000
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf"})

#: Shortest time between two reports of one token.
MIN_REPORT_INTERVAL = timedelta(seconds=10)

#: How far a day of the timeline may lie from the server's clock, before and after.
TIMELINE_BEFORE = timedelta(days=TIMELINE_DAYS + 1)
TIMELINE_AFTER = timedelta(days=1)


def timezone_of(document: dict[str, Any] | None) -> str:
    """The time zone whose days a station counts in, as a stored report names it."""
    if document is None:
        return "UTC"
    for part in ("detection_timeline", "station"):
        value = document.get(part)
        if isinstance(value, dict) and isinstance(value.get("timezone"), str):
            return str(value["timezone"])
    return "UTC"


def sample_of(
    report: StationReport, *, received_at: datetime, state: str, clock_offset_s: float
) -> models.Sample:
    """The row of numbers the server keeps of ``report``."""
    storage, status = report.storage, report.status
    return models.Sample(
        station_id=report.station.id,
        id=report.id,
        received_at=received_at,
        sent_at=report.sent_at,
        state=state,
        clock_offset_s=clock_offset_s,
        dropped_count=report.dropped_count,
        recording_count=status.recording.recording_count if status is not None else None,
        expected_count=status.recording.expected_count if status is not None else None,
        clock_synced=status.clock.synced if status is not None else None,
        uptime_s=status.uptime_s if status is not None else None,
        used_percent=storage.used_percent if storage is not None else None,
        days_until_cleanup=storage.days_until_cleanup if storage is not None else None,
        upload_state=status.sync.state if status is not None else None,
        upload_pending_count=status.sync.pending_count if status is not None else None,
        software_version=report.station.software.version,
    )


def days_to_store(report: StationReport, *, now: datetime) -> list[TimelineBucket]:
    """The days of the report's timeline the server keeps (review P3).

    A day is kept when it starts at midnight in the timeline's zone and
    lies near the server's clock: from :data:`TIMELINE_BEFORE` before it to
    :data:`TIMELINE_AFTER` after, which holds the eight days a station
    sends with room for its clock.  At most that many days are kept, the
    newest.  Without the limits one token could add a row for every
    instant it names, and daily counts are kept without end.  A station
    whose clock is days off loses its days, not its report.
    """
    timeline = report.detection_timeline
    if timeline is None or timeline.bucket != "day":
        return []
    try:
        zone: tzinfo = ZoneInfo(timeline.timezone)
    except ZoneInfoNotFoundError, ValueError, OSError:
        # Midnight in the offset of each start would let every day have many.
        zone = UTC
    # One row per start: a day named twice would make the upsert touch a row twice.
    by_start = {
        item.start: item
        for item in timeline.items
        if now - TIMELINE_BEFORE <= item.start <= now + TIMELINE_AFTER
        and _midnight(item.start, zone)
    }
    days = sorted(by_start.values(), key=lambda item: item.start)
    return days[-(TIMELINE_BEFORE + TIMELINE_AFTER).days :]


def _midnight(start: datetime, zone: tzinfo) -> bool:
    return start.astimezone(zone).time() == time(0)


def _valid_category_name(name: str) -> str | None:
    """Return why a category name violates intake bounds, or ``None`` if valid."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return "category_encoding"
    if not name or len(name) > MAX_CATEGORY_NAME_CHARS or name != name.strip():
        return "category_name"
    if any(unicodedata.category(ch) in _HIDDEN_CATEGORIES for ch in name):
        return "category_name"
    return None


def _sanitize_day_categories(
    items: list[TimelineCategoryCount],
) -> tuple[list[TimelineCategoryCount], list[str]]:
    """Keep bounded, distinct, non-negative category entries for one day; drop offenders.

    The record type of a category this server knows is its own, not the
    reported one, so no report files human voices among the animals.
    """
    kept: list[TimelineCategoryCount] = []
    seen: set[str] = set()
    reasons: list[str] = []
    for entry in items:
        if (name_err := _valid_category_name(entry.category)) is not None:
            reasons.append(name_err)
            continue
        if (
            isinstance(entry.detection_count, bool)
            or isinstance(entry.species_count, bool)
            or not 0 <= entry.detection_count <= MAX_CATEGORY_COUNT
            or not 0 <= entry.species_count <= MAX_CATEGORY_COUNT
        ):
            reasons.append("category_count")
            continue
        if entry.category in seen:
            reasons.append("duplicate_category")
            continue
        if len(kept) >= MAX_CATEGORIES_PER_DAY:
            reasons.append("too_many_categories")
            continue
        seen.add(entry.category)
        if entry.category in SPECIES_CATEGORY_ORDER:
            entry = entry.model_copy(update={"record_type": record_type_of(entry.category)})
        kept.append(entry)
    return kept, reasons


async def _store_daily_counts(
    session: AsyncSession, report: StationReport, *, now: datetime
) -> list[str]:
    """Write the kept days of the report's timeline; return dropped category reasons."""
    days = days_to_store(report, now=now)
    if not days:
        return []
    daily_rows: list[dict[str, Any]] = []
    category_rows: list[dict[str, Any]] = []
    dropped_reasons: list[str] = []
    for item in days:
        if item.categories is None:
            has_categories = False
        else:
            kept, reasons = _sanitize_day_categories(item.categories)
            dropped_reasons.extend(reasons)
            if item.categories and not kept:
                # Every entry was hostile/dropped: keep totals without emitting an empty list.
                has_categories = False
            else:
                has_categories = True
                for entry in kept:
                    category_rows.append(
                        {
                            "station_id": report.station.id,
                            "day_start": item.start,
                            "category": entry.category,
                            "record_type": entry.record_type,
                            "detection_count": entry.detection_count,
                            "species_count": entry.species_count,
                        }
                    )
        daily_rows.append(
            {
                "station_id": report.station.id,
                "day_start": item.start,
                "detection_count": item.detection_count,
                "species_count": item.species_count,
                "has_categories": has_categories,
            }
        )

    statement = insert(models.DailyCount).values(daily_rows)
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[models.DailyCount.station_id, models.DailyCount.day_start],
            set_={
                "detection_count": statement.excluded.detection_count,
                "species_count": statement.excluded.species_count,
                "has_categories": statement.excluded.has_categories,
            },
        )
    )
    await session.execute(
        delete(models.DailyCategoryCount).where(
            models.DailyCategoryCount.station_id == report.station.id,
            models.DailyCategoryCount.day_start.in_([item.start for item in days]),
        )
    )
    if category_rows:
        await session.execute(insert(models.DailyCategoryCount).values(category_rows))
    return dropped_reasons


def too_soon(last_used_at: datetime | None, now: datetime) -> ApiError | None:
    """The ``429`` for a token that reported less than ``MIN_REPORT_INTERVAL`` ago.

    A negative age is a wall clock stepped back since the last report, not a
    station that reports too fast: refusing it would refuse every report for
    as long as the step.

    Returns:
        ``None`` if the token may report now.
    """
    if last_used_at is None or not timedelta(0) <= now - last_used_at < MIN_REPORT_INTERVAL:
        return None
    return rate_limited((MIN_REPORT_INTERVAL - (now - last_used_at)).total_seconds())


def rate_limited(wait_s: float) -> ApiError:
    """The ``429`` of the ten seconds, with the seconds left as ``Retry-After``."""
    return ApiError(
        429,
        "rate_limited",
        "One report in ten seconds is the most a station may send.",
        headers={"Retry-After": str(max(1, math.ceil(wait_s)))},
    )


def _update_board_serial(station: models.Station, serial: str | None, *, now: datetime) -> None:
    """Track reported board serials and note flips on the station row (ADR-0057 §2.3).

    A report without a serial changes nothing.  A report bringing back the
    serial before the last within :data:`DUPLICATE_FLIP_WINDOW` of that change
    is a flip and updates ``duplicate_seen_at``.  Intake writes the station
    row only; alerting judges ``station.duplicate`` from these columns.
    """
    if serial is None:
        return
    cleaned = serial.strip()
    if not cleaned:
        return
    if station.board_serial is None:
        station.board_serial = cleaned
        return
    if cleaned == station.board_serial:
        return
    if (
        station.previous_board_serial == cleaned
        and station.board_serial_changed_at is not None
        and timedelta(0) <= now - station.board_serial_changed_at <= DUPLICATE_FLIP_WINDOW
    ):
        station.duplicate_seen_at = now
    station.previous_board_serial = station.board_serial
    station.board_serial = cleaned
    station.board_serial_changed_at = now


async def accept_report(
    session: AsyncSession,
    token: models.Token,
    report: StationReport,
    document: dict[str, Any],
    *,
    now: datetime,
    stalled_after: timedelta,
    dropped_category_reasons: list[str] | None = None,
) -> bool:
    """Store one report of the station ``token`` speaks for.

    Args:
        session: A write session; the caller commits.
        token: The token the report arrived with.
        report: The validated report.
        document: The report as received, which is what is kept.
        now: The server's clock at arrival.
        stalled_after: The period after which a microphone counts as stalled.
        dropped_category_reasons: Optional list extended with one reason per
            dropped daily category entry when the caller tracks drop rates.

    Returns:
        ``False`` if this report was accepted before, in which case nothing
        changed.

    Raises:
        ApiError: 409 ``station_mismatch`` if the token belongs to another
            station, or is unbound and the station is known; 429
            ``rate_limited`` if the token reported less than
            ``MIN_REPORT_INTERVAL`` ago.
    """
    station_id = report.station.id
    if token.station_id is not None and token.station_id != station_id:
        raise ApiError(
            409,
            "station_mismatch",
            "This token is bound to another station; a station needs a token of its own.",
        )
    station = await session.get(models.Station, station_id)
    if token.station_id is None and station is not None:
        # An unbound token that leaked before its use must not take over a
        # station that reports with a token of its own (review finding 6).
        raise ApiError(
            409,
            "station_mismatch",
            "This station is known to the server; a token for it is created with its id.",
        )
    if station is not None and station.lifecycle == Lifecycle.RETIRED.value:
        raise ApiError(
            409,
            "station_retired",
            "This station is retired and no longer accepts reports.",
        )
    replay = await session.execute(
        select(models.Sample.id).where(
            models.Sample.station_id == station_id, models.Sample.id == report.id
        )
    )
    if replay.first() is not None:
        return False
    if (refusal := too_soon(token.last_used_at, now)) is not None:
        raise refusal

    clock_offset_s = (now - report.sent_at).total_seconds()
    state = report_state(report, clock_offset_s=clock_offset_s, stalled_after=stalled_after)
    is_new_station = station is None
    if is_new_station:
        station = models.Station(
            id=station_id,
            first_report_at=now,
            lifecycle=Lifecycle.REPORTING.value,
        )
        session.add(station)
    assert station is not None
    if station.first_report_at is None:
        station.first_report_at = now
    if station.lifecycle == Lifecycle.DELIVERED.value:
        station.lifecycle = Lifecycle.REPORTING.value
        if station.reporting_since is None:
            station.reporting_since = now
    station.name = report.station.name
    station.last_report_at = now
    station.last_sent_at = report.sent_at
    station.clock_offset_s = clock_offset_s
    station.report_state = state
    station.report = document
    _update_board_serial(station, report.station.hardware.serial_number, now=now)
    if is_new_station:
        # The station row must exist before the rows that refer to it.
        await session.flush()

    token.station_id = station_id
    token.last_used_at = now
    session.add(sample_of(report, received_at=now, state=state, clock_offset_s=clock_offset_s))
    category_drops = await _store_daily_counts(session, report, now=now)
    if dropped_category_reasons is not None and category_drops:
        dropped_category_reasons.extend(category_drops)
    return True
