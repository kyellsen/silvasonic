"""Accepting a station's report (``POST /reports``, ADR-0047 §2.1 to §2.3).

One report does four things, in one transaction: it binds its token to the
station on first use, replaces the station's last report, appends one row
of numbers to the history and brings the daily counts up to date.
"""

import math
from datetime import datetime, timedelta
from typing import Any

from silvasonic.api.problems import ApiError
from silvasonic.core.schemas.fleet import StationReport
from silvasonic.fleet import models
from silvasonic.fleet.judgement import report_state, status_value
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

#: Largest body of a report the server reads.
MAX_REPORT_BYTES = 256 * 1024

#: Shortest time between two reports of one token.
MIN_REPORT_INTERVAL = timedelta(seconds=10)


def _as_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _as_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _as_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def timezone_of(document: dict[str, Any]) -> str:
    """The time zone whose days a station counts in, as a stored report names it."""
    for part in ("detection_timeline", "station"):
        value = document.get(part)
        if isinstance(value, dict) and isinstance(value.get("timezone"), str):
            return str(value["timezone"])
    return "UTC"


def sample_of(
    report: StationReport, *, received_at: datetime, state: str, clock_offset_s: float
) -> models.Sample:
    """The row of numbers the server keeps of ``report``."""
    storage = report.storage
    return models.Sample(
        station_id=report.station.id,
        id=report.id,
        received_at=received_at,
        sent_at=report.sent_at,
        state=state,
        clock_offset_s=clock_offset_s,
        dropped_count=report.dropped_count,
        recording_count=_as_int(status_value(report, "recording", "recording_count")),
        expected_count=_as_int(status_value(report, "recording", "expected_count")),
        clock_synced=_as_bool(status_value(report, "clock", "synced")),
        uptime_s=_as_int(status_value(report, "uptime_s")),
        used_percent=storage.used_percent if storage is not None else None,
        days_until_cleanup=storage.days_until_cleanup if storage is not None else None,
        upload_state=_as_str(status_value(report, "sync", "state")),
        upload_pending_count=_as_int(status_value(report, "sync", "pending_count")),
        software_version=report.station.software.version,
    )


async def _store_daily_counts(session: AsyncSession, report: StationReport) -> None:
    """Write the days of the report's timeline; a day reported again is corrected."""
    timeline = report.detection_timeline
    if timeline is None or timeline.bucket != "day" or not timeline.items:
        return
    statement = insert(models.DailyCount).values(
        [
            {
                "station_id": report.station.id,
                "day_start": item.start,
                "detection_count": item.detection_count,
                "species_count": item.species_count,
            }
            for item in timeline.items
        ]
    )
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[models.DailyCount.station_id, models.DailyCount.day_start],
            set_={
                "detection_count": statement.excluded.detection_count,
                "species_count": statement.excluded.species_count,
            },
        )
    )


async def accept_report(
    session: AsyncSession,
    token: models.Token,
    report: StationReport,
    document: dict[str, Any],
    *,
    now: datetime,
    stalled_after: timedelta,
) -> bool:
    """Store one report of the station ``token`` speaks for.

    Args:
        session: A write session; the caller commits.
        token: The token the report arrived with.
        report: The validated report.
        document: The report as received, which is what is kept.
        now: The server's clock at arrival.
        stalled_after: The period after which a microphone counts as stalled.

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
    replay = await session.execute(
        select(models.Sample.id).where(
            models.Sample.station_id == station_id, models.Sample.id == report.id
        )
    )
    if replay.first() is not None:
        return False
    # A negative age is a wall clock stepped back since the last report, not a
    # station that reports too fast: refusing it would refuse every report
    # for as long as the step.
    if (
        token.last_used_at is not None
        and timedelta(0) <= now - token.last_used_at < MIN_REPORT_INTERVAL
    ):
        wait_s = (MIN_REPORT_INTERVAL - (now - token.last_used_at)).total_seconds()
        raise ApiError(
            429,
            "rate_limited",
            "One report in ten seconds is the most a station may send.",
            headers={"Retry-After": str(max(1, math.ceil(wait_s)))},
        )

    clock_offset_s = (now - report.sent_at).total_seconds()
    state = report_state(report, clock_offset_s=clock_offset_s, stalled_after=stalled_after)
    if station is None:
        station = models.Station(id=station_id, first_report_at=now)
        session.add(station)
    station.name = report.station.name
    station.last_report_at = now
    station.last_sent_at = report.sent_at
    station.clock_offset_s = clock_offset_s
    station.report_state = state
    station.report = document
    # The station row must exist before the rows that refer to it.
    await session.flush()

    token.station_id = station_id
    token.last_used_at = now
    session.add(sample_of(report, received_at=now, state=state, clock_offset_s=clock_offset_s))
    await _store_daily_counts(session, report)
    return True
