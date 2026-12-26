"""The FastAPI application of the Station API (ADR-0032).

An HTTP service runs under Uvicorn, which owns the event loop, so the API
does not subclass ``SilvaService``: it gets the same infrastructure
(logging, heartbeat, resource metrics) from ``ServiceContext`` in its
``lifespan`` (ADR-0019).

The database is opened read-only (``create_station_engine(read_only=True)``),
so reads never take the station's single write lock.  A writable auth engine
(``app.state.auth_writers``) is created unconditionally when the app owns its
database engine, while the general write engine (``app.state.writers``) exists
only while ``SILVASONIC_API_WRITES_ENABLED`` is on (``silvasonic.api.writes``).
The services' live status comes from their heartbeats, through a
:class:`~silvasonic.api.heartbeats.StatusSource`; the Tier 2 containers' log
lines from one :class:`~silvasonic.api.logs.LogHub`, which the lifespan starts
and stops.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import ctypes.util
import functools
import os
import sys
import time
from collections.abc import AsyncGenerator, Callable, Generator, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import structlog
from fastapi import FastAPI
from silvasonic.api.alerts import FirstSeen, OutcomeCache
from silvasonic.api.auth.crypto import warm_dummy_hash
from silvasonic.api.auth.deps import DeniedAuditLimiter
from silvasonic.api.auth.middleware import AuthHttpMiddleware
from silvasonic.api.auth.retention import prune_auth_tables
from silvasonic.api.auth.revocation import RevocationBus
from silvasonic.api.auth.tokens import issue_fleet_agent_token
from silvasonic.api.contract import load_reserved
from silvasonic.api.deps import API_PREFIX
from silvasonic.api.export import ExportSlot
from silvasonic.api.heartbeats import FileStatusSource, RedisStatusSource, StatusSource
from silvasonic.api.host import HostProbe
from silvasonic.api.logs import LogHub
from silvasonic.api.logs_journald import JournaldLogHub
from silvasonic.api.network_helper import NetworkHelper
from silvasonic.api.routes import router
from silvasonic.api.settings import ApiSettings
from silvasonic.api.spectrogram import SpectrogramRenderer
from silvasonic.apikit.problems import ApiError, register_problem_handlers
from silvasonic.apikit.request_id import RequestIdMiddleware
from silvasonic.core import sd_notify
from silvasonic.core.database.schema import ForeignDatabaseError, SchemaVersionError
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.runtime_status import CONTAINER_RUNTIME_PATH
from silvasonic.core.schemas.api import API_VERSION
from silvasonic.core.schemas.status import ComponentHealthState, HealthComponent
from silvasonic.core.service_context import ServiceContext
from silvasonic.core.settings import DatabaseSettings
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

logger = structlog.get_logger()

SERVICE_NAME = "api"

#: Kernel ``timex.maxerror`` threshold (microseconds) matching systemd ``timedatectl``.
_MAXERROR_SYNCED_LIMIT_US = 16_000_000

#: Default exponential backoff schedule (seconds, capped at 30 s) for fleet-agent token retry.
DEFAULT_FLEET_TOKEN_RETRY_DELAYS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)

#: Minimum seconds between identical fleet-token retry failure log lines (Addendum #8).
_FLEET_TOKEN_REPEAT_LOG_INTERVAL_S = 3600.0

#: Transient, schema, and storage errors caught during fleet-token issuance and retention.
_RESILIENT_DB_AND_IO_ERRORS = (
    OSError,
    ApiError,
    SQLAlchemyError,
    SchemaVersionError,
    ForeignDatabaseError,
)


class _Timex(ctypes.Structure):
    """Leading fields of Linux ``struct timex``; the tail is reserved space."""

    _fields_ = [
        ("modes", ctypes.c_uint),
        ("offset", ctypes.c_long),
        ("freq", ctypes.c_long),
        ("maxerror", ctypes.c_long),
        ("esterror", ctypes.c_long),
        ("status", ctypes.c_int),
        # The kernel writes the whole struct (208 bytes on 64-bit Linux).
        ("_reserved", ctypes.c_char * 256),
    ]


@functools.cache
def _adjtimex() -> Any:
    """Return libc's ``adjtimex``, looked up once, or ``None`` if unavailable."""
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        return libc.adjtimex
    except OSError, AttributeError:
        return None


