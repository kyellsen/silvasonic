"""Writes: the one writable connection, its switch and its audit line.

Until sign-in with roles is enforced on domain routes (ADR-0034), domain write
routes change nothing unless ``SILVASONIC_API_WRITES_ENABLED`` is on; every
domain write route then sits behind the Gateway's single per-installation
login.  Off, a domain write route answers ``403 writes_disabled``, and
``GET /info`` says ``writes_enabled: false``, so a client shows no switch that
would not work.  Setup and auth routes (``POST /setup``, ``/auth/*``),
background auth retention and optional ``fleet-agent`` token issuance use
``app.state.auth_writers`` unconditionally and do not depend on this switch.

Only write routes open the writable engine; every read stays on the
read-only one.  A write is one short transaction, ``BEGIN IMMEDIATE`` with
SQLite's busy timeout (5 s): a database still locked after it answers
``503 database_busy``.  Every change logs one ``api.write`` line with the
resource, the field, the old and the new value and the time.

A write to a resource with an ``ETag`` is conditional (``If-Match``): without
the header it answers ``428 precondition_required``, with another version's
tag ``412 precondition_failed`` (:func:`require_match`).
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any

import structlog
from fastapi import Depends, Request
from silvasonic.apikit.problems import ApiError
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

log = structlog.get_logger()

#: Seconds a client should wait before it retries a write on a busy database.
RETRY_AFTER_S = 5


def writes_disabled() -> ApiError:
    """This station accepts no changes (403, ``writes_disabled``)."""
    return ApiError(
        403,
        "writes_disabled",
        "This station accepts no changes until sign-in exists: "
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
