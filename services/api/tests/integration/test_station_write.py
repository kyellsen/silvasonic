"""Integration tests: ``PATCH /station``, the station's name, location and time zone.

The write is a merge patch of the ``station`` settings section, conditional
on the ``ETag`` of ``GET /station``, behind the API's write switch.  The
analyzers watch the section's ``revision`` (ADR-0031), so the tests also
check that a change raises it and that an unchanged patch leaves it.
"""

from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
import yaml
from silvasonic.core.database.models import SettingsSection
from sqlalchemy import select

from ._factories import StaticStatus, Station
from .test_contract import CONTRACT_FILE, assert_conforms
from .test_module_writes import _app

STATION = "/api/v1/station"
MERGE_PATCH = {"Content-Type": "application/merge-patch+json"}


@pytest.fixture(scope="module")
def contract() -> dict[str, Any]:
    """The contract document."""
    loaded: dict[str, Any] = yaml.safe_load(CONTRACT_FILE.read_text(encoding="utf-8"))
    return loaded


@pytest.fixture
async def writable(
    station: Station, status: StaticStatus, workspace: Path, tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    """The API with writes on, on a station with an identity and no location."""
    await station.identity()
    app, engines = _app(status, workspace, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
        yield http
    for engine in engines:
        await engine.dispose()


async def _stored(station: Station) -> tuple[dict[str, Any], int]:
    async with station.engine.connect() as connection:
        row = (
            await connection.execute(
                select(SettingsSection.value, SettingsSection.revision).where(
                    SettingsSection.section == "station"
                )
            )
        ).one()
    return dict(row.value), row.revision


async def _patch(http: httpx.AsyncClient, body: Any, etag: str | None = None) -> httpx.Response:
    headers = dict(MERGE_PATCH)
    if etag is None:
        etag = (await http.get(STATION)).headers["etag"]
    if etag:
        headers["If-Match"] = etag
    return await http.patch(STATION, json=body, headers=headers)


def _writes(logs: Sequence[Mapping[str, Any]]) -> list[tuple[str, Any, Any]]:
    return [
        (entry["field"], entry["old"], entry["new"])
        for entry in logs
        if entry.get("event") == "api.write"
    ]


def _assert_problem(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == code


@pytest.mark.integration
class TestUpdateStation:
    """Name, location and time zone: stored, versioned, audited, answered."""

    async def test_set_location_and_timezone(
        self, writable: httpx.AsyncClient, station: Station, contract: dict[str, Any]
    ) -> None:
        """The answer is the station after the change, with a new ETag."""
        before = await writable.get(STATION)
        body = {
            "location": {"latitude": 53.55, "longitude": 9.99, "elevation_m": 12.0},
            "timezone": "Europe/Berlin",
        }
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, body, before.headers["etag"])
        assert response.status_code == 200, response.text
        assert_conforms(contract, response)
        station_view = response.json()
        assert station_view["location"] == body["location"]
        assert station_view["timezone"] == "Europe/Berlin"
        assert response.headers["etag"] != before.headers["etag"]
        assert (await writable.get(STATION)).headers["etag"] == response.headers["etag"]
        value, _ = await _stored(station)
        assert (value["latitude"], value["longitude"], value["elevation_m"]) == (53.55, 9.99, 12.0)
        assert _writes(logs) == [
            ("elevation_m", None, 12.0),
            ("latitude", None, 53.55),
            ("longitude", None, 9.99),
            ("timezone", None, "Europe/Berlin"),
        ]

    async def test_change_raises_the_revision_the_analyzers_watch(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """BirdNET reloads the section when its revision moves (ADR-0031); a no-op leaves it."""
        _, revision = await _stored(station)
        await _patch(writable, {"location": {"latitude": 53.55, "longitude": 9.99}})
        _, changed = await _stored(station)
        assert changed > revision
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, {"location": {"latitude": 53.55, "longitude": 9.99}})
        assert response.status_code == 200
        assert (await _stored(station))[1] == changed
        assert _writes(logs) == []

    async def test_rename_keeps_everything_else(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """A merge patch: fields left out stay as they are, the id included."""
        before, _ = await _stored(station)
        response = await _patch(writable, {"name": "Garten Süd"})
        assert response.json()["name"] == "Garten Süd"
        after, _ = await _stored(station)
        assert after == {**before, "name": "Garten Süd"}

    async def test_absent_elevation_is_kept_null_location_clears_all(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """An object without ``elevation_m`` keeps it; ``location: null`` removes the location."""
        await _patch(writable, {"location": {"latitude": 1.0, "longitude": 2.0, "elevation_m": 5}})
        moved = await _patch(writable, {"location": {"latitude": 3.0, "longitude": 4.0}})
        assert moved.json()["location"] == {"latitude": 3.0, "longitude": 4.0, "elevation_m": 5.0}
        cleared = await _patch(writable, {"location": None})
        assert cleared.json()["location"] is None
        value, _ = await _stored(station)
        assert value["latitude"] is None and value["elevation_m"] is None

    async def test_station_language_is_accepted(self, writable: httpx.AsyncClient) -> None:
        """The station's own language is no change; another one is refused."""
        assert (await _patch(writable, {"language": "en"})).status_code == 200
        response = await _patch(writable, {"language": "de"})
        _assert_problem(response, 422, "validation_failed")
        assert response.json()["errors"][0]["pointer"] == "/language"
        assert response.json()["errors"][0]["code"] == "not_allowed"


@pytest.mark.integration
class TestRefused:
    """What the station refuses, before anything is stored."""

    async def test_writes_off(
        self,
        client: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
    ) -> None:
        """403 ``writes_disabled``, nothing stored."""
        await station.identity()
        before = await _stored(station)
        response = await _patch(client, {"name": "x"})
        _assert_problem(response, 403, "writes_disabled")
        assert_conforms(contract, response)
        assert await _stored(station) == before

    async def test_without_if_match(
        self, writable: httpx.AsyncClient, contract: dict[str, Any]
    ) -> None:
        """428 ``precondition_required``."""
        response = await _patch(writable, {"name": "x"}, etag="")
        _assert_problem(response, 428, "precondition_required")
        assert_conforms(contract, response)

    async def test_stale_etag(
        self, writable: httpx.AsyncClient, station: Station, contract: dict[str, Any]
    ) -> None:
        """412 ``precondition_failed`` after another change; the current tag comes along."""
        stale = (await writable.get(STATION)).headers["etag"]
        await _patch(writable, {"name": "first"})
        before = await _stored(station)
        response = await _patch(writable, {"name": "second"}, stale)
        _assert_problem(response, 412, "precondition_failed")
        assert_conforms(contract, response)
        assert response.headers["etag"] == (await writable.get(STATION)).headers["etag"]
        assert await _stored(station) == before

    async def test_any_version(self, writable: httpx.AsyncClient) -> None:
        """``If-Match: *`` changes whatever version is stored."""
        assert (await _patch(writable, {"name": "x"}, "*")).status_code == 200

    @pytest.mark.parametrize(
        ("body", "pointer", "code"),
        [
            ({}, "/", "required"),
            ({"name": ""}, "/name", "too_short"),
            ({"name": "   "}, "/name", "invalid_format"),
            ({"name": None}, "/name", "invalid"),
            ({"timezone": "Mars/Olympus"}, "/timezone", "unknown_timezone"),
            ({"timezone": "../etc/passwd"}, "/timezone", "unknown_timezone"),
            ({"timezone": None}, "/timezone", "invalid"),
            ({"location": {"latitude": 91, "longitude": 0}}, "/location/latitude", "out_of_range"),
            (
                {"location": {"latitude": 0, "longitude": -181}},
                "/location/longitude",
                "out_of_range",
            ),
            ({"location": {"latitude": 0}}, "/location/longitude", "required"),
            ({"altitude": 3}, "/altitude", "invalid"),
        ],
        ids=[
            "empty",
            "empty-name",
            "blank-name",
            "null-name",
            "unknown-zone",
            "path-as-zone",
            "null-zone",
            "latitude",
            "longitude",
            "half-location",
            "unknown-field",
        ],
    )
    async def test_invalid_body(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
        body: dict[str, Any],
        pointer: str,
        code: str,
    ) -> None:
        """422 ``validation_failed``, the field named; nothing stored."""
        before = await _stored(station)
        response = await _patch(writable, body)
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        assert (response.json()["errors"][0]["pointer"], response.json()["errors"][0]["code"]) == (
            pointer,
            code,
        )
        assert await _stored(station) == before

    async def test_not_set_up(
        self, station: Station, status: StaticStatus, workspace: Path, tmp_path: Path
    ) -> None:
        """Before the Controller made the identity: 503 ``station_not_initialized``."""
        app, engines = _app(status, workspace, tmp_path)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
            response = await _patch(http, {"name": "x"}, "*")
        for engine in engines:
            await engine.dispose()
        _assert_problem(response, 503, "station_not_initialized")
