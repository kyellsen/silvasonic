"""Silvasonic Fleet-Agent — reports the station's status to a fleet server (ADR-0047, ADR-0042).

An optional Tier 1 service (native ``silvasonic-fleet-agent.service`` or compose
profile ``fleet``).  Once a minute it reads the Station API, wraps what it read
into one report and posts it to the fleet server with the station token loaded
from ``LoadCredential=fleet-token`` (or ``SILVASONIC_FLEET_TOKEN``).  It has no
database access, no recordings mount and no listening TCP port when
``SILVASONIC_HEALTH_HTTP_ENABLED=false``, so nothing it does can reach recording.

Inherits the ``SilvaService`` lifecycle: structured JSON logging, atomic
``status.json`` heartbeats, systemd ``sd_notify`` readiness/watchdog/stopping
notifications, optional legacy HTTP health/Redis, and graceful shutdown.  Health
stays ``ok`` while the fleet server is unreachable: the agent is working as it
should, and the station has nothing to repair.  With an address or a token that
does not do, the service stays up in degraded state, says so once in the log and
in ``status.json``, and sends nothing.
"""

import asyncio
import contextlib
from typing import Any

import httpx
import structlog
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas.status import ComponentHealthState, HealthComponent
from silvasonic.core.service import SilvaService
from silvasonic.fleet_agent.agent import Agent
from silvasonic.fleet_agent.collect import Collector
from silvasonic.fleet_agent.deliver import Courier
from silvasonic.fleet_agent.settings import FleetAgentSettings, load_settings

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
        """Initialize with ``settings``, or with those of the environment.

        Settings from the environment that do not do leave the service
        running without reporting; see :meth:`run`.
        """
        if settings is None:
            service, self._settings, self._refused = load_settings()
        else:
            service, self._settings, self._refused = settings, settings, None
        self.service_port = service.AGENT_PORT
        super().__init__(
            instance_id="fleet-agent",
            redis_url=service.REDIS_URL,
            heartbeat_interval=service.HEARTBEAT_INTERVAL_S,
        )
        self._agent: Agent | None = None
        if self._settings is None:
            # Record degraded config before _setup() writes the initial status.json and READY=1.
            self.health.update_status(
                HealthComponent.FLEET,
                False,
                f"not configured: {self._refused}",
                required=False,
                state=ComponentHealthState.FAILED,
            )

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
        """Report until shutdown; without usable settings, wait for it."""
        settings = self._settings
        self.health.update_status(HealthComponent.MAIN, True, state=ComponentHealthState.RUNNING)
        if settings is None:
            reason = f"not configured: {self._refused}"
            logger.error("fleet_agent.not_configured", reason=self._refused)
            self.health.update_status(
                HealthComponent.FLEET,
                False,
                reason,
                required=False,
                state=ComponentHealthState.FAILED,
            )
            while not self._shutdown_event.is_set():
                await self._sleep(3600)
            return
        async with (
            httpx.AsyncClient(
                base_url=settings.STATION_API_URL,
                timeout=STATION_API_TIMEOUT_S,
                trust_env=False,
            ) as station_api,
            httpx.AsyncClient(base_url=settings.URL, timeout=FLEET_TIMEOUT_S) as fleet,
        ):
            self._agent = agent = Agent(
                Collector(station_api, token_path=settings.STATION_TOKEN_PATH),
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
                delivered = last is not None and last.delivered
                self.health.update_status(
                    HealthComponent.FLEET,
                    delivered,
                    last.reason if last else "",
                    required=False,
                    state=(
                        ComponentHealthState.RUNNING
                        if delivered
                        else (
                            ComponentHealthState.FAILED
                            if last is not None
                            else ComponentHealthState.STARTING
                        )
                    ),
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
