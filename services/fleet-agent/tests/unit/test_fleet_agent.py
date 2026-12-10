"""The service around the loop: it keeps reporting, and its health stays ``ok``."""

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
import silvasonic.fleet_agent
from silvasonic.fleet_agent.__main__ import FleetAgentService
from silvasonic.fleet_agent.agent import Agent
from silvasonic.fleet_agent.collect import Collector
from silvasonic.fleet_agent.deliver import Outcome
from silvasonic.fleet_agent.settings import FleetAgentSettings, load_settings
from structlog.testing import capture_logs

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

    async def test_station_token_path_is_wired_into_collector(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token_file = tmp_path / "fleet-agent.token"
        settings = SETTINGS.model_copy(update={"STATION_TOKEN_PATH": token_file})
        service = FleetAgentService(settings)
        captured_paths: list[Path | None] = []
        original_init = Collector.__init__

        def spy_init(
            collector: Collector,
            client: httpx.AsyncClient,
            token_path: Path | None = None,
        ) -> None:
            captured_paths.append(token_path)
            original_init(collector, client, token_path=token_path)

        async def stop_after_one_turn(agent: Agent) -> float:
            agent.last = Outcome(True, "delivered", status=204)
            service._shutdown_event.set()
            return 0.0

        async def no_sleep(seconds: float) -> None:
            await asyncio.sleep(0)

        monkeypatch.setattr(Collector, "__init__", spy_init)
        monkeypatch.setattr(Agent, "turn", stop_after_one_turn)
        monkeypatch.setattr(service, "_sleep", no_sleep)

        await asyncio.wait_for(service.run(), timeout=5)

        assert captured_paths == [token_file]


@pytest.mark.unit
class TestNotConfigured:
    async def test_without_a_token_it_stays_up_says_why_once_and_sends_nothing(
        self, clear_fleet_env: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An exiting container would be restarted without pause."""
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_AGENT_PORT", "9399")
        service = FleetAgentService()
        sleeps: list[float] = []

        async def until_shutdown(seconds: float) -> None:
            sleeps.append(seconds)
            service._shutdown_event.set()

        monkeypatch.setattr(service, "_sleep", until_shutdown)
        with capture_logs() as logs:
            await asyncio.wait_for(service.run(), timeout=5)

        assert service.service_port == 9399
        assert service._agent is None
        assert [entry["event"] for entry in logs] == ["fleet_agent.not_configured"]
        assert "TOKEN" in logs[0]["reason"]
        fleet = service.health.get_status()["components"]["fleet"]
        assert fleet["healthy"] is False
        assert fleet["details"].startswith("not configured: TOKEN")
        assert service.health.get_status()["status"] == "ok"

    def test_a_refused_token_stays_out_of_the_reason(
        self, clear_fleet_env: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        secret = "ghp_" + "s" * 36
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", secret)

        _, settings, reason = load_settings()

        assert settings is None
        assert reason is not None and "TOKEN" in reason
        assert secret not in reason
