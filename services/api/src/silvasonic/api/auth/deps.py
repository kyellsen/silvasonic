"""Non-pinning FastAPI authentication and role-authorization dependencies (ADR-0034).

CRITICAL POOL/WAL INVARIANT (``services/api/src/silvasonic/api/deps.py:88-93``):
    :func:`resolve_principal` **NEVER** injects a request-scoped FastAPI
    ``Session`` (``Depends(get_session)``).  It opens a short-lived,
    self-contained ``async with request.app.state.sessions() as db:`` block and
    closes it completely before returning :class:`Principal` — and runs any
    opportunistic ``last_used_at`` update in its own short-lived
    ``async with write(auth_writers)`` block — so paused ``<audio>``, clip,
    export, or SSE responses never pin a pooled SQLite connection or hold a WAL
    snapshot open on the recording disk.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from collections import deque
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import structlog
from fastapi import Depends, Request
from silvasonic.api.auth.audit import AUDIT_ACTION_DENIED, record_audit
from silvasonic.api.auth.crypto import is_valid_utf8
from silvasonic.api.auth.middleware import (
    client_ip_from_request,
    extract_bearer_token,
    read_session_cookie,
    verify_csrf,
)
from silvasonic.api.auth.policy import ROLE_RANK, Principal, authorize_principal
from silvasonic.api.auth.sessions import (
    LAST_USED_TOUCH_INTERVAL,
    touch_session_last_used,
    verify_session,
)
from silvasonic.api.auth.tokens import touch_token_last_used, verify_api_token
from silvasonic.api.writes import write
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.models.auth import ApiToken, AuthSession
from silvasonic.core.database.schema import SchemaVersionError
from silvasonic.core.database.session import BUSY_TIMEOUT_MS
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

logger = structlog.get_logger()

#: Maximum 403 ``denied`` audit rows written per actor per minute (R2).
DENIED_AUDIT_PER_ACTOR_LIMIT = 10

#: Maximum 403 ``denied`` audit rows written globally per minute (R2).
DENIED_AUDIT_GLOBAL_LIMIT = 20

#: Sliding window length in seconds for 403 ``denied`` audit rate-bounding.
DENIED_AUDIT_WINDOW_S = 60.0

#: Short SQLite ``busy_timeout`` (ms) for opportunistic auth writes (touches, 403 audit)
#: so a busy writer never stalls read requests for the full 5 s default timeout.
OPPORTUNISTIC_TOUCH_BUSY_TIMEOUT_MS = 50

#: Maximum character length persisted in ``audit_log.target_id`` for 403 ``denied`` rows.
DENIED_AUDIT_TARGET_MAX_LEN = 256

#: Maximum raw length accepted for session or Bearer tokens before DB lookup.
_MAX_RAW_CREDENTIAL_LENGTH = 512

#: Maximum distinct actor keys tracked in memory by :class:`DeniedAuditLimiter`.
_MAX_TRACKED_ACTORS = 256


class DeniedAuditLimiter:
    """In-memory sliding-window rate limiter for 403 ``denied`` audit rows.

    Caps persisted ``denied`` rows at :data:`DENIED_AUDIT_PER_ACTOR_LIMIT`
    (10/min) per actor and :data:`DENIED_AUDIT_GLOBAL_LIMIT` (20/min) globally
    so a misbehaving client cannot flood SQLite writes on repeated ``403``s.
    """

    def __init__(
        self,
        *,
        per_actor_limit: int = DENIED_AUDIT_PER_ACTOR_LIMIT,
        global_limit: int = DENIED_AUDIT_GLOBAL_LIMIT,
        window_s: float = DENIED_AUDIT_WINDOW_S,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create a rate limiter backed by *monotonic*."""
        self._per_actor_limit = per_actor_limit
        self._global_limit = global_limit
        self._window_s = window_s
        self._monotonic = monotonic
        self._global: deque[float] = deque()
        self._by_actor: dict[str, deque[float]] = {}

    def _prune(self, bucket: deque[float], cutoff: float) -> None:
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def allow(self, actor_key: str, *, now: float | None = None) -> bool:
        """Return ``True`` and consume one slot iff within both per-actor and global caps."""
        ts = self._monotonic() if now is None else now
        cutoff = ts - self._window_s
        self._prune(self._global, cutoff)
        if len(self._global) >= self._global_limit:
            return False

        actor_bucket = self._by_actor.get(actor_key)
        if actor_bucket is not None:
            self._prune(actor_bucket, cutoff)
            if not actor_bucket:
                del self._by_actor[actor_key]
                actor_bucket = None
        if actor_bucket is not None and len(actor_bucket) >= self._per_actor_limit:
            return False

        if actor_bucket is None:
            if len(self._by_actor) >= _MAX_TRACKED_ACTORS:
                stale_keys = [
                    key
                    for key, stamps in self._by_actor.items()
                    if not stamps or stamps[-1] <= cutoff
                ]
                for key in stale_keys:
                    del self._by_actor[key]
                if len(self._by_actor) >= _MAX_TRACKED_ACTORS:
                    oldest_key = next(iter(self._by_actor))
                    del self._by_actor[oldest_key]
            actor_bucket = deque()
            self._by_actor[actor_key] = actor_bucket

        self._global.append(ts)
        actor_bucket.append(ts)
        return True


