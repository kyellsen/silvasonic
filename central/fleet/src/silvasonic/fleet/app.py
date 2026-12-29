"""The FastAPI applications of the fleet server (ADR-0047).

The server runs on a machine of its own, not on a station: it has no Redis,
no heartbeat and no Controller.  Logging comes from ``silvasonic.core``; the
HTTP pieces (problem documents, request ids, paging) from
``silvasonic.apikit``, which it shares with the Station API.

It serves two applications over one :class:`FleetServer`, each on a
listener of its own (:mod:`silvasonic.fleet.listeners`):

*   :func:`public_app` answers what a station and an outside monitor need:
    ``POST /reports``, ``GET /info`` and ``GET /health``.  Every other path
    does not exist there and answers ``404``.
*   :func:`admin_app` answers the whole contract: reading, deleting a
    station, station tokens, and serves the Console's static build.  Its
    listener binds to loopback unless configured otherwise, answers only
    the host names it is told, and a request there that changes something
    must prove that the Console sent it.

So a reverse proxy that forwards more than it should reaches a ``404``,
not the station list or the token list.  The server terminates no TLS and
asks no person for a password; the only credential it checks itself is a
station's token on ``POST /reports``.

Beside the requests one task runs, the watch (:mod:`silvasonic.fleet.watch`):
it raises and resolves alerts and sends their messages.
"""

import time
import uuid
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from silvasonic.apikit.problems import ApiError, problem_response, register_problem_handlers
from silvasonic.apikit.request_id import RequestIdMiddleware
from silvasonic.core.schemas.fleet import FLEET_API_VERSION
from silvasonic.fleet.alert_bounds import AlertDropTracker
from silvasonic.fleet.console import Console, has_build
from silvasonic.fleet.csrf import CsrfMiddleware
from silvasonic.fleet.database import create_fleet_engine
from silvasonic.fleet.deps import Clock
from silvasonic.fleet.hosts import HostMiddleware
from silvasonic.fleet.listening import Listening
from silvasonic.fleet.notify import Notifier, notifier_from
from silvasonic.fleet.routes import admin_router, public_router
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
    """Liveness probe for the container's healthcheck, on the loopback listener."""
    return {"status": "ok", "service": SERVICE_NAME}


async def _database_unavailable(request: Request, exc: OperationalError) -> JSONResponse:
    # A station drops the report and sends a newer one; nothing is lost that
    # the next minute does not bring again.
    logger.warning("fleet.database_unavailable", path=request.url.path, error=str(exc))
    problem = ApiError(
        503,
        "database_unavailable",
        "The fleet database cannot be used right now.",
        # Closed like every refusal of a report: it can come before the body.
        headers={"Retry-After": str(RETRY_AFTER_S), "Connection": "close"},
    )
    return problem_response(request, problem)


