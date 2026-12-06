"""Unit tests: the upload window on the station's wall clock (``silvasonic.core.archive``).

The Upload Worker and the Station API both judge the window with these rules.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from silvasonic.core.archive import station_zone, within_window
from silvasonic.core.schemas.settings import TimeWindow

BERLIN = ZoneInfo("Europe/Berlin")


@pytest.mark.unit
def test_within_window() -> None:
    """A window crossing midnight (22:00-06:00), here in UTC."""
    window = TimeWindow(start="22:00", end="06:00")
    assert within_window(window, UTC, datetime(2024, 1, 1, 23, tzinfo=UTC)) is True
    assert within_window(window, UTC, datetime(2024, 1, 1, 12, tzinfo=UTC)) is False
    assert within_window(window, UTC, datetime(2024, 1, 1, 3, tzinfo=UTC)) is True


@pytest.mark.unit
def test_window_has_minute_resolution() -> None:
    """Window bounds are HH:MM; start is inclusive, end exclusive."""
    window = TimeWindow(start="08:30", end="17:45")
    cases = [((8, 29), False), ((8, 30), True), ((17, 44), True), ((17, 45), False)]
    for (hour, minute), inside in cases:
        now = datetime(2024, 1, 1, hour, minute, tzinfo=UTC)
        assert within_window(window, UTC, now) is inside


@pytest.mark.unit
def test_null_window_always_active() -> None:
    """No window means always active."""
    assert within_window(None, UTC, datetime(2024, 1, 1, tzinfo=UTC)) is True


@pytest.mark.unit
def test_window_is_the_station_wall_clock() -> None:
    """22:00-06:00 in Berlin opens at 21:00 UTC in winter and 20:00 UTC in summer."""
    window = TimeWindow(start="22:00", end="06:00")
    assert within_window(window, BERLIN, datetime(2026, 1, 15, 20, 59, tzinfo=UTC)) is False
    assert within_window(window, BERLIN, datetime(2026, 1, 15, 21, 0, tzinfo=UTC)) is True
    assert within_window(window, BERLIN, datetime(2026, 1, 16, 4, 59, tzinfo=UTC)) is True
    assert within_window(window, BERLIN, datetime(2026, 1, 16, 5, 0, tzinfo=UTC)) is False
    assert within_window(window, BERLIN, datetime(2026, 7, 15, 20, 0, tzinfo=UTC)) is True
    assert within_window(window, BERLIN, datetime(2026, 7, 16, 4, 0, tzinfo=UTC)) is False


@pytest.mark.unit
def test_window_over_midnight_on_the_days_the_clocks_change() -> None:
    """22:00-06:00 lasts seven hours the night the clocks go forward, nine when they go back."""
    window = TimeWindow(start="22:00", end="06:00")

    def open_minutes(night_start: datetime) -> int:
        return sum(
            within_window(window, BERLIN, night_start + timedelta(minutes=step))
            for step in range(16 * 60)
        )

    # Berlin: 2026-03-29 02:00 CET → 03:00 CEST; 2026-10-25 03:00 CEST → 02:00 CET.
    assert open_minutes(datetime(2026, 3, 28, 17, tzinfo=UTC)) == 7 * 60
    assert open_minutes(datetime(2026, 10, 24, 17, tzinfo=UTC)) == 9 * 60
    assert open_minutes(datetime(2026, 1, 10, 17, tzinfo=UTC)) == 8 * 60


@pytest.mark.unit
def test_window_in_the_skipped_hour_does_not_happen() -> None:
    """02:00-02:30 does not exist on the wall clock the night the clocks go forward."""
    window = TimeWindow(start="02:00", end="02:30")
    night = datetime(2026, 3, 28, 23, tzinfo=UTC)  # 00:00 CET
    opened = [
        within_window(window, BERLIN, night + timedelta(minutes=step)) for step in range(6 * 60)
    ]
    assert not any(opened)


@pytest.mark.unit
def test_window_in_the_repeated_hour_opens_twice() -> None:
    """02:00-02:30 comes round twice the night the clocks go back."""
    window = TimeWindow(start="02:00", end="02:30")
    first = datetime(2026, 10, 25, 0, 0, tzinfo=UTC)  # 02:00 CEST
    second = datetime(2026, 10, 25, 1, 0, tzinfo=UTC)  # 02:00 CET
    for moment in (first, second):
        assert within_window(window, BERLIN, moment) is True
        assert within_window(window, BERLIN, moment + timedelta(minutes=29)) is True
        assert within_window(window, BERLIN, moment + timedelta(minutes=30)) is False


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "problem"),
    [
        (None, "no_timezone"),
        ("", "no_timezone"),
        ("Mars/Olympus_Mons", "unknown_timezone"),
        ("../etc/passwd", "unknown_timezone"),
        ("Europe/", "unknown_timezone"),
    ],
)
def test_without_a_loadable_zone_the_window_is_utc(name: str | None, problem: str) -> None:
    """A missing or unknown time zone never stops the upload: the window is read in UTC."""
    assert station_zone(name) == (UTC, problem)


@pytest.mark.unit
def test_a_loadable_zone_is_used() -> None:
    """The name in ``station.timezone`` is the window's zone."""
    assert station_zone("Europe/Berlin") == (BERLIN, None)
