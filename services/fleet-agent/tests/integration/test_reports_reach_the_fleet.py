"""The agent and the fleet server in one process: a station that reports appears.

The Station API is the stand-in of the unit tests; the fleet server is its
public application on a database file of the test, reached through an
ASGI transport instead of a socket.  Both share a clock the test moves.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from silvasonic.core.ids import uuid7
from silvasonic.fleet.app import FleetServer, admin_app, public_app
from silvasonic.fleet.settings import FleetServerSettings
from silvasonic.fleet.tokens import create_token
from silvasonic.fleet_agent.agent import Agent
from silvasonic.fleet_agent.collect import Collector
from silvasonic.fleet_agent.deliver import Courier

from ..conftest import StationApi

T0 = datetime(2027, 1, 1, 6, 30, 2, tzinfo=UTC)


class Clock:
    """One clock for station and server; it stands still until the test moves it."""

    def __init__(self) -> None:
        """Start at the moment of the contract's example."""
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


class Switch(httpx.AsyncBaseTransport):
    """Passes requests to the fleet server, or fails them as a server that is down."""

    def __init__(self, app: Any) -> None:
        """Pass to ``app`` until a test sets ``down``."""
        self.inner = httpx.ASGITransport(app=app)
        self.down = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("the fleet server is down", request=request)
        return await self.inner.handle_async_request(request)


@dataclass
class Setup:
    """An agent in front of a fleet server, and a way to read the server back."""

    agent: Agent
    clock: Clock
    switch: Switch
    admin: httpx.AsyncClient

    async def turn(self) -> float:
        """One turn of the agent, then the clock moves past the server's rate limit."""
        delay = await self.agent.turn()
        self.clock.now += timedelta(minutes=1)
        return delay

    async def stations(self) -> list[dict[str, Any]]:
        response = await self.admin.get("/api/v1/stations")
        assert response.status_code == 200, response.text
        items: list[dict[str, Any]] = response.json()["items"]
        return items


@pytest.fixture
async def setup(tmp_path: Path, station_api: StationApi) -> AsyncIterator[Setup]:
    clock = Clock()
    server = FleetServer(FleetServerSettings(DB_PATH=tmp_path / "fleet.db"), clock=clock)
    async with server.write_sessions() as session:
        _, secret = await create_token(session, "Kiel-Nord", now=clock())
        await session.commit()
    switch = Switch(public_app(server))
    admin = httpx.AsyncClient(
        # A loopback name: the admin listener answers to no other by default.
        transport=httpx.ASGITransport(app=admin_app(server)),
        base_url="http://localhost",
    )
    fleet = httpx.AsyncClient(transport=switch, base_url="https://fleet.example.org")
    async with server.running(), station_api.client() as api, fleet, admin:
        agent = Agent(
            Collector(api),
            Courier(fleet, secret),
            interval_s=60.0,
            new_id=uuid7,
            clock=clock,
        )
        yield Setup(agent, clock, switch, admin)


@pytest.mark.integration
class TestReportsReachTheFleet:
    async def test_the_station_appears_with_the_state_of_its_report(
        self, setup: Setup, example: dict[str, Any]
    ) -> None:
        await setup.turn()

        [station] = await setup.stations()
        assert station["id"] == example["station"]["id"]
        assert station["state"] == "ok"
        assert station["report"]["status"] == example["status"]
        assert station["report"]["station"]["location"]["elevation_m"] is None

    async def test_reports_lost_while_the_server_was_down_are_counted_in_the_next(
        self, setup: Setup
    ) -> None:
        await setup.turn()
        setup.switch.down = True
        for _ in range(3):
            await setup.turn()
        setup.switch.down = False
        await setup.turn()

        [station] = await setup.stations()
        assert station["report"]["dropped_count"] == 3
        assert setup.agent.dropped_count == 0

    async def test_a_part_the_station_cannot_read_arrives_as_null(
        self, setup: Setup, station_api: StationApi
    ) -> None:
        station_api.failing["storage"] = 500

        await setup.turn()

        [station] = await setup.stations()
        assert station["report"]["storage"] is None
        assert station["state"] != "silent"

    async def test_station_alerts_arrive_in_the_report(
        self, setup: Setup, station_api: StationApi
    ) -> None:
        alert = {
            "id": "0193a000-0000-7000-8000-0000000000ff",
            "code": "storage.critical",
            "severity": "critical",
            "state": "active",
            "subject": None,
            "params": {"used_percent": 91.0},
            "raised_at": "2027-01-01T06:25:00Z",
            "acknowledged_at": None,
            "acknowledged_by": None,
            "resolved_at": None,
        }
        station_api.documents["alerts"] = [alert]

        await setup.turn()

        [station] = await setup.stations()
        assert station["report"]["alerts"] == [alert]