class FleetServer:
    """What both applications share: settings, clock, the database and the watch."""

    def __init__(
        self,
        settings: FleetServerSettings | None = None,
        *,
        engine: AsyncEngine | None = None,
        reader: AsyncEngine | None = None,
        clock: Clock = utc_now,
        monotonic: Callable[[], float] | None = None,
        notifier: Notifier | None = None,
    ) -> None:
        """Prepare the server; :meth:`running` starts and ends its watch.

        Args:
            settings: The server's settings; read from the environment if omitted.
            engine: The engine that writes; one on ``DB_PATH`` if omitted.
            reader: The read-only engine on the same file; created if omitted.
            clock: Returns the server's time.  Tests pass one they can set.
            monotonic: Seconds on a clock that is never stepped, for the time
                listened (:mod:`~silvasonic.fleet.listening`) and a token's ten
                seconds between bodies.  ``time.monotonic``
                with the real clock; with a clock a test sets, it follows that
                clock unless the test passes one of its own.
            notifier: Sends the messages; the channels of ``NOTIFY_URLS`` if omitted.

        Raises:
            ValueError: If ``NOTIFY_URLS`` holds a URL that names no channel.
        """
        self.settings = settings or FleetServerSettings()
        #: Tokens whose report is being read and taken: one at a time each, so
        #: one token cannot hold every connection of the public listener
        #: (review of 2026-12-06, B1).  The server is a single process.
        self.uploads: set[uuid.UUID] = set()
        #: When each token's last body began to be read, taken or refused, in
        #: seconds of :attr:`monotonic`: one body in ten seconds each, so
        #: refused reports cost the event loop no more than taken ones
        #: (2026-12-06).  A wall clock stepped back would let bodies through.
        self.report_attempts: dict[uuid.UUID, float] = {}
        #: Per-station drop counts and hourly log rate-limit for bounded alert intake.
        self.alert_drops = AlertDropTracker()
        #: Per-station drop counts and hourly log rate-limit for bounded daily category intake.
        self.category_drops = AlertDropTracker(event_name="fleet.daily_categories_dropped")
        self.notifier = notifier or notifier_from(self.settings.NOTIFY_URLS)
        self._owned = [candidate is None for candidate in (engine, reader)]
        self._engine = engine or create_fleet_engine(self.settings.DB_PATH)
        self._reader = reader or create_fleet_engine(self.settings.DB_PATH, read_only=True)
        self.clock = clock
        if monotonic is None:
            monotonic = time.monotonic if clock is utc_now else lambda: clock().timestamp()
        self.monotonic = monotonic
        self.listening = Listening(clock, monotonic)
        self.write_sessions = async_sessionmaker(
            self._engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        self.read_sessions = async_sessionmaker(
            self._reader, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        self.watch = Watch(
            write_sessions=self.write_sessions,
            read_sessions=self.read_sessions,
            notifier=self.notifier,
            settings=self.settings,
            clock=clock,
            listening=self.listening,
        )

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[None]:
        """Run the watch while the block runs; then dispose of the engines it made."""
        settings = self.settings
        logger.info(
            "fleet.ready",
            api_version=FLEET_API_VERSION,
            public=f"{settings.HOST}:{settings.PORT}",
            admin=f"{settings.ADMIN_HOST}:{settings.ADMIN_PORT}",
            channels=getattr(self.notifier, "channels", []),
        )
        if settings.admin_on_every_address:
            logger.warning(
                "fleet.admin_on_every_address",
                admin_host=settings.ADMIN_HOST,
                hint="reading and administration answer whoever reaches the port",
            )
        if settings.FORWARDED_ALLOW_IPS.strip() == "*":
            logger.warning(
                "fleet.forwarded_headers_from_everyone",
                hint="any client can write the address it likes into the access log",
            )
        self.watch.start()
        try:
            yield
        finally:
            await self.watch.stop()
            for candidate, is_owned in zip((self._engine, self._reader), self._owned, strict=True):
                if is_owned:
                    await candidate.dispose()


type Lifespan = Callable[[FastAPI], AbstractAsyncContextManager[None]]


def _application(
    server: FleetServer,
    routers: Iterable[APIRouter],
    lifespan: Lifespan | None = None,
    *,
    guarded: bool = False,
    public: bool = False,
) -> FastAPI:
    app = FastAPI(
        title="Silvasonic Fleet API",
        version=FLEET_API_VERSION,
        # The contract is docs/api/fleet-openapi.yaml; a generated document
        # that differs from it would be a second, wrong one (ADR-0032).
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.server = server
    app.state.settings = server.settings
    app.state.clock = server.clock
    app.state.listening = server.listening
    app.state.write_sessions = server.write_sessions
    app.state.sessions = server.read_sessions
    app.state.watch = server.watch
    app.state.uploads = server.uploads
    app.state.report_attempts = server.report_attempts
    app.state.alert_drops = server.alert_drops
    app.state.category_drops = server.category_drops
    app.state.monotonic = server.monotonic
    app.state.public = public
    if guarded:
        # Added before RequestIdMiddleware, so they run inside it and their
        # refusals carry the request id; the host check runs first.
        app.add_middleware(CsrfMiddleware)
        app.add_middleware(HostMiddleware, allowed=server.settings.admin_hostnames)
    app.add_middleware(RequestIdMiddleware)
    register_problem_handlers(app)
    app.exception_handler(OperationalError)(_database_unavailable)
    for router in routers:
        app.include_router(router)
    return app


def public_app(server: FleetServer) -> FastAPI:
    """The application of the public listener: a station's report, info and health."""
    return _application(server, [public_router], public=True)


def admin_app(server: FleetServer, *, lifespan: Lifespan | None = None) -> FastAPI:
    """The application of the loopback listener: the whole contract.

    It answers only the host names of ``ADMIN_HOSTNAMES``
    (:mod:`silvasonic.fleet.hosts`), and a request that changes something
    must prove that the Console sent it (:mod:`silvasonic.fleet.csrf`).
    With a build in ``CONSOLE_DIR`` at start it also serves the Console
    (:mod:`silvasonic.fleet.console`), as the router's default: after every
    route, so a route's ``405`` and an unknown API path's ``404`` stay
    problem documents.
    """
    app = _application(server, [admin_router], lifespan, guarded=True)
    app.add_api_route("/healthy", healthy, methods=["GET"], include_in_schema=False)
    directory = server.settings.CONSOLE_DIR
    if has_build(directory):
        app.router.default = Console(directory, fallback=app.router.default)
    logger.info("fleet.console", directory=str(directory), served=has_build(directory))
    logger.info("fleet.admin_hosts", names=sorted(server.settings.admin_hostnames))
    return app


def create_app(
    settings: FleetServerSettings | None = None,
    *,
    engine: AsyncEngine | None = None,
    reader: AsyncEngine | None = None,
    clock: Clock = utc_now,
    monotonic: Callable[[], float] | None = None,
    notifier: Notifier | None = None,
) -> FastAPI:
    """The whole contract as one application that runs its own watch.

    For tests and for trying the server on a workstation.  ``python -m
    silvasonic.fleet`` serves the two listeners instead; the arguments are
    those of :class:`FleetServer`, which ``app.state.server`` holds.
    """
    server = FleetServer(
        settings,
        engine=engine,
        reader=reader,
        clock=clock,
        monotonic=monotonic,
        notifier=notifier,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        async with server.running():
            yield

    return admin_app(server, lifespan=lifespan)
