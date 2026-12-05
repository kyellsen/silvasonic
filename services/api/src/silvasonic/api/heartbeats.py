"""The services' live status, read behind one narrow interface.

Every service publishes a heartbeat (ADR-0019, ``HeartbeatPayload``): its
health, its activity and service-specific ``meta``, every ten seconds.  Today
the heartbeat is a Redis key ``silvasonic:status:<instance_id>`` that expires
after three intervals, so a missing key is a service that stopped reporting.

ADR-0041 (proposed) moves the heartbeat into a file per service in a runtime
directory.  The routes therefore read heartbeats only as :class:`Heartbeats`
from a :class:`StatusSource`; that decision replaces :class:`RedisStatusSource`
and nothing else.

A source that cannot be read answers :meth:`Heartbeats.unavailable`: then
nothing is known about any service, which is not the same as "no service
reports".  Reading is best-effort and bounded by a short timeout, so a hung
broker slows a status request by at most that long and never fails it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

import structlog
from pydantic import ValidationError
from redis.asyncio import Redis
from silvasonic.core.heartbeat import HeartbeatPayload

logger = structlog.get_logger()

#: Key prefix of the heartbeat snapshots (``silvasonic.core.heartbeat``).
REDIS_KEY_PREFIX = "silvasonic:status:"

#: Seconds a read of the source may take before it counts as unavailable.
DEFAULT_TIMEOUT_S = 1.0


@dataclass(frozen=True)
class Heartbeats:
    """The current heartbeats, by instance id.

    Attributes:
        available: Whether the source could be read at all.
        by_instance: The heartbeat of every instance that reports, keyed by
            its instance id (a microphone's ``hardware_id`` for a Recorder).
    """

    available: bool
    by_instance: Mapping[str, HeartbeatPayload] = field(default_factory=dict)

    @classmethod
    def unavailable(cls) -> Heartbeats:
        """Nothing is known: the source could not be read."""
        return cls(available=False)

    def get(self, instance_id: str) -> HeartbeatPayload | None:
        """The heartbeat of ``instance_id``, or ``None`` if it does not report."""
        return self.by_instance.get(instance_id)

    def of_service(self, service: str) -> list[HeartbeatPayload]:
        """The heartbeats of every instance of ``service``."""
        return [beat for beat in self.by_instance.values() if beat.service == service]


class StatusSource(Protocol):
    """Where the API reads the services' heartbeats."""

    async def read(self) -> Heartbeats:
        """Return the current heartbeats; never raise."""
        ...

    async def close(self) -> None:
        """Release what the source holds open."""
        ...


def parse_heartbeats(raw: Sequence[str | bytes | None]) -> dict[str, HeartbeatPayload]:
    """Parse stored heartbeat documents; skip what is gone or does not validate."""
    result: dict[str, HeartbeatPayload] = {}
    for document in raw:
        if document is None:  # expired between listing and reading
            continue
        try:
            beat = HeartbeatPayload.model_validate_json(document)
        except ValidationError as exc:
            logger.debug("api.heartbeat_unreadable", error=str(exc))
            continue
        result[beat.instance_id] = beat
    return result


class RedisStatusSource:
    """Heartbeats from the Redis snapshot keys (ADR-0017, ADR-0019).

    The client is created on first use and connects lazily; the API starts
    and serves everything else while Redis is down.
    """

    def __init__(
        self,
        url: str,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        client: Redis | None = None,
    ) -> None:
        """Read from the Redis at ``url``; ``client`` replaces the connection in tests."""
        self._url = url
        self._timeout_s = timeout_s
        self._redis = client
        self._was_available = True

    def _client(self) -> Redis:
        if self._redis is None:
            self._redis = Redis.from_url(
                self._url,
                decode_responses=True,
                socket_connect_timeout=self._timeout_s,
                socket_timeout=self._timeout_s,
            )
        return self._redis

    async def read(self) -> Heartbeats:
        """List the snapshot keys and read them in one round trip."""
        try:
            client = self._client()
            keys = [key async for key in client.scan_iter(match=REDIS_KEY_PREFIX + "*", count=100)]
            values: list[Any] = list(await client.mget(keys)) if keys else []
        except Exception as exc:
            # Logged once per outage: a dashboard polls every few seconds.
            if self._was_available:
                logger.warning("api.status_source_unavailable", source="redis", error=str(exc))
            self._was_available = False
            return Heartbeats.unavailable()
        if not self._was_available:
            logger.info("api.status_source_available", source="redis")
        self._was_available = True
        return Heartbeats(available=True, by_instance=parse_heartbeats(values))

    async def close(self) -> None:
        """Close the connection pool, if one was opened."""
        if self._redis is not None:
            await self._redis.aclose()
            self._redis = None


# --- Reading a heartbeat ------------------------------------------------------


def reported_at(beat: HeartbeatPayload) -> datetime:
    """When the service sent ``beat`` (its own wall clock)."""
    return datetime.fromtimestamp(beat.timestamp, tz=UTC)


def healthy(beat: HeartbeatPayload) -> bool:
    """Whether the service reports itself healthy (``health.status == "ok"``)."""
    return beat.health.get("status") == "ok"


def components_of(beat: HeartbeatPayload) -> Mapping[str, Mapping[str, Any]]:
    """The named sub-systems of a heartbeat's health (``HealthMonitor``)."""
    components = beat.health.get("components")
    if not isinstance(components, Mapping):
        return {}
    return {str(name): value for name, value in components.items() if isinstance(value, Mapping)}


def first_problem(beat: HeartbeatPayload) -> str | None:
    """The details of the first unhealthy required component, if any."""
    for name, component in components_of(beat).items():
        if component.get("required", True) and component.get("healthy") is False:
            details = component.get("details")
            return f"{name}: {details}" if details else name
    return None


def as_int(value: object) -> int | None:
    """``value`` if it is an integer (not a bool), else ``None``."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def as_text(value: object) -> str | None:
    """``value`` if it is a non-empty text, else ``None``."""
    return value if isinstance(value, str) and value else None