def clock_is_synchronized() -> bool:
    """Return ``True`` iff the kernel clock is synchronised via read-only ``adjtimex(2)``.

    Mirrors systemd's ``timedatectl`` ("System clock synchronized"): read-only
    ``adjtimex(2)`` (``modes = 0``), synchronised iff ``timex.maxerror < 16_000_000``
    microseconds.  Returns ``False`` fail-safe whenever ``adjtimex`` is
    unavailable or returns ``< 0`` (e.g. ``EPERM``); never falls back to a
    hard-coded wall-clock timestamp.
    """
    adjtimex = _adjtimex()
    if adjtimex is None:
        return False

    timex = _Timex()  # modes = 0: read only, no privilege required
    if adjtimex(ctypes.byref(timex)) < 0:
        return False
    return bool(timex.maxerror < _MAXERROR_SYNCED_LIMIT_US)


async def healthy() -> dict[str, str]:
    """Liveness probe for Podman and the compose healthcheck."""
    return {"status": "ok", "service": SERVICE_NAME}


@contextlib.contextmanager
def _suppress_notify_socket() -> Generator[None]:
    """Hide ``NOTIFY_SOCKET`` around ``ServiceContext`` hooks managed by the API."""
    saved = os.environ.pop(sd_notify.NOTIFY_SOCKET_ENV, None)
    try:
        yield
    finally:
        if saved is not None:
            os.environ[sd_notify.NOTIFY_SOCKET_ENV] = saved


def notify_ready() -> None:
    """Send ``sd_notify`` ``READY=1`` once startup (and Uvicorn bind) completed."""
    if not sd_notify.ready() and os.environ.get(sd_notify.NOTIFY_SOCKET_ENV, "").strip():
        logger.warning("api.sd_notify_ready_failed")


def _status_source(settings: ApiSettings) -> StatusSource:
    """The status files where the API has a runtime directory or Redis is off, else Redis."""
    if settings.RUNTIME_PATH is not None:
        return FileStatusSource(settings.RUNTIME_PATH, timeout_s=settings.API_STATUS_TIMEOUT_S)
    if not settings.REDIS_URL.strip():
        return FileStatusSource(CONTAINER_RUNTIME_PATH, timeout_s=settings.API_STATUS_TIMEOUT_S)
    return RedisStatusSource(settings.REDIS_URL, timeout_s=settings.API_STATUS_TIMEOUT_S)


def _log_hub(settings: ApiSettings) -> LogHub:
    """Build the configured log hub: journald (ADR-0042) or legacy Redis (E-5)."""
    if settings.resolved_log_source == "journald":
        return JournaldLogHub(
            journalctl_bin=settings.JOURNALCTL_BIN,
            capacity=settings.API_LOG_BUFFER_LINES,
            max_streams=settings.API_LOG_STREAMS_MAX,
            heartbeat_s=settings.API_LOG_HEARTBEAT_S,
        )
    return LogHub(
        settings.REDIS_URL,
        capacity=settings.API_LOG_BUFFER_LINES,
        max_streams=settings.API_LOG_STREAMS_MAX,
        heartbeat_s=settings.API_LOG_HEARTBEAT_S,
    )


