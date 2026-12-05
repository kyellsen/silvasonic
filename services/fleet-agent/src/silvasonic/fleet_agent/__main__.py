"""Silvasonic Fleet-Agent — reports the station's status to a fleet server (ADR-0047).

An optional Tier 1 service (compose profile ``fleet``).  Once a minute it
reads the Station API, wraps what it read into one report and posts it to
the fleet server with the station token.  It has no database access, no
mount and no Podman socket, so nothing it does can reach recording.

Inherits the ``SilvaService`` lifecycle: structured logging, the health
endpoint, Redis heartbeats and graceful shutdown.  The health endpoint
stays ``ok`` while the fleet server is unreachable: the agent is working
as it should, and the station has nothing to repair.
"""

import asyncio
import contextlib
from typing import Any

import httpx
import structlog
from silvasonic.core.ids import uuid7
from silvasonic.core.service import SilvaService
from silvasonic.fleet_agent.agent import Agent
from silvasonic.fleet_agent.collect import Collector
from silvasonic.fleet_agent.deliver import Courier
from silvasonic.fleet_agent.settings import FleetAgentSettings

logger = structlog.get_logger()

#: Seconds a request to the Station API may take.
STATION_API_TIMEOUT_S = 10.0

#: Seconds a delivery may take, connection included.
FLEET_TIMEOUT_S = 20.0

#: Longest sleep between two touches of the liveness watchdog.
TOUCH_EVERY_S = 10.0


class FleetAgentService(SilvaService):
    """Fleet-Agent service — status reports to a fleet server."""

    service_name = "fleet-agent"
    service_port = 9300  # Static default — overridden in __init__

    def __init__(self, settings: FleetAgentSettings | None = None) -> None:
        """Initialize with settings from the environment.

        Raises:
            pydantic.ValidationError: If address or token are missing or wrong.
        """
        self._settings = settings or FleetAgentSettings()  # from the environment
        self.service_port = self._settings.AGENT_PORT
        super().__init__(
            instance_id="fleet-agent",
            redis_url=self._settings.REDIS_URL,
            heartbeat_interval=self._settings.HEARTBEAT_INTERVAL_S,
        )
        self._agent: Agent | None = None

    async def _sleep(self, seconds: float) -> None:
        """Wait ``seconds`` or until shutdown, touching the watchdog meanwhile."""
        loop = asyncio.get_running_loop()
        until = loop.time() + seconds
        while not self._shutdown_event.is_set():
            left = until - loop.time()
            if left <= 0:
                return
            self.health.touch()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._shutdown_event.wait(), min(left, TOUCH_EVERY_S))

    async def run(self) -> None:
        """Report until shutdown."""
        settings = self._settings
        self.health.update_status("main", True, "running")
        async with (
            httpx.AsyncClient(
                base_url=settings.STATION_API_URL, timeout=STATION_API_TIMEOUT_S
            ) as station_api,
            httpx.AsyncClient(base_url=settings.URL, timeout=FLEET_TIMEOUT_S) as fleet,
        ):
            self._agent = agent = Agent(
                Collector(station_api),
                Courier(fleet, settings.TOKEN.get_secret_value()),
                interval_s=settings.REPORT_INTERVAL_S,
                new_id=uuid7,
            )
            while not self._shutdown_event.is_set():
                self.health.touch()
                try:
                    delay = await agent.turn()
                except Exception:
                    # Nothing may end the loop; the next turn is a fresh attempt.
                    logger.exception("fleet_agent.turn_failed")
                    delay = settings.REPORT_INTERVAL_S
                last = agent.last
                self.health.update_status(
                    "fleet",
                    last is not None and last.delivered,
                    last.reason if last else "starting",
                    required=False,
                )
                await self._sleep(delay)

    def get_extra_meta(self) -> dict[str, Any]:
        """The state of delivery, for the heartbeat."""
        agent = self._agent
        if agent is None:
            return {}
        return {
            "delivered_at": agent.delivered_at.isoformat() if agent.delivered_at else None,
            "dropped_count": agent.dropped_count,
            "last_outcome": agent.last.reason if agent.last else None,
        }


if __name__ == "__main__":
    FleetAgentService().start()
