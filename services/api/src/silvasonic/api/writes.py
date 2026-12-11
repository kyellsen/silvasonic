"""Writes: the one writable connection, its switch and its audit line.

Until sign-in with roles is enforced on domain routes (ADR-0034), domain write
routes change nothing unless ``SILVASONIC_API_WRITES_ENABLED`` is on; every
domain write route then sits behind the Gateway's single per-installation
login.  Off, a domain write route answers ``403 writes_disabled``, and
``GET /info`` says ``writes_enabled: false``, so a client shows no switch that
would not work.  Setup, auth and user-governance routes (``POST /setup``,
``/auth/*``, ``/users``), background auth retention and optional ``fleet-agent``
token issuance use ``app.state.auth_writers`` unconditionally and do not depend
on this switch.

Only write routes open the writable engine; every read stays on the
read-only one.  A write is one short transaction, ``BEGIN IMMEDIATE`` with
SQLite's busy timeout (5 s): a database still locked after it answers
``503 database_busy``.  Every change logs one ``api.write`` line with the
resource, the field, the old and the new value and the time.

A write to a resource with an ``ETag`` is conditional (``If-Match``): without
the header it answers ``428 precondition_required``, with another version's
tag ``412 precondition_failed`` (:func:`require_match`).
"""

import contextlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any

import structlog
from fastapi import Depends, Request
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.session import BUSY_TIMEOUT_MS
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

log = structlog.get_logger()

#: Seconds a client should wait before it retries a write on a busy database.
RETRY_AFTER_S = 5

#: Short SQLite ``busy_timeout`` (ms) for opportunistic auth writes (touches, 403 audit)
#: so a busy writer never stalls read or ``403`` responses for the full 5 s default timeout.
OPPORTUNISTIC_BUSY_TIMEOUT_MS = 50


def writes_disabled() -> ApiError:
    """This station accepts no domain changes (403, ``writes_disabled``)."""
    return ApiError(
        403,
        "writes_disabled",
        "This station accepts no domain changes until sign-in is enforced on domain routes: "
        "SILVASONIC_API_WRITES_ENABLED is off.",
    )


def get_writers(request: Request) -> async_sessionmaker[AsyncSession]:
    """The writable session factory, or ``writes_disabled`` while writes are off."""
    writers: async_sessionmaker[AsyncSession] | None = request.app.state.writers
    if writers is None:
        raise writes_disabled()
    return writers


Writers = Annotated[async_sessionmaker[AsyncSession], Depends(get_writers)]


@asynccontextmanager
async def write(writers: async_sessionmaker[AsyncSession]) -> AsyncGenerator[AsyncSession]:
    """One short write transaction; a database locked beyond the busy timeout is 503."""
    try:
        async with writers() as session, session.begin():
            yield session
    except OperationalError as error:
        if "locked" not in str(error.orig) and "busy" not in str(error.orig):
            raise
        raise ApiError(
            503,
            "database_busy",
            "The station database stayed locked; try again.",
            headers={"Retry-After": str(RETRY_AFTER_S)},
        ) from error


@asynccontextmanager
async def opportunistic_write(
    writers: async_sessionmaker[AsyncSession],
    *,
    busy_timeout_ms: int = OPPORTUNISTIC_BUSY_TIMEOUT_MS,
) -> AsyncGenerator[AsyncSession]:
    """Run one best-effort write with a short SQLite ``busy_timeout``.

    Lowers ``PRAGMA busy_timeout`` on the checked-out driver connection before
    ``BEGIN IMMEDIATE`` so a contending writer never stalls read or ``403``
    responses for the full 5 s default timeout, and restores
    :data:`BUSY_TIMEOUT_MS` before returning the connection to the pool.
    """
    bind = writers.kw.get("bind")
    if not isinstance(bind, AsyncEngine):
        async with write(writers) as session:
            yield session
        return
    try:
        async with bind.connect() as conn:
            raw = await conn.get_raw_connection()
            dbapi = raw.driver_connection
            if dbapi is not None:
                cursor = await dbapi.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
                await cursor.close()
            try:
                async with writers(bind=conn) as session, session.begin():
                    yield session
            finally:
                if dbapi is not None:
                    with contextlib.suppress(Exception):
                        restore_cursor = await dbapi.execute(
                            f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}"
                        )
                        await restore_cursor.close()
    except OperationalError as error:
        if "locked" not in str(error.orig) and "busy" not in str(error.orig):
            raise
        raise ApiError(
            503,
            "database_busy",
            "The station database stayed locked; try again.",
        ) from error


def precondition_required() -> ApiError:
    """The write names no version to change (428, ``precondition_required``)."""
    return ApiError(
        428,
        "precondition_required",
        "Send the ETag of the version this change is based on in If-Match.",
    )


def require_match(if_match: str, etag: str) -> None:
    """Refuse the write unless ``If-Match`` names ``etag`` or ``*`` (412)."""
    tags = {tag.strip() for tag in if_match.split(",")}
    if "*" not in tags and etag not in tags:
        raise ApiError(
            412,
            "precondition_failed",
            "The resource changed since it was read; read it again and repeat the change.",
            headers={"ETag": etag},
        )


def audit(resource: str, identifier: str, field: str, old: Any, new: Any, at: datetime) -> None:
    """Log one change made through the API."""
    log.info(
        "api.write",
        resource=resource,
        id=identifier,
        field=field,
        old=old,
        new=new,
        at=at.isoformat(),
    )