def _error_fingerprint(exc: BaseException) -> tuple[str, ...]:
    """Return a stable, secret-free error key for retry log rate-limiting (M-1, M-2)."""
    if isinstance(exc, ApiError):
        return (type(exc).__name__, str(exc.status), exc.code)
    if isinstance(exc, ForeignDatabaseError):
        return (type(exc).__name__, str(exc.found), str(exc.expected), hex(exc.application_id))
    if isinstance(exc, SchemaVersionError):
        return (type(exc).__name__, str(exc.found), str(exc.expected))
    if isinstance(exc, OSError):
        if exc.errno is not None:
            return (type(exc).__name__, str(exc.errno), exc.strerror or "")
        return (type(exc).__name__, str(exc))
    if isinstance(exc, DBAPIError):
        orig = exc.orig
        if orig is not None:
            sqlite_code = getattr(orig, "sqlite_errorcode", None)
            if sqlite_code is not None:
                return (type(exc).__name__, type(orig).__name__, str(sqlite_code))
            return (type(exc).__name__, type(orig).__name__, str(orig))
        return (type(exc).__name__,)
    return (type(exc).__name__,)


def _safe_error_detail(exc: BaseException) -> str:
    """Format *exc* without SQL statement parameters or random temp filenames (M-1, M-2)."""
    if isinstance(exc, DBAPIError):
        orig = exc.orig
        if orig is not None:
            return f"{type(orig).__name__}: {orig}"
        return type(exc).__name__
    if isinstance(exc, OSError):
        if exc.errno is not None:
            return f"[Errno {exc.errno}] {exc.strerror}" if exc.strerror else f"errno={exc.errno}"
        return str(exc)
    if isinstance(exc, ApiError):
        return exc.detail or exc.code
    if isinstance(exc, SchemaVersionError):
        return str(exc)
    return type(exc).__name__


async def _fleet_token_retry_loop(
    auth_writers: async_sessionmaker[AsyncSession],
    token_path: Path,
    *,
    retry_delays: tuple[float, ...],
    monotonic: Callable[[], float],
    initial_error: tuple[str, ...],
    initial_logged_at: float,
) -> None:
    """Single-flight background retry for ``fleet-agent.token`` until it succeeds once."""
    delays = retry_delays or DEFAULT_FLEET_TOKEN_RETRY_DELAYS
    last_error = initial_error
    last_logged_at = initial_logged_at
    attempt = 0

    while True:
        delay = delays[min(attempt, len(delays) - 1)]
        await asyncio.sleep(delay)
        attempt += 1
        try:
            await issue_fleet_agent_token(auth_writers, token_path)
            logger.info("api.fleet_agent_token_ready", path=str(token_path), retries=attempt)
            return
        except _RESILIENT_DB_AND_IO_ERRORS as exc:
            fingerprint = _error_fingerprint(exc)
            now_mono = monotonic()
            if (
                fingerprint != last_error
                or (now_mono - last_logged_at) >= _FLEET_TOKEN_REPEAT_LOG_INTERVAL_S
            ):
                logger.warning(
                    "api.fleet_agent_token_retry_failed",
                    path=str(token_path),
                    error_type=type(exc).__name__,
                    error=_safe_error_detail(exc),
                    attempts=attempt,
                )
                last_error = fingerprint
                last_logged_at = now_mono


async def _start_fleet_token_issuance(
    auth_writers: async_sessionmaker[AsyncSession],
    token_path: Path | None,
    *,
    retry_delays: tuple[float, ...],
    monotonic: Callable[[], float],
) -> asyncio.Task[None] | None:
    """Issue the fleet-agent token when *token_path* is configured; defer to retry on failure."""
    if token_path is None:
        return None
    try:
        await issue_fleet_agent_token(auth_writers, token_path)
        logger.info("api.fleet_agent_token_ready", path=str(token_path), retries=0)
        return None
    except _RESILIENT_DB_AND_IO_ERRORS as exc:
        fingerprint = _error_fingerprint(exc)
        logged_at = monotonic()
        logger.warning(
            "api.fleet_agent_token_deferred",
            path=str(token_path),
            error_type=type(exc).__name__,
            error=_safe_error_detail(exc),
        )
        return asyncio.create_task(
            _fleet_token_retry_loop(
                auth_writers,
                token_path,
                retry_delays=retry_delays,
                monotonic=monotonic,
                initial_error=fingerprint,
                initial_logged_at=logged_at,
            ),
            name="silvasonic-api-fleet-token-retry",
        )


