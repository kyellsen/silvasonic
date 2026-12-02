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

from ._factories import Station


@pytest.fixture
async def station(tmp_path: Path) -> AsyncIterator[Station]:
    """A fresh station database and a writer for it."""
    engine = create_station_engine(tmp_path / "silvasonic.db")
    yield Station(engine)
    await engine.dispose()


@pytest.fixture
async def client(station: Station, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    """The API on the test's database, read-only, as in the container."""
    reader = create_station_engine(tmp_path / "silvasonic.db", read_only=True)
    app = create_app(ApiSettings(API_STORAGE_PATH=tmp_path), engine=reader)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
        yield http
    await reader.dispose()
