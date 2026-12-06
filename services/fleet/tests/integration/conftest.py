"""Fixtures of the integration tests: the server on a database file of its own.

Each test gets a fresh file.  The application writes and reads it through
its two engines, exactly as in the container; the test reaches the server
over HTTP and sets its clock.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from silvasonic.fleet.app import create_app
from silvasonic.fleet.database import create_fleet_engine
from silvasonic.fleet.settings import FleetServerSettings
from silvasonic.fleet.tokens import create_token
from silvasonic.fleet.watch import Watch
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ._support import CONSOLE, HOST, Contract, FakeClock, Fleet, Outbox


@pytest.fixture
def clock() -> FakeClock:
    """The server's clock; it stands still until the test moves it."""
    return FakeClock()


@pytest.fixture
def settings(tmp_path: Path) -> FleetServerSettings:
    """The defaults, on a database file of the test, answering to the test clients' host."""
    return FleetServerSettings(DB_PATH=tmp_path / "fleet.db", ADMIN_HOSTNAMES=f"{HOST},localhost")


@pytest.fixture
async def engine(settings: FleetServerSettings) -> AsyncIterator[AsyncEngine]:
    """The engine that writes."""
    engine = create_fleet_engine(settings.DB_PATH)
    yield engine
    await engine.dispose()


@pytest.fixture
def sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Sessions with which a test looks into the database, or prepares it."""
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture
def outbox() -> Outbox:
    """The one channel of the server under test: it keeps what it is given."""
    return Outbox()


@pytest.fixture
async def app(
    settings: FleetServerSettings, engine: AsyncEngine, clock: FakeClock, outbox: Outbox
) -> AsyncIterator[FastAPI]:
    """The application, started one day before the test's time.

    Its watch does not run by itself: a test that judges calls
    ``watch.run_once()`` at the time it has set.
    """
    reader = create_fleet_engine(settings.DB_PATH, read_only=True)
    clock.advance(days=-1)
    app = create_app(
        settings,
        engine=engine,
        reader=reader,
        clock=clock,
        monotonic=clock.monotonic,
        notifier=outbox,
    )
    clock.advance(days=1)
    yield app
    await reader.dispose()


@pytest.fixture
def watch(app: FastAPI) -> Watch:
    """The watch of the server under test."""
    watch: Watch = app.state.watch
    return watch


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client on the application, sending the Console's CSRF header."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://fleet", headers=CONSOLE
    ) as http:
        yield http


@pytest.fixture
async def secret(sessions: async_sessionmaker[AsyncSession], clock: FakeClock) -> str:
    """The secret of a token no station has used yet."""
    async with sessions() as session:
        _, secret = await create_token(session, "Garten Nord", now=clock())
        await session.commit()
    return secret


@pytest.fixture
def fleet(
    client: httpx.AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    clock: FakeClock,
    example: dict[str, Any],
) -> Fleet:
    """Stations to add and to let report, for the tests that read."""
    return Fleet(client, sessions, clock, example)


@pytest.fixture(scope="session")
def contract(contract_documents: dict[str, dict[str, Any]]) -> Contract:
    """The fleet contract, to validate answers against."""
    return Contract(contract_documents)
