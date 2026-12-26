"""ServiceContext — shared infrastructure lifecycle for all Silvasonic services.

This module solves the fundamental split between two service archetypes:

- **Background workers** (Recorder, Controller, BirdNET, …): use :class:`SilvaService`.
  ``SilvaService`` owns the ``asyncio`` event loop and calls ``_main()`` directly.

- **HTTP servers** (the API, …): use FastAPI + Uvicorn.
  Uvicorn owns the event loop; service infrastructure hooks in via ``lifespan``.

Both archetypes share the **same infrastructure** (logging, health monitor,
heartbeat, Redis, resource collection) by composing :class:`ServiceContext`.

Usage in a FastAPI lifespan (HTTP services)::

    from contextlib import asynccontextmanager
    from fastapi import FastAPI
    from silvasonic.core.service_context import ServiceContext

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with ServiceContext(
            service_name="web-interface",
            service_port=8000,
        ) as ctx:
            app.state.ctx = ctx
            yield

    app = FastAPI(lifespan=lifespan)

Usage in a background worker (via :class:`~silvasonic.core.service.SilvaService`)::

    # SilvaService delegates _setup()/_teardown() to ServiceContext internally.
    # No change required in subclasses.

See Also:
    :mod:`silvasonic.core.service` — SilvaService base class.
    ADR-0019: Unified Service Infrastructure.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from http.server import HTTPServer
from pathlib import Path
from types import TracebackType

import structlog
from redis.asyncio import Redis
from silvasonic.core import sd_notify
from silvasonic.core.health import HealthMonitor, start_health_server
from silvasonic.core.heartbeat import (
    DEFAULT_HEARTBEAT_INTERVAL_S,
    HeartbeatPublisher,
    StatusProvider,
)
from silvasonic.core.logging import configure_logging
from silvasonic.core.redis import get_redis_connection
from silvasonic.core.resources import ResourceCollector
from silvasonic.core.runtime_status import RuntimeSettings, StatusFileWriter
from silvasonic.core.schemas.status import ComponentHealthState, HealthComponent

logger = structlog.get_logger()

_REDIS_DEFAULT = "redis://localhost:6379/0"

#: Environment variable toggling the legacy HTTP ``/healthy`` listener (ADR-0042).
HEALTH_HTTP_ENABLED_ENV = "SILVASONIC_HEALTH_HTTP_ENABLED"

#: Environment variable configuring (or disabling, when empty) Redis heartbeats.
REDIS_URL_ENV = "SILVASONIC_REDIS_URL"

_FALSE_VALUES = frozenset({"false", "0", "no", "off"})
_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})


class _UnsetType:
    """Sentinel type indicating an omitted constructor argument."""


_UNSET = _UnsetType()


def _resolve_redis_url(redis_url: str | _UnsetType | None) -> str | None:
    """Resolve an explicit or environment-supplied Redis URL; empty disables Redis."""
    raw = (
        os.environ.get(REDIS_URL_ENV, _REDIS_DEFAULT)
        if isinstance(redis_url, _UnsetType)
        else redis_url
    )
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped or None


def _is_health_http_enabled() -> bool:
    """Return whether the legacy HTTP ``/healthy`` server is enabled (defaults to True)."""
    raw = os.environ.get(HEALTH_HTTP_ENABLED_ENV, "").strip().lower()
    if not raw or raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    logger.warning("health_http_enabled_invalid", value=raw, fallback=True)
    return True


_REDIS_RETRY_INITIAL_S = 1.0
"""First wait before retrying Redis when it was unreachable at start."""

_REDIS_RETRY_MAX_S = 15.0
"""Backoff cap: keeps the heartbeat gap after Redis returns well below the
Controller's heartbeat-missing window (45 s), so it never removes a healthy
container only because Redis was late at start."""

REDIS_CLOSE_TIMEOUT_S = 1.0
"""How long ``teardown()`` waits for the Redis client to close: a Redis that
hangs must not stretch a Recorder's shutdown."""


