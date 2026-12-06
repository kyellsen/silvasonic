"""What a station archives, and its archive budget (ADR-0040).

Every stream of every microphone goes to the upload target.  A microphone
the owner opts in (``ArchiveSettings.release_silent``) leaves out its raw
ultrasonic files the bat worker judged silent.  The budget only reports and
warns; it never holds anything back.  The rules live here so that the Upload
Worker, which applies them, and the Station API, which reports them, read
them the same way: the upload window and its time zone too.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas.settings import ArchiveSettings, TimeWindow
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

#: Highest native sample rate of a microphone that is not ultrasonic.
AUDIBLE_MAX_RATE_HZ = 48_000

#: ``modules`` id and ``analysis_state`` key of the bat analyzer.
BAT_ANALYZER = "bats"

#: Key of the activity trigger's result in the bat analyzer's
#: ``analysis_state`` entry (agreed with the bat worker).
ACTIVITY_KEY = "ultrasonic_activity"

#: The stream a file belongs to (ADR-0011).
Stream = Literal["raw", "processed"]


class BudgetPhase(StrEnum):
    """Where the station stands in its budget period."""

    #: No budget is set.
    NONE = "none"
    #: Before ``budget_start``.
    NOT_STARTED = "not_started"
    #: Inside the period, within the pace.
    RUNNING = "running"
    #: Inside the period, more used than the pace allows: it will run out early.
    AHEAD_OF_PACE = "ahead_of_pace"
    #: The whole budget is used.
    EXHAUSTED = "exhausted"
    #: After ``budget_end``.
    ENDED = "ended"


#: Phases the station warns about while a target is set (ADR-0040 §2.4).
WARNING_PHASES = frozenset({BudgetPhase.AHEAD_OF_PACE, BudgetPhase.EXHAUSTED, BudgetPhase.ENDED})


@dataclass(frozen=True)
class BudgetState:
    """The archive's budget at one moment."""

    phase: BudgetPhase
    budget_bytes: int | None
    used_bytes: int
    #: Bytes the pace allows by now; ``None`` without a budget or outside the period.
    allowance_bytes: int | None
    #: The day the budget runs out at the rate so far; ``None`` when it lasts
    #: the period, nothing went up yet, or it is used or outside the period.
    exhausted_on: date | None = None


def period_bounds(archive: ArchiveSettings) -> tuple[datetime, datetime] | None:
    """The budget period as UTC instants: midnight of the first day to midnight after the last."""
    if archive.budget_start is None or archive.budget_end is None:
        return None
    start = datetime.combine(archive.budget_start, time.min, tzinfo=UTC)
    end = datetime.combine(archive.budget_end + timedelta(days=1), time.min, tzinfo=UTC)
    return start, end


def allowance(archive: ArchiveSettings, now: datetime) -> int | None:
    """Bytes the pace allows by ``now``; ``None`` without a budget or outside the period.

    ``budget_bytes * (days since budget_start + 1) / days of the period``,
    never more than the budget.  The extra day lets the first day start.
    """
    bounds = period_bounds(archive)
    if archive.budget_bytes is None or bounds is None:
        return None
    start, end = bounds
    if not start <= now < end:
        return None
    period_days = (end - start) / timedelta(days=1)
    elapsed_days = (now - start) / timedelta(days=1)
    share = min(1.0, (elapsed_days + 1.0) / period_days)
    return int(archive.budget_bytes * share)


def budget_state(archive: ArchiveSettings, used_bytes: int, now: datetime) -> BudgetState:
    """Where the budget stands, given the bytes uploaded since ``budget_start``."""
    bounds = period_bounds(archive)
    if archive.budget_bytes is None or bounds is None:
        return BudgetState(BudgetPhase.NONE, None, used_bytes, None)
    start, end = bounds
    if now < start:
        return BudgetState(BudgetPhase.NOT_STARTED, archive.budget_bytes, used_bytes, None)
    if now >= end:
        return BudgetState(BudgetPhase.ENDED, archive.budget_bytes, used_bytes, None)
    allowed = allowance(archive, now)
    if used_bytes >= archive.budget_bytes:
        return BudgetState(BudgetPhase.EXHAUSTED, archive.budget_bytes, used_bytes, allowed)
    phase = (
        BudgetPhase.AHEAD_OF_PACE
        if allowed is not None and used_bytes > allowed
        else BudgetPhase.RUNNING
    )
    exhausted_on = _exhausted_on(archive.budget_bytes, used_bytes, start, end, now)
    return BudgetState(phase, archive.budget_bytes, used_bytes, allowed, exhausted_on)


def _exhausted_on(
    budget_bytes: int, used_bytes: int, start: datetime, end: datetime, now: datetime
) -> date | None:
    """The day ``used_bytes`` reaches ``budget_bytes`` at the average rate since ``start``."""
    elapsed = now - start
    if used_bytes <= 0 or elapsed <= timedelta(0):
        return None
    remaining = elapsed * ((budget_bytes - used_bytes) / used_bytes)
    day = now + remaining
    return day.date() if day < end else None


async def archived_bytes(session: AsyncSession, start: datetime, end: datetime) -> int:
    """FLAC bytes uploaded successfully from ``start`` up to ``end`` (ADR-0040 §2.4).

    What the budget counts as used: the Upload Worker paces itself by it, the
    Station API reports it.
    """
    result = await session.execute(
        text(
            "SELECT coalesce(sum(size_bytes), 0) FROM uploads "
            "WHERE success = 1 AND attempted_at >= :start AND attempted_at < :end"
        ),
        {"start": to_epoch_us(start), "end": to_epoch_us(end)},
    )
    return int(result.scalar_one())


def _minutes(hh_mm: str) -> int:
    """Convert ``"HH:MM"`` to minutes since midnight."""
    hours, minutes = hh_mm.split(":")
    return int(hours) * 60 + int(minutes)


def station_zone(name: str | None) -> tuple[tzinfo, str | None]:
    """The station's time zone for the upload window, and why it is UTC instead.

    Returns:
        ``(zone, problem)``: the zone named in ``station.timezone``, or UTC
        with ``"no_timezone"`` when none is set and ``"unknown_timezone"``
        when the name cannot be loaded.  The window never stops for it.
    """
    if not name:
        return UTC, "no_timezone"
    try:
        return ZoneInfo(name), None
    except ZoneInfoNotFoundError, ValueError, OSError:
        return UTC, "unknown_timezone"


def within_window(window: TimeWindow | None, zone: tzinfo, now: datetime) -> bool:
    """Whether the station's wall clock at ``now`` is within the upload window.

    The window is ``HH:MM`` on the wall clock of ``zone``, the station's
    time zone (the contract's ``TimeWindow``).  ``None`` means continuous
    upload.  A window whose ``start`` is later than its ``end`` crosses
    midnight (e.g. 22:00 to 06:00).  ``start == end`` is an empty window.

    On the day the clocks go forward, the part of the window inside the
    skipped hour does not happen; on the day they go back, the part inside
    the repeated hour is open twice.

    Args:
        window: The ``sync.window`` setting.
        zone: The station's time zone.
        now: The moment to judge.
    """
    if window is None:
        return True

    local = now.astimezone(zone)
    current = local.hour * 60 + local.minute
    start = _minutes(window.start)
    end = _minutes(window.end)
    if start <= end:
        return start <= current < end
    # Overnight window (e.g., 22:00 to 06:00)
    return current >= start or current < end