async def _retention_loop(
    auth_writers: async_sessionmaker[AsyncSession],
    *,
    interval_s: float,
    clock_synchronized: Callable[[], bool],
    cycle_event: asyncio.Event,
) -> None:
    """Single-flight background auth retention loop safe for 100%-offline stations (R3)."""
    while True:
        await asyncio.sleep(interval_s)
        synced = clock_synchronized()
        try:
            result = await prune_auth_tables(auth_writers, include_age_cutoffs=synced)
        except _RESILIENT_DB_AND_IO_ERRORS as exc:
            logger.warning(
                "api.auth_retention_failed",
                clock_synchronized=synced,
                error_type=type(exc).__name__,
                error=_safe_error_detail(exc),
            )
        except Exception as exc:
            logger.error(
                "api.auth_retention_unexpected_error",
                clock_synchronized=synced,
                error_type=type(exc).__name__,
                error=_safe_error_detail(exc),
            )
        else:
            if result.total_deleted > 0:
                logger.info(
                    "api.auth_retention_pruned",
                    clock_synchronized=synced,
                    total_deleted=result.total_deleted,
                    sessions_deleted=result.sessions_deleted,
                    throttle_deleted=result.throttle_deleted,
                    audit_age_deleted=result.audit_age_deleted,
                    audit_cap_deleted=result.audit_cap_deleted,
                    audit_refusal_cap_deleted=result.audit_refusal_cap_deleted,
                    trusted_devices_deleted=result.trusted_devices_deleted,
                )
        finally:
            cycle_event.set()


