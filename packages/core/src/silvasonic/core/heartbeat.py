"""Heartbeat publisher for Silvasonic services (ADR-0019, ADR-0041).

Each heartbeat goes out on up to two ways, each on its own:

1. The status file ``<runtime>/<instance_id>/status.json``
   (:class:`~silvasonic.core.runtime_status.StatusFileWriter`), replaced
   atomically, when the service has a runtime directory (ADR-0041 §5).
2. Redis, while a client is attached: ``SET silvasonic:status:<instance_id>``
   with a TTL of ``interval * HEARTBEAT_TTL_MULTIPLIER`` (at least 30 s),
   the snapshot the Controller's watchdog reads, and ``PUBLISH
   silvasonic:status`` for live readers (Read+Subscribe pattern, ADR-0017).

Heartbeats are best-effort, fire-and-forget: a failure of either way
affects neither the service nor the other way.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from collections.abc import Callable
from typing import Any, Protocol

import structlog
from redis.asyncio import Redis
from silvasonic.core.runtime_status import StatusFileWriter
from silvasonic.core.schemas.status import (
    DEFAULT_HEARTBEAT_INTERVAL_S,
    HEARTBEAT_TTL_MIN_S,
    HEARTBEAT_TTL_MULTIPLIER,
    HeartbeatPayload,
    ServiceHealth,
    ServiceMeta,
)

logger = structlog.get_logger()

#: Environment variable naming the deployed release identifier (ADR-0042, B-5a).
RELEASE_VERSION_ENV = "SILVASONIC_RELEASE_VERSION"

# The payload and its timing live in ``silvasonic.core.schemas.status``, the
# one schema of writers and readers; they stay importable from here.
__all__ = [
    "DEFAULT_HEARTBEAT_INTERVAL_S",
    "HEARTBEAT_TTL_MULTIPLIER",
    "HeartbeatPayload",
    "HeartbeatPublisher",
    "ResourceCollectorProtocol",
    "StatusProvider",
]


StatusProvider = Callable[[], dict[str, Any]]
"""Type alias for callables returning a status dict (health or meta)."""


class ResourceCollectorProtocol(Protocol):
    """Protocol for objects that collect resource metrics."""

    def collect(self) -> dict[str, Any]:
        """Collect and return resource metrics."""
        ...


class HeartbeatPublisher:
    """Publishes periodic heartbeat payloads to a status file and to Redis.

    Args:
        redis: Async Redis client, or ``None`` until Redis is reachable
            (:meth:`attach_redis`).
        service_name: Canonical service name (e.g. ``recorder``).
        instance_id: Unique instance identifier (e.g. ``ultramic-01``).
        channel: Redis Pub/Sub channel for heartbeats.
        interval: Seconds between heartbeats.
        status_file: Writer of this instance's status file, or ``None``
            without a runtime directory.
    """

    def __init__(
        self,
        redis: Redis | None,
        service_name: str,
        instance_id: str = "default",
        channel: str = "silvasonic:status",
        interval: float = DEFAULT_HEARTBEAT_INTERVAL_S,
        status_file: StatusFileWriter | None = None,
        version: str | None = None,
    ) -> None:
        """Initialize the heartbeat publisher."""
        self._redis = redis
        self._status_file = status_file
        self._service_name = service_name
        self._instance_id = instance_id
        self._channel = channel
        self._interval = interval
        self._version = version.strip() if version is not None else None
        self._task: asyncio.Task[None] | None = None
        self._health_fn: StatusProvider | None = None
        self._meta_fn: StatusProvider | None = None
        self._activity: str = "idle"
        # Set to cut the loop's wait short: the next heartbeat goes out now.
        self._wake = asyncio.Event()

    @property
    def redis(self) -> Redis | None:
        """The Redis client heartbeats go to, or ``None`` while there is none."""
        return self._redis

    def attach_redis(self, redis: Redis) -> None:
        """Send heartbeats to ``redis`` as well, the next one at once."""
        self._redis = redis
        self._wake.set()

    def set_health_provider(self, fn: StatusProvider) -> None:
        """Register a callable that returns the health dict."""
        self._health_fn = fn

    def set_meta_provider(self, fn: StatusProvider) -> None:
        """Register a callable that returns additional meta fields."""
        self._meta_fn = fn

    def set_activity(self, activity: str) -> None:
        """Update the current activity label (e.g. ``recording``, ``idle``)."""
        self._activity = activity

    def _build_payload(self, resources: dict[str, Any]) -> HeartbeatPayload:
        """Build the complete heartbeat payload as a Pydantic model."""
        health: dict[str, Any] = {"status": "ok", "components": {}}
        if self._health_fn:
            try:
                health = self._health_fn()
            except (TypeError, ValueError, KeyError, AttributeError) as exc:
                logger.warning("health_provider_error", error=type(exc).__name__)
                health = {"status": "error", "components": {}}
            except Exception:
                health = {"status": "error", "components": {}}

        meta: dict[str, Any] = {"resources": resources}
        if self._meta_fn:
            try:
                extra = self._meta_fn()
                if isinstance(extra, dict):
                    meta.update(extra)
            except (TypeError, ValueError, KeyError, AttributeError) as exc:
                logger.warning("meta_provider_error", error=type(exc).__name__)
            except Exception:
                logger.debug("meta_provider_failed", exc_info=True)

        version = self._version
        if version is None:
            raw_version = os.environ.get(RELEASE_VERSION_ENV, "").strip()
            version = raw_version or None

        return HeartbeatPayload(
            service=self._service_name,
            instance_id=self._instance_id,
            timestamp=round(time.time(), 3),
            health=ServiceHealth.model_validate(health),
            activity=self._activity,
            meta=ServiceMeta.model_validate(meta),
            interval_s=self._interval,
            version=version,
        )

    def _write_status_file(self, json_payload: str) -> None:
        """Write *json_payload* atomically to the local status file, best-effort."""
        if self._status_file is None:
            return
        # The writer logs its own OS errors; anything else must not cost
        # the Redis heartbeat the watchdog still reads (ADR-0041 §5).
        try:
            self._status_file.write(json_payload)
        except Exception as exc:
            logger.warning("status_file_write_error", error=str(exc))

    def write_status_file_once(self, resources: dict[str, Any]) -> None:
        """Write a single heartbeat payload to the local status file only.

        Performs no Redis I/O so ``ServiceContext.setup()`` can ensure
        ``status.json`` exists before signalling ``READY=1`` without blocking
        service startup on a slow or hanging Redis connection.
        """
        if self._status_file is None:
            return
        payload = self._build_payload(resources)
        json_payload = json.dumps(payload.model_dump(exclude_none=True))
        self._write_status_file(json_payload)

    async def publish_once(self, resources: dict[str, Any]) -> None:
        """Publish a single heartbeat. Best-effort, fire-and-forget.

        The status file first (a write to memory), then, if a client is
        attached, the two Redis operations (ADR-0017 Read+Subscribe pattern):
        1. ``SET silvasonic:status:<instance_id> <payload> EX <TTL>``
        2. ``PUBLISH silvasonic:status <payload>``
        """
        payload = self._build_payload(resources)
        json_payload = json.dumps(payload.model_dump(exclude_none=True))
        self._write_status_file(json_payload)
        if self._redis is None:
            return
        key = f"silvasonic:status:{self._instance_id}"
        try:
            ttl = max(int(HEARTBEAT_TTL_MIN_S), int(self._interval * HEARTBEAT_TTL_MULTIPLIER))
            await self._redis.set(key, json_payload, ex=ttl)
            await self._redis.publish(self._channel, json_payload)
        except Exception as exc:
            logger.warning("heartbeat_publish_failed", error=str(exc))

    async def _loop(self, resource_collector: ResourceCollectorProtocol) -> None:
        """Internal heartbeat loop."""
        while True:
            try:
                resources = resource_collector.collect()
                await self.publish_once(resources)
            except asyncio.CancelledError:  # pragma: no cover — integration-tested
                break
            except Exception as exc:
                logger.warning("heartbeat_loop_error", error=str(exc))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self._interval)
            self._wake.clear()

    def start(self, resource_collector: ResourceCollectorProtocol) -> asyncio.Task[None]:
        """Start the heartbeat loop as a background async task.

        Args:
            resource_collector: A ``ResourceCollector`` instance.

        Returns:
            The background asyncio.Task.
        """
        self._task = asyncio.create_task(self._loop(resource_collector))
        return self._task

    async def stop(self) -> None:
        """Cancel the heartbeat loop gracefully."""
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
