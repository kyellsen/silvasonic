"""Integration tests: GET /info, /health, /station and the request ID."""

import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest

from ._factories import Station

PROBLEM = "application/problem+json"


@pytest.mark.integration
class TestInfoAndHealth:
    """Discovery and liveness."""

    async def test_info_on_an_empty_database(self, client: httpx.AsyncClient) -> None:
        """A fresh station speaks the contract version and has no modules yet."""
        response = await client.get("/api/v1/info")
        assert response.status_code == 200
        body = response.json()
        assert body["api_version"] == "1.0.0-draft.1"
        assert body["setup_required"] is False
        assert body["auth_methods"] == []
        assert body["capabilities"] == []

    async def test_info_lists_the_modules(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Every module row is a capability, switched on or not."""
        await station.modules(birdnet=True, cloud_sync=False)
        response = await client.get("/api/v1/info")
        assert response.json()["capabilities"] == ["birdnet", "cloud_sync"]

    async def test_health(self, client: httpx.AsyncClient) -> None:
        """The API answers while it runs."""
        response = await client.get("/api/v1/health")
        assert (response.status_code, response.json()) == (200, {"status": "ok"})

    async def test_unknown_path_under_the_api(self, client: httpx.AsyncClient) -> None:
        """An operation the contract reserves but this step lacks is a 404 problem."""
        response = await client.get("/api/v1/events")
        assert response.status_code == 404
        assert response.headers["content-type"] == PROBLEM

    async def test_write_method_is_not_allowed(self, client: httpx.AsyncClient) -> None:
        """A method the contract has no operation for on a known path is 405."""
        response = await client.put("/api/v1/station", json={"name": "x"})
        assert response.status_code == 405
        assert response.json()["code"] == "method_not_allowed"


@pytest.mark.integration
class TestRequestId:
    """Every response carries ``X-Request-Id``."""

    async def test_supplied_id_is_returned(self, client: httpx.AsyncClient) -> None:
        """A client's own request ID comes back unchanged."""
        response = await client.get("/api/v1/health", headers={"X-Request-Id": "dashboard-42"})
        assert response.headers["x-request-id"] == "dashboard-42"

    async def test_id_is_generated_and_in_problems(self, client: httpx.AsyncClient) -> None:
        """Without one the API makes one, and a problem document quotes it."""
        response = await client.get("/api/v1/recordings", params={"limit": 0})
        assert response.status_code == 422
        assert uuid.UUID(response.headers["x-request-id"]).version == 7
        assert response.json()["request_id"] == response.headers["x-request-id"]


@pytest.mark.integration
class TestStation:
    """GET /station."""

    async def test_station_identity(self, client: httpx.AsyncClient, station: Station) -> None:
        """Name, location and the setup time inside the station's UUIDv7."""
        station_id = await station.identity(latitude=53.55, longitude=9.99)
        response = await client.get("/api/v1/station")
        assert response.status_code == 200
        body = response.json()
        assert body["id"] == str(station_id)
        assert body["name"] == "Garten Nord"
        assert body["location"] == {"latitude": 53.55, "longitude": 9.99, "elevation_m": None}
        assert body["timezone"] is None
        assert body["language"] == "en"
        assert body["software"]["api_version"] == "1.0.0-draft.1"
        assert body["created_at"].endswith("Z")
        assert response.headers["etag"] == '"1"'

    async def test_station_timezone(self, client: httpx.AsyncClient, station: Station) -> None:
        """The time zone the station has set, as stored."""
        await station.identity(timezone="Europe/Berlin")
        assert (await client.get("/api/v1/station")).json()["timezone"] == "Europe/Berlin"

    async def test_station_without_location(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A station whose coordinates are not set has ``location: null``."""
        await station.identity(latitude=None, longitude=None)
        response = await client.get("/api/v1/station")
        assert response.json()["location"] is None

    async def test_stored_location_out_of_bounds(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A stored latitude beyond 90° reads as no location, not as a 500."""
        await station.identity(latitude=123.0, longitude=9.99, timezone="Europe/Berlin")
        await station.modules(birdnet=True)
        response = await client.get("/api/v1/station")
        assert response.status_code == 200, response.text
        assert response.json()["location"] is None
        assert response.json()["timezone"] == "Europe/Berlin"
        status = await client.get("/api/v1/station/status")
        assert status.status_code == 200, status.text
        codes = [item["code"] for item in (await client.get("/api/v1/alerts")).json()["items"]]
        assert "station.location_missing" in codes

    async def test_database_at_another_schema_version(
        self, client: httpx.AsyncClient, station: Station, tmp_path: Path
    ) -> None:
        """A file the API's code does not read is 503 with a code; the API stays up."""
        await station.identity()
        assert (await client.get("/api/v1/station")).status_code == 200
        with closing(sqlite3.connect(tmp_path / "silvasonic.db")) as connection:
            connection.execute("PRAGMA user_version = 99")
        response = await client.get("/api/v1/station")
        assert response.status_code == 503
        assert response.headers["content-type"] == PROBLEM
        assert response.json()["code"] == "database_schema_mismatch"
        assert "99" in response.json()["detail"]
        assert (await client.get("/api/v1/health")).status_code == 200

    async def test_station_before_the_controller_seeded_it(self, client: httpx.AsyncClient) -> None:
        """No identity yet: 503 with a code and Retry-After, not a made-up station."""
        response = await client.get("/api/v1/station")
        assert response.status_code == 503
        assert response.json()["code"] == "station_not_initialized"
        assert response.headers["retry-after"] == "5"

    async def test_station_software_slot_reads_live_status_without_restart_and_dt_root(
        self, station: Station, status: Any, workspace: Path, tmp_path: Path
    ) -> None:
        """R5 & R7: software.slot tracks /run/silvasonic-slot/status.json live, DT root works."""
        import json

        from silvasonic.api.app import create_app
        from silvasonic.api.settings import ApiSettings
        from silvasonic.core.database.session import create_station_engine

        await station.identity(latitude=53.55, longitude=9.99)
        dt_root = tmp_path / "injected-dt"
        dt_root.mkdir()
        (dt_root / "model").write_bytes(b"Raspberry Pi 5 Model B Rev 1.0\x00")
        (dt_root / "serial-number").write_bytes(b"10000000feedface\x00")
        slot_status = tmp_path / "slot-status.json"

        reader = create_station_engine(tmp_path / "silvasonic.db", read_only=True)
        try:
            settings = ApiSettings(
                API_STORAGE_PATH=tmp_path,
                API_RECORDINGS_PATH=workspace / "recorder",
                API_ANALYZER_WORKSPACES_PATH=workspace,
                API_ANALYSIS_REFRESH_S=0,
                SLOT_STATUS_PATH=slot_status,
                SLOT_DT_ROOT=dt_root,
            )
            app = create_app(settings, engine=reader, status_source=status)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://station"
            ) as http:
                # 1. File absent -> software.slot is null; injected DT supplies hardware.
                r0 = await http.get("/api/v1/station")
                assert r0.status_code == 200
                body0 = r0.json()
                assert body0["software"]["slot"] is None
                assert body0["hardware"]["model"] == "Raspberry Pi 5 Model B Rev 1.0"
                assert body0["hardware"]["serial_number"] == "10000000feedface"

                # 2. First boot / trial -> slot a, accepted=false.
                slot_status.write_text(
                    json.dumps({"schema_version": 1, "slot": "a", "accepted": False}),
                    encoding="utf-8",
                )
                r1 = await http.get("/api/v1/station")
                assert r1.status_code == 200
                assert r1.json()["software"]["slot"] == {"booted": "a", "accepted": False}

                # 3. Commit flips accepted to true without restarting the API.
                slot_status.write_text(
                    json.dumps({"schema_version": 1, "slot": "b", "accepted": True}),
                    encoding="utf-8",
                )
                r2 = await http.get("/api/v1/station")
                assert r2.status_code == 200
                assert r2.json()["software"]["slot"] == {"booted": "b", "accepted": True}

                # 4. Malformed file -> null, never 500.
                slot_status.write_text("{broken", encoding="utf-8")
                r3 = await http.get("/api/v1/station")
                assert r3.status_code == 200
                assert r3.json()["software"]["slot"] is None
        finally:
            await reader.dispose()