def create_app(
    settings: ApiSettings | None = None,
    *,
    engine: AsyncEngine | None = None,
    status_source: StatusSource | None = None,
    host: HostProbe | None = None,
    writer: AsyncEngine | None = None,
    auth_writer: AsyncEngine | None = None,
    log_hub: LogHub | None = None,
    clock_synchronized: Callable[[], bool] | None = None,
    fleet_token_retry_delays: Iterable[float] | None = None,
    monotonic: Callable[[], float] | None = None,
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
        auth_writer: The writable engine for auth tables (sessions, tokens,
            audit log, retention).  Created automatically when ``engine is None``;
            reuses ``writer or engine`` without taking ownership when ``engine``
            is passed by a caller.
        log_hub: The subscription to the live log lines; one on
            ``SILVASONIC_REDIS_URL`` if omitted.  The lifespan starts and
            stops it either way.
        clock_synchronized: Callable returning whether the station clock is
            synchronised for age-based retention cutoffs; defaults to
            :func:`clock_is_synchronized`.
        fleet_token_retry_delays: Injectable retry delay schedule (seconds) for
            lazy ``fleet-agent.token`` issuance; defaults to exponential backoff
            capped at 30 s.
        monotonic: Injectable monotonic clock for in-memory rate-limiting and
            retry log throttling; defaults to :func:`time.monotonic`.
    """
    settings = settings or ApiSettings()
    owns_engine = engine is None
    if engine is None:
        engine = create_station_engine(DatabaseSettings().SILVASONIC_DB_PATH, read_only=True)
    owns_writer = settings.API_WRITES_ENABLED and writer is None
    if settings.API_WRITES_ENABLED and writer is None:
        writer = create_station_engine(DatabaseSettings().SILVASONIC_DB_PATH)
    if auth_writer is None:
        if owns_engine:
            owns_auth_writer = True
            auth_writer = create_station_engine(DatabaseSettings().SILVASONIC_DB_PATH)
        else:
            owns_auth_writer = False
            auth_writer = writer or engine
    else:
        owns_auth_writer = False

    status_source = status_source or _status_source(settings)
    log_hub = log_hub or _log_hub(settings)
    check_clock = clock_synchronized or clock_is_synchronized
    retry_delays = (
        tuple(fleet_token_retry_delays)
        if fleet_token_retry_delays is not None
        else DEFAULT_FLEET_TOKEN_RETRY_DELAYS
    )
    monotonic_clock = monotonic or time.monotonic

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        service_ctx = ServiceContext(
            service_name=SERVICE_NAME,
            service_port=settings.API_PORT,
            redis_url=settings.REDIS_URL,
            heartbeat_interval=settings.HEARTBEAT_INTERVAL_S,
            skip_health_server=True,  # Uvicorn serves /healthy on the API port
        )
        # Hold READY=1 until lifespan startup completes (and until Uvicorn binds
        # the listening socket when launched via StationServer).
        with _suppress_notify_socket():
            ctx = await service_ctx.__aenter__()
        exit_exc: tuple[type[BaseException] | None, BaseException | None, Any] = (
            None,
            None,
            None,
        )
        fleet_retry_task: asyncio.Task[None] | None = None
        retention_task: asyncio.Task[None] | None = None
        log_hub_started = False
        try:
            app.state.ctx = ctx
            ctx.health.update_status(
                HealthComponent.MAIN, True, "serving", state=ComponentHealthState.RUNNING
            )
            await warm_dummy_hash()
            await log_hub.start()
            log_hub_started = True
            fleet_retry_task = await _start_fleet_token_issuance(
                app.state.auth_writers,
                settings.API_FLEET_TOKEN_PATH,
                retry_delays=retry_delays,
                monotonic=monotonic_clock,
            )
            app.state.fleet_token_retry_task = fleet_retry_task
            app.state.retention_cycle_event.clear()
            retention_task = asyncio.create_task(
                _retention_loop(
                    app.state.auth_writers,
                    interval_s=settings.API_RETENTION_INTERVAL_S,
                    clock_synchronized=check_clock,
                    cycle_event=app.state.retention_cycle_event,
                ),
                name="silvasonic-api-auth-retention",
            )
            app.state.retention_task = retention_task
            logger.info(
                "api.ready",
                port=settings.API_PORT,
                api_version=API_VERSION,
                writes_enabled=settings.API_WRITES_ENABLED,
            )
            if not getattr(app.state, "defer_sd_notify_ready", False):
                notify_ready()
            yield
        except BaseException:
            exit_exc = sys.exc_info()
            raise
        finally:
            for task in (fleet_retry_task, retention_task):
                if task is not None and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            app.state.fleet_token_retry_task = None
            app.state.retention_task = None
            if log_hub_started:
                await log_hub.stop()
            await status_source.close()
            if owns_engine:
                await engine.dispose()
            if owns_writer and writer is not None:
                await writer.dispose()
            if owns_auth_writer:
                await auth_writer.dispose()
            if getattr(app.state, "_sd_notify_stopping_sent", False):
                with _suppress_notify_socket():
                    await service_ctx.__aexit__(*exit_exc)
            else:
                await service_ctx.__aexit__(*exit_exc)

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
    app.state.defer_sd_notify_ready = False
    app.state._sd_notify_stopping_sent = False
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
    app.state.auth_writers = async_sessionmaker(
        auth_writer, class_=AsyncSession, expire_on_commit=False
    )
    app.state.revocation_bus = RevocationBus()
    app.state.denied_audit_limiter = DeniedAuditLimiter(monotonic=monotonic_clock)
    app.state.fleet_token_retry_task = None
    app.state.retention_task = None
    app.state.retention_cycle_event = asyncio.Event()
    # Starlette runs middleware LIFO: AuthHttpMiddleware is registered before
    # RequestIdMiddleware so RequestIdMiddleware runs outermost and 413
    # responses always carry X-Request-Id.
    app.add_middleware(
        AuthHttpMiddleware,
        default_body_max_bytes=settings.API_AUTH_BODY_MAX_BYTES,
    )
    app.add_middleware(RequestIdMiddleware)
    register_problem_handlers(app)
    app.add_api_route("/healthy", healthy, methods=["GET"], include_in_schema=False)
    app.include_router(router)
    return app
