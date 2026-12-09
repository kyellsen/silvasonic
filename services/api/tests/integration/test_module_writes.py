"""Integration tests: PATCH /modules/{module_id}, the API's first write."""

import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
import yaml
from silvasonic.api.app import create_app
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database import session as database_session
from silvasonic.core.database.models import Module, SettingsSection
from silvasonic.core.database.session import create_station_engine
from sqlalchemy import select

from ._factories import StaticStatus, Station
from .test_contract import CONTRACT_FILE, assert_conforms

MODULES = "/api/v1/modules"
MERGE_PATCH = {"Content-Type": "application/merge-patch+json"}


def _app(status: StaticStatus, workspace: Path, tmp_path: Path) -> tuple[Any, list[Any]]:
    """The API with writes on, and the engines to dispose."""
    reader = create_station_engine(tmp_path / "silvasonic.db", read_only=True)
    writer = create_station_engine(tmp_path / "silvasonic.db")
    settings = ApiSettings(
        API_STORAGE_PATH=tmp_path,
        API_RECORDINGS_PATH=workspace / "recorder",
        API_ANALYZER_WORKSPACES_PATH=workspace,
        API_ANALYSIS_REFRESH_S=0,
        API_WRITES_ENABLED=True,
    )
    app = create_app(settings, engine=reader, status_source=status, writer=writer)
    return app, [reader, writer]


@pytest.fixture
async def writable(
    station: Station, status: StaticStatus, workspace: Path, tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    """The API with writes switched on, on its own writable engine."""
    headers = await station.bearer_headers("admin")
    app, engines = _app(status, workspace, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://station", headers=headers
    ) as http:
        yield http
    for engine in engines:
        await engine.dispose()


async def _stored(station: Station, module_id: str) -> tuple[bool, datetime]:
    """The module's switch and stamp as stored."""
    async with station.engine.connect() as connection:
        row = (
            await connection.execute(
                select(Module.enabled, Module.updated_at).where(Module.id == module_id)
            )
        ).one()
    return row.enabled, row.updated_at


async def _patch(http: httpx.AsyncClient, module_id: str, body: Any) -> httpx.Response:
    return await http.patch(f"{MODULES}/{module_id}", json=body, headers=MERGE_PATCH)


@pytest.mark.integration
class TestUpdateModule:
    """Switching a module: only with writes on, audited, stamped only on a change."""

    async def test_writes_off_by_default(self, client: httpx.AsyncClient, station: Station) -> None:
        """403 writes_disabled, nothing changed, and /info says so in advance."""
        await station.modules(birdnet=True)
        before = await _stored(station, "birdnet")
        response = await _patch(client, "birdnet", {"enabled": False})
        assert response.status_code == 403
        assert response.headers["content-type"].startswith("application/problem+json")
        assert response.json()["code"] == "writes_disabled"
        assert await _stored(station, "birdnet") == before
        assert (await client.get("/api/v1/info")).json()["writes_enabled"] is False

    async def test_switch_off_and_on(self, writable: httpx.AsyncClient, station: Station) -> None:
        """Each change is stored, stamped and audited; the answer is the module after it."""
        await station.identity(latitude=53.55, longitude=9.99)
        day_ago = datetime.now(UTC) - timedelta(days=1)
        await station.add(Module(id="birdnet", enabled=True, updated_at=day_ago))
        assert (await writable.get("/api/v1/info")).json()["writes_enabled"] is True
        contract: dict[str, Any] = yaml.safe_load(CONTRACT_FILE.read_text(encoding="utf-8"))

        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, "birdnet", {"enabled": False})
        assert response.status_code == 200, response.text
        assert_conforms(contract, response)
        body = response.json()
        assert (body["enabled"], body["state"]) == (False, "disabled")
        enabled, stamped = await _stored(station, "birdnet")
        assert enabled is False
        assert abs((datetime.now(UTC) - stamped).total_seconds()) < 5
        (line,) = [entry for entry in logs if entry["event"] == "api.write"]
        assert {key: line[key] for key in ("resource", "id", "field", "old", "new")} == {
            "resource": "module",
            "id": "birdnet",
            "field": "enabled",
            "old": True,
            "new": False,
        }
        assert datetime.fromisoformat(line["at"]) == stamped

        response = await _patch(writable, "birdnet", {"enabled": True})
        assert response.json()["enabled"] is True
        assert response.json()["state"] == "starting"  # just switched, no heartbeat yet

    async def test_same_value_changes_nothing(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """Writing the current value keeps updated_at and logs no change."""
        day_ago = datetime.now(UTC) - timedelta(days=1)
        await station.add(Module(id="birdnet", enabled=True, updated_at=day_ago))
        before = await _stored(station, "birdnet")
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, "birdnet", {"enabled": True})
        assert response.status_code == 200
        assert await _stored(station, "birdnet") == before
        assert not [entry for entry in logs if entry["event"] == "api.write"]

    @pytest.mark.parametrize(
        ("module_id", "body", "expected", "code"),
        [
            ("weather", {"enabled": True}, 409, "module_unavailable"),
            ("future_thing", {"enabled": True}, 404, "not_found"),
            ("birdnet", {"enabled": "yes please"}, 422, "validation_failed"),
            ("birdnet", {"enabled": True, "name": "x"}, 422, "validation_failed"),
            ("birdnet", {}, 422, "validation_failed"),
        ],
        ids=["no-row", "unknown-module", "not-a-boolean", "unknown-field", "empty"],
    )
    async def test_refusals(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        module_id: str,
        body: dict[str, Any],
        expected: int,
        code: str,
    ) -> None:
        """A module without a row or category, and a body other than the switch."""
        await station.modules(birdnet=True, future_thing=True)
        response = await _patch(writable, module_id, body)
        assert response.status_code == expected, response.text
        assert response.json()["code"] == code

    async def test_upload_needs_a_target(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """Without a target the upload stays off (409); off is always allowed."""
        await station.modules(cloud_sync=False)
        response = await _patch(writable, "cloud_sync", {"enabled": True})
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "conflict"
        assert (await _stored(station, "cloud_sync"))[0] is False

        target = {"remote_type": "webdav", "remote_config": {"url": "https://example.invalid"}}
        await station.add(SettingsSection(section="sync", value=target))
        response = await _patch(writable, "cloud_sync", {"enabled": True})
        assert response.status_code == 200, response.text
        assert (await _stored(station, "cloud_sync"))[0] is True

    async def test_upload_off_without_a_target(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """An upload already on without a target can be switched off, and stays on when asked."""
        await station.modules(cloud_sync=True)
        assert (await _patch(writable, "cloud_sync", {"enabled": True})).status_code == 200
        response = await _patch(writable, "cloud_sync", {"enabled": False})
        assert response.status_code == 200, response.text
        assert (await _stored(station, "cloud_sync"))[0] is False

    async def test_locked_database(
        self,
        station: Station,
        status: StaticStatus,
        workspace: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A database another writer holds past the busy timeout: 503 with Retry-After."""
        monkeypatch.setattr(database_session, "BUSY_TIMEOUT_MS", 200)
        await station.modules(birdnet=True)
        headers = await station.bearer_headers("admin")
        app, engines = _app(status, workspace, tmp_path)
        holder = sqlite3.connect(tmp_path / "silvasonic.db", isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://station", headers=headers
            ) as http:
                response = await _patch(http, "birdnet", {"enabled": False})
        finally:
            holder.rollback()
            holder.close()
            for engine in engines:
                await engine.dispose()
        assert response.status_code == 503, response.text
        assert response.json()["code"] == "database_busy"
        assert response.headers["retry-after"] == "5"