def require_csrf(request: Request) -> None:
    """FastAPI dependency enforcing CSRF checks on unsafe non-Bearer requests (L-5)."""
    verify_csrf(request)


@asynccontextmanager
async def _opportunistic_write(
    auth_writers: async_sessionmaker[AsyncSession],
    *,
    busy_timeout_ms: int = OPPORTUNISTIC_TOUCH_BUSY_TIMEOUT_MS,
) -> AsyncGenerator[AsyncSession]:
    """Run one best-effort auth write with a short SQLite ``busy_timeout``.

    Lowers ``PRAGMA busy_timeout`` on the checked-out driver connection before
    ``BEGIN IMMEDIATE`` so a contending writer never stalls read or ``403``
    responses for the full 5 s default timeout, and restores
    :data:`BUSY_TIMEOUT_MS` before returning the connection to the pool.
    """
    bind = auth_writers.kw.get("bind")
    if not isinstance(bind, AsyncEngine):
        async with write(auth_writers) as session:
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
                async with auth_writers(bind=conn) as session, session.begin():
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


async def _touch_token_opportunistically(
    request: Request, token_id: uuid.UUID, now: datetime
) -> None:
    auth_writers: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "auth_writers", None
    )
    if auth_writers is None:
        return
    try:
        async with _opportunistic_write(auth_writers) as write_db:
            await touch_token_last_used(write_db, token_id, now=now)
    except (ApiError, SQLAlchemyError, SchemaVersionError) as exc:
        logger.debug("auth.touch_token_skipped", error=type(exc).__name__)


async def _touch_session_opportunistically(
    request: Request, session_id: uuid.UUID, now: datetime
) -> None:
    auth_writers: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "auth_writers", None
    )
    if auth_writers is None:
        return
    try:
        async with _opportunistic_write(auth_writers) as write_db:
            await touch_session_last_used(write_db, session_id, now=now)
    except (ApiError, SQLAlchemyError, SchemaVersionError) as exc:
        logger.debug("auth.touch_session_skipped", error=type(exc).__name__)


async def resolve_principal(request: Request) -> Principal:
    """Authenticate *request* without pinning a request-scoped database session (R2).

    *   ``Authorization: Bearer <token>`` bypasses CSRF and verifies via
        :func:`verify_api_token`.
    *   ``Authorization: Basic ...`` is ignored cleanly.
    *   Otherwise applies :func:`verify_csrf` (L-5: unsafe methods without a
        Bearer token require ``X-Silvasonic-Csrf: 1`` and matching origin
        whether or not a cookie is sent), then reads the scheme-appropriate
        session cookie and verifies via :func:`verify_session`.
    *   Closes the short-lived read session immediately before any opportunistic
        ``last_used_at`` write and before returning :class:`Principal`.
    """
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    now = datetime.now(UTC)

    bearer_token = extract_bearer_token(request)
    if bearer_token is not None:
        if len(bearer_token) > _MAX_RAW_CREDENTIAL_LENGTH or not is_valid_utf8(bearer_token):
            raise ApiError(401, "unauthenticated", "Authentication is required.")
        needs_touch = False
        async with sessions() as db:
            principal = await verify_api_token(db, bearer_token, now=now)
            if principal.token_id is not None:
                token_row = await db.get(ApiToken, principal.token_id)
                if token_row is not None and (
                    token_row.last_used_at is None
                    or (now - token_row.last_used_at) >= LAST_USED_TOUCH_INTERVAL
                ):
                    needs_touch = True
        if needs_touch and principal.token_id is not None:
            await _touch_token_opportunistically(request, principal.token_id, now)
        return principal

    # Non-Bearer path: enforce CSRF on unsafe methods before cookie lookup (L-5).
    verify_csrf(request)

    raw_session = read_session_cookie(request)
    if (
        raw_session is None
        or len(raw_session) > _MAX_RAW_CREDENTIAL_LENGTH
        or not is_valid_utf8(raw_session)
    ):
        raise ApiError(401, "unauthenticated", "Authentication is required.")

    needs_touch = False
    async with sessions() as db:
        principal = await verify_session(db, raw_session, now=now)
        if principal.session_id is not None:
            session_row = await db.get(AuthSession, principal.session_id)
            if (
                session_row is not None
                and (now - session_row.last_used_at) >= LAST_USED_TOUCH_INTERVAL
            ):
                needs_touch = True
    if needs_touch and principal.session_id is not None:
        await _touch_session_opportunistically(request, principal.session_id, now)
    return principal


