"""The loop: one report per turn, dropped and counted when it does not arrive."""

import json
import random
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from silvasonic.fleet_agent.agent import Agent
from silvasonic.fleet_agent.collect import Collector
from silvasonic.fleet_agent.deliver import REFUSED_RETRY_S, Courier
from structlog.testing import capture_logs

from ..conftest import StationApi

T0 = datetime(2027, 1, 1, 6, 30, 2, tzinfo=UTC)


class FleetServer:
    """Answers each report with the next status of its script; keeps what it was sent."""

    def __init__(self) -> None:
        """Take every report until a test writes a script."""
        self.answers: Iterator[int] = iter(())
        self.default = 204
        self.reports: list[dict[str, Any]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        status = next(self.answers, self.default)
        if status == 0:
            raise httpx.ConnectError("down", request=request)
        if status < 300:
            self.reports.append(json.loads(request.content))
        return httpx.Response(status, json={"code": "x"} if status >= 400 else None)


class Clock:
    """A minute later at every look."""

    def __init__(self) -> None:
        """Start at the moment of the contract's example."""
        self.now = T0

    def __call__(self) -> datetime:
        self.now += timedelta(minutes=1)
        return self.now


@pytest.fixture
def server() -> FleetServer:
    return FleetServer()


@pytest.fixture
async def agent(station_api: StationApi, server: FleetServer) -> Any:
    fleet = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle), base_url="https://fleet.example.org"
    )
    async with station_api.client() as api, fleet:
        yield Agent(
            Collector(api),
            Courier(fleet, "sft_" + "c" * 43),
            interval_s=60.0,
            new_id=uuid.uuid4,
            clock=Clock(),
            rng=random.Random(7),
        )


@pytest.mark.unit
class TestDroppedCount:
    async def test_it_rises_with_every_lost_report_and_arrives_with_the_next(
        self, agent: Agent, server: FleetServer
    ) -> None:
        server.answers = iter([204, 0, 500, 503, 204, 204])

        for _ in range(6):
            await agent.turn()

        assert [report["dropped_count"] for report in server.reports] == [0, 3, 0]
        assert agent.dropped_count == 0

    async def test_a_turn_without_the_stations_identity_is_counted_too(
        self, agent: Agent, server: FleetServer, station_api: StationApi
    ) -> None:
        station_api.failing["station"] = 503
        await agent.turn()
        del station_api.failing["station"]
        await agent.turn()

        [report] = server.reports
        assert report["dropped_count"] == 1


@pytest.mark.unit
class TestReport:
    async def test_one_report_is_one_object_with_its_own_id(
        self, agent: Agent, server: FleetServer, example: dict[str, Any]
    ) -> None:
        await agent.turn()
        await agent.turn()

        first, second = server.reports
        assert isinstance(first, dict)
        assert first["id"] != second["id"]
        assert first["sent_at"] == "2027-01-01T06:31:02Z"
        assert set(first) == set(example)


@pytest.mark.unit
class TestDelay:
    async def test_the_interval_is_jittered_within_ten_percent(self, agent: Agent) -> None:
        delays = [await agent.turn() for _ in range(20)]

        assert all(54.0 <= delay <= 66.0 for delay in delays)
        assert len(set(delays)) > 1

    async def test_a_refused_token_slows_the_loop(self, agent: Agent, server: FleetServer) -> None:
        server.default = 401

        assert await agent.turn() == REFUSED_RETRY_S

    async def test_no_answer_ends_the_loop(self, agent: Agent, server: FleetServer) -> None:
        server.answers = iter([0, 401, 409, 413, 429, 500, 503])

        for _ in range(7):
            assert await agent.turn() > 0

        assert agent.dropped_count == 7


@pytest.mark.unit
class TestLog:
    async def test_a_failure_is_logged_when_it_starts_and_when_it_ends(
        self, agent: Agent, server: FleetServer
    ) -> None:
        server.answers = iter([0, 0, 0, 204])

        with capture_logs() as logs:
            for _ in range(4):
                await agent.turn()

        assert [entry["event"] for entry in logs] == [
            "fleet_agent.not_delivered",
            "fleet_agent.delivering_again",
        ]
        assert logs[1]["dropped_count"] == 3
