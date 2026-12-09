"""The FastAPI application of the Station API (ADR-0032).

An HTTP service runs under Uvicorn, which owns the event loop, so the API
does not subclass ``SilvaService``: it gets the same infrastructure
(logging, heartbeat, resource metrics) from ``ServiceContext`` in its
``lifespan`` (ADR-0019).

The database is opened read-only (``create_station_engine(read_only=True)``),
so reads never take the station's single write lock.  A second, writable
engine exists only while ``SILVASONIC_API_WRITES_ENABLED`` is on, and only
write routes use it (``silvasonic.api.writes``).  The services' live status
comes from their heartbeats, through a
:class:`~silvasonic.api.heartbeats.StatusSource`; the Tier 2 containers' log
lines from one :class:`~silvasonic.api.logs.LogHub`, which the lifespan starts
and stops.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from silvasonic.api.alerts import FirstSeen, OutcomeCache
from silvasonic.api.auth import NoStoreAuthMiddleware, issue_fleet_agent_token
from silvasonic.api.contract import load_reserved
from silvasonic.api.deps import API_PREFIX
from silvasonic.api.events import EventHub
from silvasonic.api.export import ExportSlot
from silvasonic.api.heartbeats import FileStatusSource, RedisStatusSource, StatusSource
from silvasonic.api.host import HostProbe
from silvasonic.api.logs import LogHub
from silvasonic.api.network_helper import NetworkHelper
from silvasonic.api.routes import router
from silvasonic.api.settings import ApiSettings
from silvasonic.api.spectrogram import SpectrogramRenderer
from silvasonic.apikit.problems import register_problem_handlers
from silvasonic.apikit.request_id import RequestIdMiddleware
from silvasonic.core.database.session import SCHEMA_HEALTH_COMPONENT, create_station_engine
from silvasonic.core.health import process_conditions
from silvasonic.core.schemas.api import API_VERSION
from silvasonic.core.service_context import ServiceContext
from silvasonic.core.settings import DatabaseSettings
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

logger = structlog.get_logger()

SERVICE_NAME = "api"


async def healthy() -> JSONResponse:
    """Liveness probe for Podman and the compose healthcheck.

    Reports ``503`` with the ``database_schema`` component (and code
    ``database_schema_mismatch``) when a database connection or transaction
    has refused a schema version (ADR-0039), matching the other services'
    ``HealthMonitor``.
    """
    conditions = process_conditions()
    if conditions:
        components = {
            name: {"healthy": False, "details": details, "required": True}
            for name, details in conditions.items()
        }
        payload: dict[str, Any] = {
            "status": "error",
            "service": SERVICE_NAME,
            "components": components,
        }
        if SCHEMA_HEALTH_COMPONENT in conditions:
            payload["code"] = "database_schema_mismatch"
        return JSONResponse(status_code=503, content=payload)
    return JSONResponse(status_code=200, content={"status": "ok", "service": SERVICE_NAME})


def _status_source(settings: ApiSettings) -> StatusSource:
    """The status files where the API has a runtime directory, else Redis (ADR-0041 §5)."""
    if settings.RUNTIME_PATH is not None:
        return FileStatusSource(settings.RUNTIME_PATH, timeout_s=settings.API_STATUS_TIMEOUT_S)
    return RedisStatusSource(settings.REDIS_URL, timeout_s=settings.API_STATUS_TIMEOUT_S)


def create_app(
    settings: ApiSettings | None = None,
    *,
    engine: AsyncEngine | None = None,
    status_source: StatusSource | None = None,
    host: HostProbe | None = None,
    writer: AsyncEngine | None = None,
    auth_writer: AsyncEngine | None = None,
    log_hub: LogHub | None = None,
    event_hub: EventHub | None = None,
) -> FastAPI:
    """Build the application.

    Args:
        settings: Infrastructure settings; read from the environment if omitted.
        engine: The database engine; a read-only engine on ``SILVASONIC_DB_PATH``
            if omitted.  Tests pass one on a temporary file.
        status_source: Where the services' heartbeats are read; if omitted,
            the status files in ``SILVASONIC_RUNTIME_PATH``, or Redis at
            ``SILVASONIC_REDIS_URL`` where that is unset.
        host: The probe of the station's computer.
        writer: The writable engine, used only while writes are enabled; a
            writable engine on ``SILVASONIC_DB_PATH`` if omitted.
        auth_writer: The writable engine for authentication tables (sessions,
            tokens, throttle, audit log, users); reuses *writer* when given or
            opens ``SILVASONIC_DB_PATH`` in production.
        log_hub: The subscription to the live log lines; one on
            ``SILVASONIC_REDIS_URL`` if omitted.  The lifespan starts and
            stops it either way.
        event_hub: In-memory station event feed and SSE hub; a fresh
            :class:`~silvasonic.api.events.EventHub` if omitted.
    """
    settings = settings or ApiSettings()
    owns_engine = engine is None
    engine = engine or create_station_engine(DatabaseSettings().SILVASONIC_DB_PATH, read_only=True)
    owns_writer = settings.API_WRITES_ENABLED and writer is None
    if settings.API_WRITES_ENABLED and writer is None:
        writer = create_station_engine(DatabaseSettings().SILVASONIC_DB_PATH)
    owns_auth_writer = False
    if auth_writer is None:
        if writer is not None:
            auth_writer = writer
        elif owns_engine:
            auth_writer = create_station_engine(DatabaseSettings().SILVASONIC_DB_PATH)
            owns_auth_writer = True
    status_source = status_source or _status_source(settings)
    log_hub = log_hub or LogHub(
        settings.REDIS_URL,
        capacity=settings.API_LOG_BUFFER_LINES,
        max_streams=settings.API_LOG_STREAMS_MAX,
        heartbeat_s=settings.API_LOG_HEARTBEAT_S,
    )
    event_hub = event_hub or EventHub()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        async with ServiceContext(
            service_name=SERVICE_NAME,
            service_port=settings.API_PORT,
            redis_url=settings.REDIS_URL,
            heartbeat_interval=settings.HEARTBEAT_INTERVAL_S,
            skip_health_server=True,  # Uvicorn serves /healthy on the API port
        ) as ctx:
            app.state.ctx = ctx
            ctx.health.update_status("main", True, "serving")
            if app.state.auth_writers is not None and settings.RUNTIME_PATH is not None:
                await issue_fleet_agent_token(
                    app.state.auth_writers,
                    settings.RUNTIME_PATH / SERVICE_NAME / settings.API_FLEET_TOKEN_FILENAME,
                )
            logger.info(
                "api.ready",
                port=settings.API_PORT,
                api_version=API_VERSION,
                writes_enabled=settings.API_WRITES_ENABLED,
            )
            await log_hub.start()
            try:
                yield
            finally:
                event_hub.end_streams()
                await log_hub.stop()
                await status_source.close()
                if owns_engine:
                    await engine.dispose()
                if owns_writer and writer is not None:
                    await writer.dispose()
                if owns_auth_writer and auth_writer is not None and auth_writer is not engine:
                    await auth_writer.dispose()

    app = FastAPI(
        title="Silvasonic Station API",
        version=API_VERSION,
        lifespan=lifespan,
        # The contract is docs/api/openapi.yaml; a generated document that
        # differs from it would be a second, wrong one (ADR-0032).
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    app.state.settings = settings
    app.state.status_source = status_source
    app.state.log_hub = log_hub
    app.state.event_hub = event_hub
    app.state.host = host or HostProbe()
    app.state.renderer = SpectrogramRenderer()
    app.state.export_slot = ExportSlot()
    app.state.network_helper = NetworkHelper(settings.NETWORK_HELPER_SOCKET)
    app.state.first_seen = FirstSeen()
    app.state.outcomes = OutcomeCache(settings.API_ANALYSIS_REFRESH_S)
    app.state.reserved = load_reserved(settings.API_CONTRACT_PATH, API_PREFIX)
    app.state.sessions = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    app.state.writers = (
        async_sessionmaker(writer, class_=AsyncSession, expire_on_commit=False)
        if settings.API_WRITES_ENABLED and writer is not None
        else None
    )
    app.state.auth_writers = (
        async_sessionmaker(auth_writer, class_=AsyncSession, expire_on_commit=False)
        if auth_writer is not None
        else None
    )
    app.add_middleware(NoStoreAuthMiddleware)
    app.add_middleware(RequestIdMiddleware)
    register_problem_handlers(app)
    app.add_api_route("/healthy", healthy, methods=["GET"], include_in_schema=False)
    app.include_router(router)
    return app