async def _record_denied_audit(
    request: Request,
    principal: Principal,
    requirement: RoleRequirement,
    error: ApiError,
) -> None:
    limiter: DeniedAuditLimiter | None = getattr(request.app.state, "denied_audit_limiter", None)
    if limiter is None:
        limiter = DeniedAuditLimiter()
        request.app.state.denied_audit_limiter = limiter

    actor_key = f"{principal.actor_type}:{principal.actor_id or principal.actor_name or 'unknown'}"
    if not limiter.allow(actor_key):
        return

    auth_writers: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "auth_writers", None
    )
    if auth_writers is None:
        return

    changes: dict[str, object] = {
        "required_role": requirement.role,
        "actual_role": principal.role,
        "reason": error.code,
    }
    if requirement.scope is not None:
        changes["required_scope"] = requirement.scope
    if requirement.session_required:
        changes["session_required"] = True

    raw_target = f"{request.method.upper()} {request.url.path}"
    target_id = (
        f"{raw_target[: DENIED_AUDIT_TARGET_MAX_LEN - 3]}..."
        if len(raw_target) > DENIED_AUDIT_TARGET_MAX_LEN
        else raw_target
    )

    try:
        async with _opportunistic_write(auth_writers) as write_db:
            record_audit(
                write_db,
                actor_type=principal.actor_type,
                actor_id=principal.actor_id,
                actor_name=principal.actor_name,
                action=AUDIT_ACTION_DENIED,
                outcome="denied",
                target_type="endpoint",
                target_id=target_id,
                client_ip=client_ip_from_request(request),
                request_id=getattr(request.state, "request_id", None),
                changes=changes,
            )
    except (ApiError, SQLAlchemyError, SchemaVersionError) as exc:
        logger.warning("auth.denied_audit_write_failed", error=type(exc).__name__)


class RoleRequirement:
    """Callable FastAPI dependency enforcing role rank, optional scope, and session-only rules."""

    def __init__(
        self,
        role: str,
        *,
        scope: str | None = None,
        session_required: bool = False,
    ) -> None:
        """Declare a route's minimum *role*, optional token *scope*, and *session_required* flag."""
        if role not in ROLE_RANK:
            raise ValueError(f"Unknown required role: {role!r}")
        self.role = role
        self.scope = scope
        self.session_required = session_required

    async def __call__(
        self,
        request: Request,
        principal: Principal = Depends(resolve_principal),
    ) -> Principal:
        """Authorize *principal* or record a rate-bounded ``denied`` audit row on 403."""
        try:
            return authorize_principal(
                principal,
                self.role,
                method=request.method,
                scope=self.scope,
                session_required=self.session_required,
            )
        except ApiError as exc:
            if exc.status == 403:
                await _record_denied_audit(request, principal, self, exc)
            raise


def require_role(
    role: str,
    *,
    scope: str | None = None,
    session_required: bool = False,
) -> RoleRequirement:
    """Build a :class:`RoleRequirement` dependency for ``Depends(require_role(...))``."""
    return RoleRequirement(role, scope=scope, session_required=session_required)
