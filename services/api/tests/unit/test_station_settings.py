"""Unit tests: the stored ``station`` section as the API reads it, and its time zone."""

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from silvasonic.api.routes.sync import station_window_zone
from silvasonic.api.station_settings import settings_of, station_timezone
from silvasonic.core.schemas.settings import StationSettings
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs


@pytest.mark.unit
class TestSettingsOf:
    """Core's ``valid_section``: a refused value costs its field alone."""

    def test_a_refused_field_keeps_the_others(self) -> None:
        """A latitude beyond 90° reads as unset; identity, longitude and zone stay."""
        station_id = uuid.uuid4()
        stored = {
            "id": str(station_id),
            "name": "Garten Nord",
            "latitude": 123.0,
            "longitude": 9.99,
            "timezone": "Europe/Berlin",
        }
        with capture_logs() as logs:
            settings = settings_of(stored)
        assert settings.id == station_id
        assert settings.name == "Garten Nord"
        assert settings.latitude is None
        assert settings.longitude == 9.99
        assert settings.timezone == "Europe/Berlin"
        (entry,) = [log for log in logs if log["event"] == "api.station_settings_invalid"]
        assert entry["fields"] == ["latitude"]
        assert "123" not in repr(entry)  # names, never the stored value

    def test_a_row_that_is_no_mapping_reads_as_the_defaults(self) -> None:
        """A stored list is the defaults, not a 500."""
        with capture_logs():
            assert settings_of(["not", "a", "section"]) == StationSettings()

    def test_a_valid_row_is_read_as_stored(self) -> None:
        """Nothing refused: nothing logged."""
        with capture_logs() as logs:
            settings = settings_of({"name": "Garten Süd", "latitude": 53.5, "longitude": 10.0})
        assert (settings.name, settings.latitude, settings.longitude) == ("Garten Süd", 53.5, 10.0)
        assert not [log for log in logs if log["event"] == "api.station_settings_invalid"]


def session_with(station: Any) -> AsyncSession:
    """A session whose ``station`` row holds ``station``; ``None`` is no row."""

    async def get(_model: object, _key: str) -> object:
        return None if station is None else SimpleNamespace(value=station)

    return cast(AsyncSession, SimpleNamespace(get=get))


@pytest.mark.unit
class TestStationTimezone:
    """One zone for local days and hours and for the upload window."""

    @pytest.mark.parametrize(
        ("stored", "expected", "logged"),
        [
            ({"timezone": "Europe/Berlin"}, "Europe/Berlin", False),
            ({"timezone": None}, "UTC", False),
            (None, "UTC", False),
            ({"timezone": "Mars/Olympus"}, "UTC", True),
            ({"timezone": "Europe"}, "UTC", True),  # a directory of the zone database
            ({"timezone": "../etc/passwd"}, "UTC", True),
        ],
    )
    async def test_both_routes_resolve_alike(
        self, stored: Any, expected: str, logged: bool
    ) -> None:
        """A name core's ``station_zone`` cannot load is UTC for statistics and window alike."""
        with capture_logs() as logs:
            name = await station_timezone(session_with(stored))
            zone = await station_window_zone(session_with(stored))
        assert name == expected
        assert str(zone) == expected  # ZoneInfo("UTC") and timezone.utc alike
        unknown = [log for log in logs if log["event"] == "api.station_timezone_unknown"]
        assert bool(unknown) is logged