class ServiceContext:
    """Shared infrastructure for every Silvasonic service.

    Encapsulates the full setup/teardown sequence that is common to both
    background workers (:class:`~silvasonic.core.service.SilvaService`) and
    HTTP services (FastAPI ``lifespan``).

    Supports use as an async context manager for clean ``async with`` usage
    in FastAPI lifespans.

    Args:
        service_name: Canonical service name (e.g. ``"web-interface"``).
        service_port: TCP port for the ``/healthy`` endpoint.
        instance_id: Unique instance identifier; ``"default"`` stands for
            the service name, so that two services left at the default never
            share a status (ADR-0041: one directory per instance).
        workspace_path: Optional path for NVMe storage monitoring.
        redis_url: Redis connection URL.
        heartbeat_interval: Seconds between heartbeat publishes.
    """

    def __init__(
        self,
        service_name: str,
        service_port: int,
        instance_id: str = "default",
        workspace_path: str | Path | None = None,
        redis_url: str | _UnsetType | None = _UNSET,
        heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL_S,
        skip_health_server: bool = False,
    ) -> None:
        """Initialize the service context (does not connect yet — call setup())."""
        self.service_name = service_name
        self.service_port = service_port
        self.instance_id = service_name if instance_id == "default" else instance_id
        self.workspace_path = workspace_path
        self.redis_url: str | None = _resolve_redis_url(redis_url)
        self.heartbeat_interval = heartbeat_interval
        self.skip_health_server = skip_health_server

        # Populated during setup()
        self.health: HealthMonitor = HealthMonitor()
        self._resource_collector: ResourceCollector | None = None
        self._heartbeat: HeartbeatPublisher | None = None
        self._health_server: HTTPServer | None = None
        self._redis_retry_task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._redis: Redis | None = None
        self._meta_fn: StatusProvider | None = None

    # ------------------------------------------------------------------
    # Public properties (for tests and external observers)
    # ------------------------------------------------------------------

    @property
    def heartbeat(self) -> HeartbeatPublisher | None:
        """The active HeartbeatPublisher, or None before setup.

        It runs from setup on, writing the status file at once; if Redis was
        unreachable at start, a background retry attaches it once Redis
        answers.
        """
        return self._heartbeat

    @heartbeat.setter
    def heartbeat(self, value: HeartbeatPublisher | None) -> None:
        """Allow tests to inject a mock heartbeat publisher."""
        self._heartbeat = value

    @property
    def resource_collector(self) -> ResourceCollector | None:
        """The active ResourceCollector, or None before setup."""
        return self._resource_collector

    @resource_collector.setter
    def resource_collector(self, value: ResourceCollector | None) -> None:
        """Allow tests to inject a mock resource collector."""
        self._resource_collector = value

    # ------------------------------------------------------------------
    # Public lifecycle API
    # ------------------------------------------------------------------

    async def setup(self) -> None:
        """Initialize all infrastructure: logging, health, Redis, heartbeat.

        Idempotent with respect to logging and health server (both are
        module-level singletons).  Safe to call once per process start.
        """
        # 1. Structured logging
        configure_logging(self.service_name)
        logger.info(
            "service_starting",
            service=self.service_name,
            instance_id=self.instance_id,
            port=self.service_port,
        )

        # 2. HTTP /healthy endpoint — skip for HTTP services (Uvicorn/FastAPI
        #    already owns the port and serves /healthy natively) and in native
        #    systemd mode (SILVASONIC_HEALTH_HTTP_ENABLED=false, ADR-0042).
        if not self.skip_health_server and _is_health_http_enabled():
            self._health_server = start_health_server(port=self.service_port, monitor=self.health)
        self.health.update_status(
            HealthComponent.INIT, True, "starting up", state=ComponentHealthState.STARTING
        )

        # 3. Per-process resource monitoring (CPU, memory, optional NVMe)
        self._resource_collector = ResourceCollector(workspace_path=self.workspace_path)

        # 4. Heartbeat — best-effort, never blocks the service start.  It
        #    writes the status file (ADR-0041 §5) whether or not Redis is
        #    configured.  When redis_url is None (e.g. SILVASONIC_REDIS_URL=""
        #    in native units), Redis is skipped cleanly with no retry task and
        #    no warning spam; otherwise an unreachable Redis is retried in the
        #    background (K-04).
        redis: Redis | None = None
        if self.redis_url is not None:
            redis = await get_redis_connection(self.redis_url)
        self._redis = redis
        self._heartbeat = self._build_heartbeat(redis)
        self._write_initial_status_file()
        self._heartbeat.start(self._resource_collector)
        if self.redis_url is not None and redis is None:
            try:
                # No I/O here: the client connects on its first command.
                lazy_redis = Redis.from_url(
                    self.redis_url, decode_responses=True, socket_connect_timeout=5.0
                )
            except Exception as exc:
                logger.warning(
                    "heartbeat_redis_disabled", reason="invalid_redis_url", error=str(exc)
                )
            else:
                self._redis = lazy_redis
                logger.warning("heartbeat_redis_deferred", reason="redis_unavailable")
                self._redis_retry_task = asyncio.create_task(
                    self._attach_redis_when_reachable(self._heartbeat, lazy_redis)
                )

        # 5. systemd readiness and watchdog (ADR-0042 §2.4, §2.10) — no-ops
        #    when NOTIFY_SOCKET / WATCHDOG_USEC are absent.
        if not sd_notify.ready() and os.environ.get(sd_notify.NOTIFY_SOCKET_ENV, "").strip():
            logger.warning("sd_notify_ready_failed")
        self._start_watchdog_task()

        logger.info("service_infrastructure_ready", service=self.service_name)

    def _write_initial_status_file(self) -> None:
        """Write the initial status document locally before signalling ``READY=1``."""
        if self._heartbeat is None or self._resource_collector is None:
            return
        try:
            resources = self._resource_collector.collect()
            self._heartbeat.write_status_file_once(resources)
        except Exception as exc:
            logger.warning("heartbeat_initial_publish_failed", error=str(exc))

    def _start_watchdog_task(self) -> None:
        """Start periodic ``WATCHDOG=1`` notifications if systemd requested them."""
        usec = sd_notify.watchdog_usec()
        if usec is None:
            return
        half_watchdog_s = usec / 2_000_000.0
        interval_s = (
            min(half_watchdog_s, self.heartbeat_interval)
            if self.heartbeat_interval > 0
            else half_watchdog_s
        )
        self._watchdog_task = asyncio.create_task(
            self._watchdog_loop(interval_s),
            name=f"{self.service_name}-sd-watchdog",
        )

    async def _watchdog_loop(self, interval_s: float) -> None:
        """Send ``WATCHDOG=1`` every *interval_s* seconds only while ``health.is_live()`` holds."""
        while True:
            await asyncio.sleep(interval_s)
            if self.health.is_live():
                sd_notify.watchdog()

    def _build_heartbeat(self, redis: Redis | None) -> HeartbeatPublisher:
        """Create the heartbeat publisher wired to this context's health."""
        heartbeat = HeartbeatPublisher(
            redis=redis,
            service_name=self.service_name,
            instance_id=self.instance_id,
            interval=self.heartbeat_interval,
            status_file=StatusFileWriter.for_instance(
                RuntimeSettings().SILVASONIC_RUNTIME_PATH, self.instance_id
            ),
        )
        heartbeat.set_health_provider(self.health.get_status)
        if self._meta_fn is not None:
            heartbeat.set_meta_provider(self._meta_fn)
        return heartbeat

    async def _attach_redis_when_reachable(
        self, heartbeat: HeartbeatPublisher, redis: Redis
    ) -> None:
        """Ping Redis with capped exponential backoff, then attach it to the heartbeat."""
        delay = _REDIS_RETRY_INITIAL_S
        while True:
            await asyncio.sleep(delay)
            try:
                await redis.ping()
            except Exception as exc:
                delay = min(delay * 2, _REDIS_RETRY_MAX_S)
                logger.debug("redis_retry_failed", error=str(exc), next_delay_s=delay)
                continue
            heartbeat.attach_redis(redis)
            logger.info("heartbeat_redis_attached", reason="redis_reachable")
            return

    async def teardown(self) -> None:
        """Gracefully shut down all infrastructure (watchdog, heartbeat, Redis)."""
        logger.info("service_shutting_down", service=self.service_name)
        if self._watchdog_task is not None and not self._watchdog_task.done():
            self._watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watchdog_task
        self._watchdog_task = None
        sd_notify.stopping()
        if self._health_server is not None:
            self._health_server.shutdown()
            self._health_server.server_close()
            self._health_server = None
        if self._redis_retry_task is not None and not self._redis_retry_task.done():
            self._redis_retry_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._redis_retry_task
        if self._heartbeat:
            await self._heartbeat.stop()
        await self._close_redis()
        logger.info("service_stopped", service=self.service_name)

    async def _close_redis(self) -> None:
        """Close the Redis client of ``setup()``, waiting at most ``REDIS_CLOSE_TIMEOUT_S``."""
        redis, self._redis = self._redis, None
        if redis is None:
            return
        try:
            await asyncio.wait_for(redis.aclose(), timeout=REDIS_CLOSE_TIMEOUT_S)
        except Exception as exc:
            logger.warning("redis_close_failed", error=str(exc) or type(exc).__name__)

    async def publish_dying_gasp(self, exc: Exception) -> None:
        """Publish a final error heartbeat before an unexpected crash.

        Best-effort — failures here are silently ignored so as not to mask
        the original exception.

        Args:
            exc: The exception that caused the crash.
        """
        if self._heartbeat is None or self._resource_collector is None:
            return
        try:
            self.health.update_status(
                HealthComponent.SERVICE,
                False,
                f"crash: {exc!r}",
                state=ComponentHealthState.FAILED,
            )
            resources = self._resource_collector.collect()
            await self._heartbeat.publish_once(resources)
        except Exception:
            logger.debug("dying_gasp_failed", exc_info=True)

    def set_meta_provider(self, fn: StatusProvider) -> None:
        """Register a callable that returns service-specific heartbeat meta.

        Args:
            fn: Callable ``() -> dict[str, Any]``.
        """
        self._meta_fn = fn  # also applied to a heartbeat started later
        if self._heartbeat is not None:
            self._heartbeat.set_meta_provider(fn)

    # ------------------------------------------------------------------
    # Async context manager — for FastAPI lifespan and tests
    # ------------------------------------------------------------------

    async def __aenter__(self) -> ServiceContext:
        """Async context manager entry — calls setup()."""
        await self.setup()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Async context manager exit — calls teardown()."""
        await self.teardown()
