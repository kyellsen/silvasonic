"""Integration tests: ``PATCH /station``, the station's name, location and time zone.

The write is a merge patch of the ``station`` settings section, conditional
on the ``ETag`` of ``GET /station``, behind the API's write switch.  The
analyzers watch the section's ``revision`` (ADR-0031), so the tests also
check that a change raises it and that an unchanged patch leaves it.
"""

import sqlite3
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
import yaml
from silvasonic.api import station_settings
from silvasonic.api.routes import station as station_route
from silvasonic.core.database import session as database_session
from silvasonic.core.database.models import SettingsSection
from sqlalchemy import select, update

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


async def _patch_raw(http: httpx.AsyncClient, text: str) -> httpx.Response:
    """A body as written, for what ``json.dumps`` will not write (``NaN``)."""
    etag = (await http.get(STATION)).headers["etag"]
    return await http.patch(STATION, content=text, headers={**MERGE_PATCH, "If-Match": etag})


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
            "location": {"latitude": 53.55, "longitude": 9.99},
            "timezone": "Europe/Berlin",
        }
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, body, before.headers["etag"])
        assert response.status_code == 200, response.text
        assert_conforms(contract, response)
        station_view = response.json()
        assert station_view["location"] == {**body["location"], "elevation_m": None}
        assert station_view["timezone"] == "Europe/Berlin"
        assert response.headers["etag"] != before.headers["etag"]
        assert (await writable.get(STATION)).headers["etag"] == response.headers["etag"]
        value, _ = await _stored(station)
        assert (value["latitude"], value["longitude"]) == (53.55, 9.99)
        assert "elevation_m" not in value
        assert _writes(logs) == [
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

    async def test_null_location_removes_it(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """``location: null`` removes both coordinates, and the species filter with them."""
        moved = await _patch(writable, {"location": {"latitude": 3.0, "longitude": 4.0}})
        assert moved.json()["location"] == {"latitude": 3.0, "longitude": 4.0, "elevation_m": None}
        cleared = await _patch(writable, {"location": None})
        assert cleared.json()["location"] is None
        value, _ = await _stored(station)
        assert (value["latitude"], value["longitude"]) == (None, None)

    async def test_station_language_is_accepted(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """The station's own language is no change; another one is refused."""
        _, revision = await _stored(station)
        assert (await _patch(writable, {"language": "en"})).status_code == 200
        assert (await _stored(station))[1] == revision
        response = await _patch(writable, {"language": "de"})
        _assert_problem(response, 422, "validation_failed")
        assert response.json()["errors"][0]["pointer"] == "/language"
        assert response.json()["errors"][0]["code"] == "not_allowed"

    async def test_timezone_null_clears_it(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """A time zone once set can be removed again; local views then use UTC."""
        await _patch(writable, {"timezone": "Europe/Berlin"})
        response = await _patch(writable, {"timezone": None})
        assert response.status_code == 200, response.text
        assert response.json()["timezone"] is None
        assert (await _stored(station))[0]["timezone"] is None

    @pytest.mark.parametrize("zone", ["UTC", "Etc/GMT+1", "America/Argentina/Buenos_Aires"])
    async def test_other_zones(self, writable: httpx.AsyncClient, zone: str) -> None:
        """Any zone of the database, ``Etc`` and three-part names included."""
        response = await _patch(writable, {"timezone": zone})
        assert (response.status_code, response.json()["timezone"]) == (200, zone)

    async def test_name_is_trimmed(self, writable: httpx.AsyncClient, station: Station) -> None:
        """White space at either end goes; the name is stored as composed (NFC) text."""
        response = await _patch(writable, {"name": "  Garten Su\u0308d \t"})
        assert response.json()["name"] == "Garten Süd"
        assert (await _stored(station))[0]["name"] == "Garten Süd"


@pytest.mark.integration
class TestRefused:
    """What the station refuses, before anything is stored."""

    @pytest.mark.parametrize("body", [{"name": "x"}, {"name": ""}], ids=["valid", "invalid"])
    async def test_writes_off(
        self,
        client: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
        body: dict[str, Any],
    ) -> None:
        """403 ``writes_disabled`` before the body is judged; nothing stored."""
        await station.identity()
        before = await _stored(station)
        response = await _patch(client, body)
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

    @pytest.mark.parametrize("header", ["", "  "], ids=["empty", "blank"])
    async def test_empty_if_match(
        self, writable: httpx.AsyncClient, station: Station, header: str
    ) -> None:
        """A header that names no version is no precondition: 428, not 412."""
        before = await _stored(station)
        response = await writable.patch(
            STATION, json={"name": "x"}, headers={**MERGE_PATCH, "If-Match": header}
        )
        _assert_problem(response, 428, "precondition_required")
        assert await _stored(station) == before

    async def test_if_match_forms(self, writable: httpx.AsyncClient) -> None:
        """A list naming the version matches; a weak or unquoted tag does not (strong compare)."""
        current = (await writable.get(STATION)).headers["etag"]
        revision = current.strip('"')
        for refused in (f"W/{current}", revision):
            response = await _patch(writable, {"name": "x"}, refused)
            _assert_problem(response, 412, "precondition_failed")
        response = await _patch(writable, {"name": "x"}, f'"0", {current}')
        assert response.status_code == 200, response.text

    async def test_stale_etag(
        self, writable: httpx.AsyncClient, station: Station, contract: dict[str, Any]
    ) -> None:
        """412 ``precondition_failed`` after another change; the current tag comes along."""
        stale = (await writable.get(STATION)).headers["etag"]
        await _patch(writable, {"name": "first"})
        before = await _stored(station)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, {"name": "second"}, stale)
        _assert_problem(response, 412, "precondition_failed")
        assert _writes(logs) == []
        assert_conforms(contract, response)
        assert response.headers["etag"] == (await writable.get(STATION)).headers["etag"]
        assert await _stored(station) == before

    async def test_any_version(self, writable: httpx.AsyncClient, station: Station) -> None:
        """``If-Match: *`` changes whatever version is stored."""
        assert (await _patch(writable, {"name": "x"}, "*")).status_code == 200
        assert (await _stored(station))[0]["name"] == "x"

    @pytest.mark.parametrize(
        ("body", "pointer", "code"),
        [
            ({}, "", "required"),
            ({"name": ""}, "/name", "too_short"),
            ({"name": "   "}, "/name", "too_short"),
            ({"name": None}, "/name", "invalid"),
            ({"name": 7}, "/name", "invalid_type"),
            ({"name": "Garten\u0000Nord"}, "/name", "invalid_format"),
            ({"name": "Garten\u202eNord"}, "/name", "invalid_format"),
            ({"name": "Garten\u200bNord"}, "/name", "invalid_format"),
            ({"name": "Garten\nNord"}, "/name", "invalid_format"),
            ({"timezone": "Mars/Olympus"}, "/timezone", "unknown_timezone"),
            ({"timezone": "../etc/passwd"}, "/timezone", "unknown_timezone"),
            ({"timezone": 1}, "/timezone", "invalid_type"),
            (
                {"location": {"latitude": True, "longitude": 0}},
                "/location/latitude",
                "invalid_type",
            ),
            (
                {"location": {"latitude": "53.5", "longitude": 0}},
                "/location/latitude",
                "invalid_type",
            ),
            (
                {"location": {"latitude": 0, "longitude": 0, "elevation_m": 312}},
                "/location/elevation_m",
                "invalid",
            ),
            (
                {"location": {"latitude": 0, "longitude": 0, "elevation_m": None}},
                "/location/elevation_m",
                "invalid",
            ),
            (
                {"location": {"latitude": 0, "longitude": 0, "elevation": 312}},
                "/location/elevation",
                "invalid",
            ),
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
            "number-name",
            "nul-in-name",
            "bidi-override-in-name",
            "zero-width-in-name",
            "newline-in-name",
            "unknown-zone",
            "path-as-zone",
            "number-zone",
            "boolean-latitude",
            "string-latitude",
            "elevation-not-writable",
            "null-elevation-not-writable",
            "unknown-key-in-location",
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
        """422 ``validation_failed``, the field named; nothing stored or logged."""
        before = await _stored(station)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, body)
        assert _writes(logs) == []
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        assert (response.json()["errors"][0]["pointer"], response.json()["errors"][0]["code"]) == (
            pointer,
            code,
        )
        assert await _stored(station) == before

    @pytest.mark.parametrize(
        ("text", "pointer"),
        [
            ('{"location": {"latitude": NaN, "longitude": 0}}', "latitude"),
            ('{"location": {"latitude": Infinity, "longitude": 0}}', "latitude"),
            ('{"location": {"latitude": 1e308, "longitude": 0}}', "latitude"),
            ('{"location": {"latitude": 0, "longitude": NaN}}', "longitude"),
            ('{"location": {"latitude": 0, "longitude": -Infinity}}', "longitude"),
            ('{"location": {"latitude": 0, "longitude": 0, "elevation_m": NaN}}', "elevation_m"),
        ],
        ids=[
            "nan-latitude",
            "infinite-latitude",
            "huge-latitude",
            "nan-longitude",
            "infinite-longitude",
            "nan-elevation",
        ],
    )
    async def test_non_finite_numbers(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
        text: str,
        pointer: str,
    ) -> None:
        """``NaN`` and ``Infinity`` (which Python's JSON reader accepts) never reach the row."""
        before = await _stored(station)
        response = await _patch_raw(writable, text)
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        assert response.json()["errors"][0]["pointer"] == f"/location/{pointer}"
        assert await _stored(station) == before

    async def test_database_busy(
        self,
        station: Station,
        status: StaticStatus,
        workspace: Path,
        tmp_path: Path,
        contract: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Another writer holding the database past the busy timeout: 503, nothing logged."""
        monkeypatch.setattr(database_session, "BUSY_TIMEOUT_MS", 200)
        await station.identity()
        app, engines = _app(status, workspace, tmp_path)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
            etag = (await http.get(STATION)).headers["etag"]
            holder = sqlite3.connect(tmp_path / "silvasonic.db", isolation_level=None)
            holder.execute("BEGIN IMMEDIATE")
            try:
                with structlog.testing.capture_logs() as logs:
                    response = await _patch(http, {"name": "x"}, etag)
            finally:
                holder.rollback()
                holder.close()
        for engine in engines:
            await engine.dispose()
        _assert_problem(response, 503, "database_busy")
        assert_conforms(contract, response)
        assert response.headers["retry-after"] == "5"
        assert _writes(logs) == []

    async def test_not_set_up(
        self,
        station: Station,
        status: StaticStatus,
        workspace: Path,
        tmp_path: Path,
        contract: dict[str, Any],
    ) -> None:
        """Before the Controller made the identity: 503 ``station_not_initialized``."""
        app, engines = _app(status, workspace, tmp_path)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
            response = await _patch(http, {"name": "x"}, "*")
        for engine in engines:
            await engine.dispose()
        _assert_problem(response, 503, "station_not_initialized")
        assert_conforms(contract, response)
        assert response.headers["retry-after"] == "5"

    async def test_patch_validates_and_logs_invalid_stored_settings_once(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``PATCH /station`` validates once and logs invalid stored fields once (L-6)."""
        stored, _ = await _stored(station)
        async with station.engine.begin() as connection:
            await connection.execute(
                update(SettingsSection)
                .where(SettingsSection.section == "station")
                .values(value={**stored, "latitude": 999, "longitude": 10.0})
            )

        etag = (await writable.get(STATION)).headers["etag"]

        validate_calls = 0
        real_validate = station_settings.validate_station_update

        def _counting_validate(*args: Any, **kwargs: Any) -> Any:
            nonlocal validate_calls
            validate_calls += 1
            return real_validate(*args, **kwargs)

        monkeypatch.setattr(station_settings, "validate_station_update", _counting_validate)
        monkeypatch.setattr(station_route, "validate_station_update", _counting_validate)

        with structlog.testing.capture_logs() as logs:
            response = await _patch(
                writable,
                {"location": {"latitude": 53.5, "longitude": 10.0}},
                etag,
            )

        assert response.status_code == 200, response.text
        assert validate_calls == 1
        invalid_logs = [
            entry for entry in logs if entry.get("event") == "api.station_settings_invalid"
        ]
        assert len(invalid_logs) == 1
        assert invalid_logs[0]["fields"] == ["latitude"]
