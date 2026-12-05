"""The service around the loop: it keeps reporting, and its health stays ``ok``."""

import asyncio
from typing import Any

import pytest
import silvasonic.fleet_agent
from silvasonic.fleet_agent.__main__ import FleetAgentService
from silvasonic.fleet_agent.agent import Agent
from silvasonic.fleet_agent.deliver import Outcome
from silvasonic.fleet_agent.settings import FleetAgentSettings

SETTINGS = FleetAgentSettings.model_validate(
    {"URL": "https://fleet.example.org", "TOKEN": "sft_" + "d" * 43}
)


@pytest.mark.unit
class TestPackage:
    def test_package_importable(self) -> None:
        assert silvasonic.fleet_agent.__doc__


@pytest.mark.unit
class TestService:
    def test_the_health_port_comes_from_the_settings(self) -> None:
        settings = SETTINGS.model_copy(update={"AGENT_PORT": 9399})

        assert FleetAgentService(settings).service_port == 9399

    async def test_a_turn_that_fails_does_not_end_the_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = FleetAgentService(SETTINGS)
        turns: list[str] = []

        async def turn(agent: Agent) -> float:
            turns.append("turn")
            if len(turns) == 1:
                raise RuntimeError("the Station API answered nonsense")
            agent.last = Outcome(False, "unreachable")
            service._shutdown_event.set()
            return 0.0

        async def no_sleep(seconds: float) -> None:
            await asyncio.sleep(0)

        monkeypatch.setattr(Agent, "turn", turn)
        monkeypatch.setattr(service, "_sleep", no_sleep)

        await asyncio.wait_for(service.run(), timeout=5)

        assert turns == ["turn", "turn"]
        status = service.health.get_status()
        assert status["status"] == "ok"
        assert status["components"]["fleet"] == {
            "healthy": False,
            "details": "unreachable",
            "required": False,
        }

    async def test_the_wait_ends_at_shutdown(self) -> None:
        service = FleetAgentService(SETTINGS)
        service._shutdown_event.set()

        await asyncio.wait_for(service._sleep(3600), timeout=1)

    async def test_the_wait_ends_when_its_time_is_up(self) -> None:
        service = FleetAgentService(SETTINGS)

        await asyncio.wait_for(service._sleep(0.05), timeout=1)

    def test_the_heartbeat_carries_the_state_of_delivery(self) -> None:
        service = FleetAgentService(SETTINGS)
        assert service.get_extra_meta() == {}

        agent: Any = Agent.__new__(Agent)
        agent.delivered_at, agent.dropped_count, agent.last = None, 4, Outcome(False, "busy")
        service._agent = agent

        assert service.get_extra_meta() == {
            "delivered_at": None,
            "dropped_count": 4,
            "last_outcome": "busy",
        }
