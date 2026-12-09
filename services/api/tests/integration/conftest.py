"""Fixtures for the API's integration tests: a station database and a client.

Each test gets its own database file: the API reads it through a read-only
engine, exactly as in the container, and the test writes its rows through a
second, ordinary engine (``Station``).
"""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from silvasonic.api.app import create_app
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database.session import create_station_engine

from ._factories import StaticStatus, Station


@pytest.fixture
async def station(tmp_path: Path) -> AsyncIterator[Station]:
    """A fresh station database and a writer for it."""
    engine = create_station_engine(tmp_path / "silvasonic.db")
    yield Station(engine)
    await engine.dispose()


@pytest.fixture
def status() -> StaticStatus:
    """The services' heartbeats; none report until the test adds some."""
    return StaticStatus(beats=[])


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """The workspace directory: ``recorder/`` and one directory per analyzer."""
    for name in ("recorder", "birdnet"):
        (tmp_path / "workspace" / name).mkdir(parents=True)
    return tmp_path / "workspace"


@pytest.fixture
async def anon_client(
    station: Station, status: StaticStatus, workspace: Path, tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    """Unauthenticated API client on a fresh test database (no users seeded)."""
    reader = create_station_engine(tmp_path / "silvasonic.db", read_only=True)
    settings = ApiSettings(
        API_STORAGE_PATH=tmp_path,
        API_RECORDINGS_PATH=workspace / "recorder",
        API_ANALYZER_WORKSPACES_PATH=workspace,
        API_ANALYSIS_REFRESH_S=0,
    )
    app = create_app(settings, engine=reader, status_source=status, auth_writer=station.engine)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
        yield http
    await reader.dispose()


@pytest.fixture
async def client(
    station: Station, status: StaticStatus, workspace: Path, tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    """The API on the test's database, read-only, authenticated as an admin token."""
    headers = await station.bearer_headers("admin")
    reader = create_station_engine(tmp_path / "silvasonic.db", read_only=True)
    settings = ApiSettings(
        API_STORAGE_PATH=tmp_path,
        API_RECORDINGS_PATH=workspace / "recorder",
        API_ANALYZER_WORKSPACES_PATH=workspace,
        API_ANALYSIS_REFRESH_S=0,
    )
    app = create_app(settings, engine=reader, status_source=status, auth_writer=station.engine)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://station", headers=headers
    ) as http:
        yield http
    await reader.dispose()
