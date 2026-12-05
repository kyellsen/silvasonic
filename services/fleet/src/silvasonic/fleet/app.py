"""The FastAPI application of the fleet server (ADR-0047).

The server runs on a machine of its own, not on a station: it has no Redis,
no heartbeat and no Controller.  Logging comes from ``silvasonic.core``; the
HTTP plumbing (problem documents, request ids, paging) from the ``api``
service, whose conventions the Fleet API shares.

It terminates no TLS and asks no person for a password.  A reverse proxy in
front of it does both until ADR-0034 is implemented; the only credential
the server checks itself is a station's token on ``POST /reports``.

Beside the requests one task runs, the watch (:mod:`silvasonic.fleet.watch`):
it raises and resolves alerts and sends their messages.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from silvasonic.api.problems import ApiError, problem_response, register_problem_handlers
from silvasonic.api.request_id import RequestIdMiddleware
from silvasonic.core.schemas.fleet import FLEET_API_VERSION
from silvasonic.fleet.database import create_fleet_engine
from silvasonic.fleet.deps import Clock
from silvasonic.fleet.notify import Notifier, notifier_from
from silvasonic.fleet.routes import router
from silvasonic.fleet.settings import FleetServerSettings
from silvasonic.fleet.watch import Watch
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

logger = structlog.get_logger()

SERVICE_NAME = "fleet"

#: Seconds a client waits before it retries a request the database could not serve.
RETRY_AFTER_S = 5


def utc_now() -> datetime:
    """The server's clock."""
    return datetime.now(UTC)


async def healthy() -> dict[str, str]:
    """Liveness probe for the container's healthcheck."""
    return {"status": "ok", "service": SERVICE_NAME}


async def _database_unavailable(request: Request, exc: OperationalError) -> JSONResponse:
    # A station drops the report and sends a newer one; nothing is lost that
    # the next minute does not bring again.
    logger.warning("fleet.database_unavailable", path=request.url.path, error=str(exc))
    problem = ApiError(
        503,
        "database_unavailable",
        "The fleet database cannot be used right now.",
        headers={"Retry-After": str(RETRY_AFTER_S)},
    )
    return problem_response(request, problem)


def create_app(
    settings: FleetServerSettings | None = None,
    *,
    engine: AsyncEngine | None = None,
    reader: AsyncEngine | None = None,
    clock: Clock = utc_now,
    notifier: Notifier | None = None,
) -> FastAPI:
    """Build the application.

    Args:
        settings: The server's settings; read from the environment if omitted.
        engine: The engine that writes; one on ``DB_PATH`` if omitted.
        reader: The read-only engine on the same file; created if omitted.
        clock: Returns the server's time.  Tests pass one they can set.
        notifier: Sends the messages; the channels of ``NOTIFY_URLS`` if omitted.

    Raises:
        ValueError: If ``NOTIFY_URLS`` holds a URL that names no channel.
    """
    settings = settings or FleetServerSettings()
    notifier = notifier or notifier_from(settings.NOTIFY_URLS)
    owned = [candidate is None for candidate in (engine, reader)]
    engine = engine or create_fleet_engine(settings.DB_PATH)
    reader = reader or create_fleet_engine(settings.DB_PATH, read_only=True)
    started_at = clock()
    write_sessions = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    read_sessions = async_sessionmaker(
        reader, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    watch = Watch(
        write_sessions=write_sessions,
        read_sessions=read_sessions,
        notifier=notifier,
        settings=settings,
        clock=clock,
        started_at=started_at,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        logger.info(
            "fleet.ready",
            port=settings.PORT,
            api_version=FLEET_API_VERSION,
            channels=getattr(notifier, "channels", []),
        )
        watch.start()
        try:
            yield
        finally:
            await watch.stop()
            for candidate, is_owned in zip((engine, reader), owned, strict=True):
                if is_owned:
                    await candidate.dispose()

    app = FastAPI(
        title="Silvasonic Fleet API",
        version=FLEET_API_VERSION,
        lifespan=lifespan,
        # The contract is docs/api/fleet-openapi.yaml; a generated document
        # that differs from it would be a second, wrong one (ADR-0032).
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    app.state.settings = settings
    app.state.clock = clock
    app.state.started_at = started_at
    app.state.write_sessions = write_sessions
    app.state.sessions = read_sessions
    app.state.watch = watch
    app.add_middleware(RequestIdMiddleware)
    register_problem_handlers(app)
    app.exception_handler(OperationalError)(_database_unavailable)
    app.add_api_route("/healthy", healthy, methods=["GET"], include_in_schema=False)
    app.include_router(router)
    return app
