"""Authentication HTTP routes under ``/api/v1/auth/*`` (ADR-0034).

Implements the nine sign-in, session, password and API token operations:

*   ``POST /auth/login`` — public (CSRF-protected), throttled before Argon2id,
    timing-equalized against account enumeration, re-reads ``User`` under
    ``BEGIN IMMEDIATE``, issues scheme-aware session + ``trusted_devices``
    cookies, and caps failed-auth ``audit_log`` writes globally at 20/min.
*   ``POST /auth/logout`` — interactive session required; deletes current
    session, notifies ``revocation_bus``, clears scheme-matched cookie.
*   ``GET /auth/session`` — interactive session required; returns current
    ``v1.Session``.
*   ``GET /auth/sessions`` — authenticated caller's active sessions (empty for
    station tokens).
*   ``DELETE /auth/sessions/{session_id}`` — revokes own session or any session
    for ``admin``; notifies ``revocation_bus``.
*   ``PUT /auth/password`` — interactive session required; wrong current
    password counts in the ``account`` throttle bucket (L-8); valid change
    atomically revokes other sessions, personal tokens and trusted devices,
    and notifies ``revocation_bus`` while preserving the caller's session.
*   ``GET /auth/tokens`` — ``owner=me|all`` (``all`` requires ``admin`` and
    includes the station token with ``owner_id=None``).
*   ``POST /auth/tokens`` — interactive session required; re-verifies session
    and user under ``BEGIN IMMEDIATE``, enforces role ceiling and ``scopes``.
*   ``DELETE /auth/tokens/{token_id}`` — revokes own token or any personal
    token for ``admin``; refuses station tokens with ``403 forbidden``.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from collections import deque
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import structlog
from fastapi import APIRouter, Depends, Query, Request, Response
from silvasonic.api.auth.audit import AUDIT_ACTION_DENIED, record_audit
from silvasonic.api.auth.credentials import change_user_password
from silvasonic.api.auth.crypto import (
    hash_password,
    is_argon2id_hash,
    needs_rehash,
    verify_dummy_password,
    verify_password,
)
from silvasonic.api.auth.deps import (
    DENIED_AUDIT_TARGET_MAX_LEN,
    OPPORTUNISTIC_TOUCH_BUSY_TIMEOUT_MS,
    DeniedAuditLimiter,
    require_csrf,
    require_role,
)
from silvasonic.api.auth.middleware import (
    clear_session_cookie,
    client_ip_from_request,
    is_https_request,
    read_device_cookie,
    set_device_cookie,
    set_session_cookie,
)
from silvasonic.api.auth.policy import Principal, authorize_principal, role_allows
from silvasonic.api.auth.revocation import RevocationBus
from silvasonic.api.auth.sessions import (
    create_session,
    effective_session_expiry,
    is_session_expired,
    revoke_session,
)
from silvasonic.api.auth.throttle import (
    acquire_login_throttle,
    issue_trusted_device,
    record_throttle_success,
    release_throttle_lease,
    rollback_unjudged_throttle_lease,
)
from silvasonic.api.auth.tokens import create_personal_token, revoke_api_token
from silvasonic.api.writes import write
from silvasonic.apikit.problems import ApiError, invalid_parameter, not_found
from silvasonic.core.database.models.auth import ApiToken, AuthSession, TrustedDevice
from silvasonic.core.database.models.system import User
from silvasonic.core.database.schema import SchemaVersionError
from silvasonic.core.database.session import BUSY_TIMEOUT_MS, READ_SNAPSHOT
from silvasonic.core.schemas import api as v1
from sqlalchemy import delete, event, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import SessionTransaction

logger = structlog.get_logger()

router = APIRouter(prefix="/auth", tags=["Auth"])

#: Maximum failed-auth ``audit_log`` rows written globally per minute (B1-F4).
FAILED_AUTH_AUDIT_GLOBAL_LIMIT = 20

#: Sliding window length in seconds for the global failed-auth audit rate cap.
FAILED_AUTH_AUDIT_WINDOW_S = 60.0

#: Maximum length stored in ``audit_log.actor_name`` for failed-auth events (R2).
MAX_ACTOR_NAME_LENGTH = 64

#: Defensive cap on stored ``User-Agent`` metadata per session row.
MAX_USER_AGENT_LENGTH = 512

#: Operational ``audit_log`` actions written by ``/auth/*`` routes.
AUTH_OPERATIONAL_AUDIT_ACTIONS: frozenset[str] = frozenset(
    {
        "auth.login_succeeded",
        "auth.logout",
        "auth.session_revoked",
        "auth.password_changed",
        "auth.token_created",
        "auth.token_revoked",
    }
)

#: Refusal / failed ``audit_log`` actions written by ``/auth/*`` routes (M-6).
AUTH_REFUSAL_AUDIT_ACTIONS: frozenset[str] = frozenset(
    {
        AUDIT_ACTION_DENIED,
        "auth.login_failed",
        "auth.password_change_failed",
    }
)


class FailedAuthAuditLimiter:
    """In-process sliding-window cap for failed-auth ``audit_log`` rows (B1-F4).

    Bounds persisted failed-auth audit rows (``auth.login_failed``,
    ``auth.setup_failed``, ``auth.password_change_failed``) globally to
    :data:`FAILED_AUTH_AUDIT_GLOBAL_LIMIT` (20/min) on an injectable monotonic
    clock, emitting at most one warning per window while saturated.
    """

    def __init__(
        self,
        *,
        global_limit: int = FAILED_AUTH_AUDIT_GLOBAL_LIMIT,
        window_s: float = FAILED_AUTH_AUDIT_WINDOW_S,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create a global failed-auth audit limiter backed by *monotonic*."""
        self._global_limit = global_limit
        self._window_s = window_s
        self._monotonic = monotonic
        self._timestamps: deque[float] = deque()
        self._last_warned_at: float | None = None

    def allow(self, *, now: float | None = None) -> tuple[bool, bool]:
        """Return ``(allowed, should_warn)`` for one failed-auth audit event."""
        ts = self._monotonic() if now is None else now
        cutoff = ts - self._window_s
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()
        if len(self._timestamps) < self._global_limit:
            self._timestamps.append(ts)
            return True, False
        if self._last_warned_at is None or (ts - self._last_warned_at) >= self._window_s:
            self._last_warned_at = ts
            return False, True
        return False, False


def get_failed_auth_audit_limiter(request: Request) -> FailedAuthAuditLimiter:
    """Return the app-scoped :class:`FailedAuthAuditLimiter`, honoring ``monotonic_clock``."""
    limiter: FailedAuthAuditLimiter | None = getattr(
        request.app.state, "failed_auth_audit_limiter", None
    )
    if limiter is None:
        clock: Callable[[], float] | None = getattr(request.app.state, "monotonic_clock", None)
        limiter = FailedAuthAuditLimiter(monotonic=clock or time.monotonic)
        request.app.state.failed_auth_audit_limiter = limiter
    return limiter


def current_utc_time(request: Request) -> datetime:
    """Return the current UTC time, honoring an injected ``app.state.utc_clock`` in tests."""
    clock: Callable[[], datetime] | None = getattr(request.app.state, "utc_clock", None)
    return clock() if clock is not None else datetime.now(UTC)


def user_agent_from_request(request: Request) -> str | None:
    """Extract a length-bounded ``User-Agent`` header, or ``None`` if absent/blank."""
    raw = request.headers.get("user-agent")
    if raw is None:
        return None
    clean = raw.strip()
    return clean[:MAX_USER_AGENT_LENGTH] if clean else None


def request_id_from_request(request: Request) -> str | None:
    """Return the request's ``X-Request-Id`` value set by ``RequestIdMiddleware``."""
    req_id: str | None = getattr(request.state, "request_id", None)
    return req_id


async def record_failed_auth_audit(
    request: Request,
    *,
    actor_type: str,
    actor_id: str | None,
    actor_name: str | None,
    action: str,
    target_type: str | None = None,
    target_id: str | None = None,
    client_ip: str | None = None,
    request_id: str | None = None,
    changes: dict[str, object] | None = None,
    now: datetime | None = None,
) -> bool:
    """Write a failed-auth ``audit_log`` row iff within the global 20/min cap (B1-F4)."""
    allowed, should_warn = get_failed_auth_audit_limiter(request).allow()
    if not allowed:
        if should_warn:
            logger.warning(
                "auth.failed_audit_rate_limited",
                limit=FAILED_AUTH_AUDIT_GLOBAL_LIMIT,
                window_s=FAILED_AUTH_AUDIT_WINDOW_S,
            )
        return False

    auth_writers: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "auth_writers", None
    )
    if auth_writers is None:
        return False

    truncated_name = actor_name[:MAX_ACTOR_NAME_LENGTH] if actor_name is not None else None
    try:
        async with write(auth_writers) as db:
            record_audit(
                db,
                actor_type=actor_type,
                actor_id=actor_id,
                actor_name=truncated_name,
                action=action,
                target_type=target_type,
                target_id=target_id,
                outcome="failed",
                client_ip=client_ip,
                request_id=request_id,
                changes=changes,
                occurred_at=now,
            )
    except (ApiError, SQLAlchemyError, SchemaVersionError) as exc:
        logger.warning("auth.failed_audit_write_failed", error=type(exc).__name__)
        return False
    return True


@asynccontextmanager
async def _opportunistic_auth_write(
    auth_writers: async_sessionmaker[AsyncSession],
    *,
    busy_timeout_ms: int = OPPORTUNISTIC_TOUCH_BUSY_TIMEOUT_MS,
) -> AsyncGenerator[AsyncSession]:
    """Run one best-effort route-level 403 audit write with a short SQLite ``busy_timeout``."""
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


async def _record_route_denied_audit(
    request: Request,
    principal: Principal,
    *,
    reason: str,
    changes: dict[str, object],
    now: datetime,
) -> None:
    """Record a rate-bounded ``denied`` audit row for route-level 403 refusals (M-6)."""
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

    raw_target = f"{request.method.upper()} {request.url.path}"
    target_id = (
        f"{raw_target[: DENIED_AUDIT_TARGET_MAX_LEN - 3]}..."
        if len(raw_target) > DENIED_AUDIT_TARGET_MAX_LEN
        else raw_target
    )
    try:
        async with _opportunistic_auth_write(auth_writers) as db:
            record_audit(
                db,
                actor_type=principal.actor_type,
                actor_id=principal.actor_id,
                actor_name=principal.actor_name,
                action=AUDIT_ACTION_DENIED,
                outcome="denied",
                target_type="endpoint",
                target_id=target_id,
                client_ip=client_ip_from_request(request),
                request_id=request_id_from_request(request),
                changes={"reason": reason, **changes},
                occurred_at=now,
            )
    except (ApiError, SQLAlchemyError, SchemaVersionError) as exc:
        logger.warning("auth.denied_audit_write_failed", error=type(exc).__name__)


def _as_role(value: str) -> v1.Role:
    if value == "viewer":
        return "viewer"
    if value == "operator":
        return "operator"
    if value == "admin":
        return "admin"
    raise ValueError(f"Unsupported role value: {value!r}")


def _as_token_scopes(scopes: list[str] | None) -> list[v1.TokenScope] | None:
    if scopes is None:
        return None
    narrowed: list[v1.TokenScope] = []
    for scope in scopes:
        if scope == "read":
            narrowed.append("read")
        else:
            raise ValueError(f"Unsupported token scope: {scope!r}")
    return narrowed


def user_to_schema(user: User) -> v1.User:
    """Serialize a :class:`User` ORM row into the contract's ``v1.User``."""
    return v1.User(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        role=_as_role(user.role),
        active=user.active,
        language=user.language,
        totp_enabled=user.totp_enabled,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
    )


def session_to_schema(
    row: AuthSession,
    user: User,
    *,
    current_session_id: uuid.UUID | None,
) -> v1.Session:
    """Serialize an :class:`AuthSession` row and its owner into ``v1.Session``."""
    return v1.Session(
        id=row.id,
        user=user_to_schema(user),
        auth_method=row.auth_method,
        created_at=row.created_at,
        last_used_at=row.last_used_at,
        expires_at=effective_session_expiry(row),
        current=current_session_id is not None and row.id == current_session_id,
        client=v1.SessionClient(user_agent=row.user_agent, ip=row.client_ip),
    )


def token_to_schema(row: ApiToken) -> v1.ApiToken:
    """Serialize an :class:`ApiToken` row into ``v1.ApiToken`` (``owner_id=None`` for station)."""
    return v1.ApiToken(
        id=row.id,
        name=row.name,
        role=_as_role(row.role),
        token_prefix=row.token_prefix,
        owner_id=None if row.owner_type == "station" else row.user_id,
        scopes=_as_token_scopes(row.scopes),
        created_at=row.created_at,
        expires_at=row.expires_at,
        last_used_at=row.last_used_at,
    )


def _invalid_credentials() -> ApiError:
    return ApiError(401, "invalid_credentials", "Invalid username or password.")


@router.post("/login", response_model=v1.Session, dependencies=[Depends(require_csrf)])
async def login(
    body: v1.LoginRequest,
    request: Request,
    response: Response,
) -> v1.Session:
    """Start a browser session with username and password."""
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    auth_writers: async_sessionmaker[AsyncSession] = request.app.state.auth_writers
    client_ip = client_ip_from_request(request)
    user_agent = user_agent_from_request(request)
    request_id = request_id_from_request(request)
    now = current_utc_time(request)
    raw_device_cookie = read_device_cookie(request)
    username = body.username.strip()

    async with sessions() as read_db:
        user_snapshot = (
            await read_db.execute(select(User).where(User.username == username))
        ).scalar_one_or_none()

    active_user_id = (
        user_snapshot.id if (user_snapshot is not None and user_snapshot.active) else None
    )
    try:
        lease = await acquire_login_throttle(
            auth_writers,
            username=username,
            user_id=active_user_id,
            device_cookie=raw_device_cookie,
            client_ip=client_ip,
            allow_device_exemption=True,
            now=now,
        )
    except ApiError as exc:
        if exc.status == 429:
            await record_failed_auth_audit(
                request,
                actor_type="user" if user_snapshot is not None else "system",
                actor_id=str(user_snapshot.id) if user_snapshot is not None else None,
                actor_name=username or None,
                action="auth.login_failed",
                client_ip=client_ip,
                request_id=request_id,
                changes={"reason": "rate_limited"},
                now=now,
            )
        raise

    try:
        if (
            user_snapshot is None
            or not user_snapshot.active
            or not is_argon2id_hash(user_snapshot.password_hash)
        ):
            await verify_dummy_password(body.password)
            verified = False
        else:
            verified = await verify_password(user_snapshot.password_hash, body.password)
    except ApiError as exc:
        if exc.status == 503:
            await rollback_unjudged_throttle_lease(auth_writers, lease, now=now)
        raise

    if not verified or user_snapshot is None:
        await record_failed_auth_audit(
            request,
            actor_type="user" if user_snapshot is not None else "system",
            actor_id=str(user_snapshot.id) if user_snapshot is not None else None,
            actor_name=username or None,
            action="auth.login_failed",
            client_ip=client_ip,
            request_id=request_id,
            changes={"reason": "invalid_credentials"},
            now=now,
        )
        raise _invalid_credentials()

    snapshot_needed_rehash = needs_rehash(user_snapshot.password_hash)
    rehashed_password: str | None = None
    if snapshot_needed_rehash:
        try:
            rehashed_password = await hash_password(body.password)
        except ApiError as exc:
            if exc.status != 503:
                raise

    session_row: AuthSession | None = None
    raw_session_token: str | None = None
    device_cookie: str | None = None
    committed_user: User | None = None
    expected_hash = user_snapshot.password_hash
    allow_reverify_after_rehash = snapshot_needed_rehash

    while True:
        retry_hash: str | None = None
        try:
            async with write(auth_writers) as db:
                db_user = await db.get(User, user_snapshot.id)
                if db_user is None or not db_user.active:
                    break
                if db_user.password_hash != expected_hash:
                    if allow_reverify_after_rehash and is_argon2id_hash(db_user.password_hash):
                        retry_hash = db_user.password_hash
                    else:
                        break
                else:
                    if (
                        rehashed_password is not None
                        and db_user.password_hash == user_snapshot.password_hash
                    ):
                        db_user.password_hash = rehashed_password
                        db_user.updated_at = now
                    db_user.last_login_at = now
                    session_row, raw_session_token = create_session(
                        db,
                        db_user,
                        auth_method="password",
                        user_agent=user_agent,
                        client_ip=client_ip,
                        now=now,
                    )
                    if lease.trusted_device_used:
                        if lease.trusted_device_hash is not None:
                            await db.execute(
                                delete(TrustedDevice).where(
                                    TrustedDevice.token_hash == lease.trusted_device_hash
                                ),
                                execution_options={"synchronize_session": False},
                            )
                    else:
                        await record_throttle_success(db, lease, now=now)
                    _, device_cookie = await issue_trusted_device(db, db_user.id, now=now)
                    record_audit(
                        db,
                        actor_type="user",
                        actor_id=str(db_user.id),
                        actor_name=db_user.username,
                        action="auth.login_succeeded",
                        target_type="session",
                        target_id=str(session_row.id),
                        outcome="success",
                        client_ip=client_ip,
                        request_id=request_id,
                        occurred_at=now,
                    )
                    committed_user = db_user
                    break
        except ApiError as exc:
            if exc.status == 503:
                try:
                    await rollback_unjudged_throttle_lease(auth_writers, lease, now=now)
                except (ApiError, SQLAlchemyError, SchemaVersionError) as rollback_exc:
                    logger.warning(
                        "auth.login_lease_rollback_failed",
                        error=type(rollback_exc).__name__,
                    )
            raise

        if retry_hash is None:
            break
        allow_reverify_after_rehash = False
        try:
            reverified = await verify_password(retry_hash, body.password)
        except ApiError as exc:
            if exc.status == 503:
                await rollback_unjudged_throttle_lease(auth_writers, lease, now=now)
            raise
        if not reverified:
            break
        expected_hash = retry_hash
        rehashed_password = None

    if committed_user is None or session_row is None or raw_session_token is None:
        await record_failed_auth_audit(
            request,
            actor_type="user",
            actor_id=str(user_snapshot.id),
            actor_name=username or None,
            action="auth.login_failed",
            client_ip=client_ip,
            request_id=request_id,
            changes={"reason": "invalid_credentials"},
            now=now,
        )
        raise _invalid_credentials()

    assert device_cookie is not None
    is_https = is_https_request(request)
    set_session_cookie(response, raw_session_token, is_https=is_https)
    set_device_cookie(response, device_cookie, is_https=is_https)
    return session_to_schema(session_row, committed_user, current_session_id=session_row.id)


@router.post("/logout", status_code=204, response_class=Response)
async def logout(
    request: Request,
    response: Response,
    principal: Annotated[Principal, Depends(require_role("viewer", session_required=True))],
) -> None:
    """End the current interactive session and clear its cookie."""
    assert principal.session_id is not None
    auth_writers: async_sessionmaker[AsyncSession] = request.app.state.auth_writers
    revocation_bus: RevocationBus = request.app.state.revocation_bus
    now = current_utc_time(request)

    async with write(auth_writers) as db:
        await revoke_session(db, principal.session_id)
        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=principal.actor_name,
            action="auth.logout",
            target_type="session",
            target_id=str(principal.session_id),
            outcome="success",
            client_ip=client_ip_from_request(request),
            request_id=request_id_from_request(request),
            occurred_at=now,
        )

    revocation_bus.publish(session_id=principal.session_id)
    clear_session_cookie(response, is_https=is_https_request(request))


@router.get("/session", response_model=v1.Session)
async def get_current_session(
    request: Request,
    principal: Annotated[Principal, Depends(require_role("viewer", session_required=True))],
) -> v1.Session:
    """Return the current interactive session and its owner."""
    assert principal.session_id is not None
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    now = current_utc_time(request)

    async with sessions() as db:
        row = await db.get(AuthSession, principal.session_id)
        user = await db.get(User, row.user_id) if row is not None else None

    if row is None or user is None or not user.active or is_session_expired(row, now=now):
        raise ApiError(401, "unauthenticated", "Authentication is required.")

    return session_to_schema(row, user, current_session_id=principal.session_id)


@router.get("/sessions", response_model=v1.Page[v1.Session])
async def list_sessions(
    request: Request,
    principal: Annotated[Principal, Depends(require_role("viewer"))],
) -> v1.Page[v1.Session]:
    """List the signed-in user's active sessions across all devices."""
    if principal.owner_type == "station" or principal.user_id is None:
        return v1.Page[v1.Session](items=[], next_cursor=None)

    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    now = current_utc_time(request)

    async with sessions() as db:
        user = await db.get(User, principal.user_id)
        if user is None or not user.active:
            raise ApiError(401, "unauthenticated", "Authentication is required.")
        rows = (
            (
                await db.execute(
                    select(AuthSession)
                    .where(AuthSession.user_id == principal.user_id)
                    .order_by(AuthSession.created_at.desc(), AuthSession.id.desc())
                )
            )
            .scalars()
            .all()
        )

    items = [
        session_to_schema(row, user, current_session_id=principal.session_id)
        for row in rows
        if not is_session_expired(row, now=now)
    ]
    return v1.Page[v1.Session](items=items, next_cursor=None)


@router.delete("/sessions/{session_id}", status_code=204, response_class=Response)
async def revoke_session_route(
    session_id: uuid.UUID,
    request: Request,
    response: Response,
    principal: Annotated[Principal, Depends(require_role("viewer"))],
) -> None:
    """Revoke one session (own session, or any session for an administrator)."""
    auth_writers: async_sessionmaker[AsyncSession] = request.app.state.auth_writers
    revocation_bus: RevocationBus = request.app.state.revocation_bus
    now = current_utc_time(request)
    is_admin = role_allows(principal.role, "admin")

    async with write(auth_writers) as db:
        target = await db.get(AuthSession, session_id)
        if target is None:
            raise not_found("session", session_id)
        if not is_admin and (
            principal.owner_type != "user"
            or principal.user_id is None
            or target.user_id != principal.user_id
        ):
            raise not_found("session", session_id)
        await revoke_session(db, session_id)
        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=principal.actor_name,
            action="auth.session_revoked",
            target_type="session",
            target_id=str(session_id),
            outcome="success",
            client_ip=client_ip_from_request(request),
            request_id=request_id_from_request(request),
            changes={"target_user_id": str(target.user_id)},
            occurred_at=now,
        )

    revocation_bus.publish(session_id=session_id)
    if principal.session_id == session_id:
        clear_session_cookie(response, is_https=is_https_request(request))


class _RevocationCaptureSessionMaker(async_sessionmaker[AsyncSession]):
    """Sessionmaker proxy capturing exact revoked session/token IDs under ``BEGIN IMMEDIATE``.

    ``change_user_password()`` opens a ``READ_SNAPSHOT`` session first (ignored)
    and then one ``BEGIN IMMEDIATE`` write transaction that deletes other
    sessions and marks active personal tokens revoked.  Capturing their IDs in
    ``after_begin`` inside that write lock yields the exact revoked sets with
    zero extra transactions and zero post-commit database reads.
    """

    def __init__(
        self,
        inner: async_sessionmaker[AsyncSession],
        *,
        user_id: uuid.UUID,
        keep_session_id: uuid.UUID,
    ) -> None:
        super().__init__(class_=inner.class_, **inner.kw)
        self._inner = inner
        self._user_id = user_id
        self._keep_session_id = keep_session_id
        self.captured = False
        self.session_ids: list[uuid.UUID] = []
        self.token_ids: list[uuid.UUID] = []

    def __call__(self, **local_kw: Any) -> AsyncSession:
        session = self._inner(**local_kw)
        event.listen(session.sync_session, "after_begin", self._on_after_begin)
        return session

    def _on_after_begin(
        self,
        _session: Any,
        _transaction: SessionTransaction,
        connection: Connection,
    ) -> None:
        if connection.get_execution_options().get(READ_SNAPSHOT):
            return
        self.session_ids = list(
            connection.execute(
                select(AuthSession.id).where(
                    AuthSession.user_id == self._user_id,
                    AuthSession.id != self._keep_session_id,
                )
            ).scalars()
        )
        self.token_ids = list(
            connection.execute(
                select(ApiToken.id).where(
                    ApiToken.user_id == self._user_id,
                    ApiToken.revoked_at.is_(None),
                )
            ).scalars()
        )
        self.captured = True


@router.put("/password", status_code=204, response_class=Response)
async def change_password(
    body: v1.PasswordChange,
    request: Request,
    principal: Annotated[Principal, Depends(require_role("viewer", session_required=True))],
) -> None:
    """Change the signed-in user's password and revoke other sessions, tokens and devices."""
    assert principal.user_id is not None and principal.session_id is not None
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    auth_writers: async_sessionmaker[AsyncSession] = request.app.state.auth_writers
    revocation_bus: RevocationBus = request.app.state.revocation_bus
    client_ip = client_ip_from_request(request)
    request_id = request_id_from_request(request)
    now = current_utc_time(request)

    async with sessions() as read_db:
        user_row = await read_db.get(User, principal.user_id)
        if user_row is None or not user_row.active:
            raise ApiError(401, "unauthenticated", "Authentication is required.")

    # L-8: wrong current password counts in the shared account throttle bucket
    # (never device-exempted) like an untrusted failed sign-in.
    try:
        lease = await acquire_login_throttle(
            auth_writers,
            username=user_row.username,
            user_id=principal.user_id,
            device_cookie=None,
            client_ip=client_ip,
            allow_device_exemption=False,
            now=now,
        )
    except ApiError as exc:
        if exc.status == 429:
            await record_failed_auth_audit(
                request,
                actor_type=principal.actor_type,
                actor_id=principal.actor_id,
                actor_name=user_row.username,
                action="auth.password_change_failed",
                target_type="user",
                target_id=str(principal.user_id),
                client_ip=client_ip,
                request_id=request_id,
                changes={"reason": "rate_limited"},
                now=now,
            )
        raise

    capturing_writers = _RevocationCaptureSessionMaker(
        auth_writers,
        user_id=principal.user_id,
        keep_session_id=principal.session_id,
    )
    try:
        sessions_revoked, tokens_revoked = await change_user_password(
            capturing_writers,
            user_id=principal.user_id,
            current_password=body.current_password,
            new_password=body.new_password,
            keep_session_id=principal.session_id,
            client_ip=client_ip,
            request_id=request_id,
            now=now,
        )
    except ApiError as exc:
        if exc.status == 401 and exc.code == "invalid_credentials":
            await record_failed_auth_audit(
                request,
                actor_type=principal.actor_type,
                actor_id=principal.actor_id,
                actor_name=user_row.username,
                action="auth.password_change_failed",
                target_type="user",
                target_id=str(principal.user_id),
                client_ip=client_ip,
                request_id=request_id,
                changes={"reason": "invalid_credentials"},
                now=now,
            )
        elif exc.status in (422, 503):
            await rollback_unjudged_throttle_lease(auth_writers, lease, now=now)
        raise

    if capturing_writers.captured:
        for sid in capturing_writers.session_ids:
            revocation_bus.publish(session_id=sid)
        for tid in capturing_writers.token_ids:
            revocation_bus.publish(token_id=tid)
    elif sessions_revoked > 0 or tokens_revoked > 0:
        revocation_bus.publish(user_id=principal.user_id)

    try:
        await release_throttle_lease(auth_writers, lease, now=now)
    except (ApiError, SQLAlchemyError, SchemaVersionError) as exc:
        logger.warning(
            "auth.password_change_lease_release_failed",
            error=type(exc).__name__,
        )


@router.get("/tokens", response_model=v1.Page[v1.ApiToken])
async def list_api_tokens(
    request: Request,
    principal: Annotated[Principal, Depends(require_role("viewer"))],
    owner: Annotated[Literal["me", "all"], Query()] = "me",
) -> v1.Page[v1.ApiToken]:
    """List the caller's non-revoked API tokens, or all non-revoked tokens for ``admin``."""
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    now = current_utc_time(request)

    if owner == "all":
        try:
            authorize_principal(principal, "admin", method="GET")
        except ApiError as exc:
            if exc.status == 403:
                await _record_route_denied_audit(
                    request,
                    principal,
                    reason=exc.code,
                    changes={"required_role": "admin", "actual_role": principal.role},
                    now=now,
                )
            raise
        async with sessions() as db:
            rows = (
                (
                    await db.execute(
                        select(ApiToken)
                        .where(ApiToken.revoked_at.is_(None))
                        .order_by(ApiToken.created_at.desc(), ApiToken.id.desc())
                    )
                )
                .scalars()
                .all()
            )
    else:
        if principal.owner_type == "station" or principal.user_id is None:
            return v1.Page[v1.ApiToken](items=[], next_cursor=None)
        async with sessions() as db:
            rows = (
                (
                    await db.execute(
                        select(ApiToken)
                        .where(
                            ApiToken.user_id == principal.user_id,
                            ApiToken.revoked_at.is_(None),
                        )
                        .order_by(ApiToken.created_at.desc(), ApiToken.id.desc())
                    )
                )
                .scalars()
                .all()
            )

    items = [token_to_schema(row) for row in rows]
    return v1.Page[v1.ApiToken](items=items, next_cursor=None)


@router.post("/tokens", status_code=201, response_model=v1.ApiTokenCreated)
async def create_api_token(
    body: v1.ApiTokenCreate,
    request: Request,
    principal: Annotated[Principal, Depends(require_role("viewer", session_required=True))],
) -> v1.ApiTokenCreated:
    """Create a personal API token; re-verifies session and active user under the write lock."""
    assert principal.session_id is not None and principal.user_id is not None
    auth_writers: async_sessionmaker[AsyncSession] = request.app.state.auth_writers
    client_ip = client_ip_from_request(request)
    request_id = request_id_from_request(request)
    now = current_utc_time(request)

    expires_at_utc: datetime | None = None
    if body.expires_at is not None:
        if body.expires_at.tzinfo is None or body.expires_at.utcoffset() is None:
            raise invalid_parameter(
                "/expires_at",
                "timezone_required",
                "Token expiry must include a timezone offset.",
            )
        try:
            expires_at_utc = body.expires_at.astimezone(UTC)
        except OverflowError as exc:
            raise invalid_parameter(
                "/expires_at",
                "invalid_value",
                "Token expiry is out of the supported UTC date range.",
            ) from exc

    try:
        async with write(auth_writers) as db:
            session_row = await db.get(AuthSession, principal.session_id)
            if session_row is None or is_session_expired(session_row, now=now):
                raise ApiError(401, "unauthenticated", "Authentication is required.")
            db_user = await db.get(User, session_row.user_id)
            if db_user is None or not db_user.active:
                raise ApiError(401, "unauthenticated", "Authentication is required.")

            token_row, raw_token = create_personal_token(
                db,
                db_user,
                name=body.name,
                role=body.role,
                scopes=body.scopes,
                expires_at=expires_at_utc,
                now=now,
            )
            record_audit(
                db,
                actor_type="user",
                actor_id=str(db_user.id),
                actor_name=db_user.username,
                action="auth.token_created",
                target_type="api_token",
                target_id=str(token_row.id),
                outcome="success",
                client_ip=client_ip,
                request_id=request_id,
                changes={
                    "name": token_row.name,
                    "role": token_row.role,
                    "scopes": token_row.scopes,
                    "expires_at": (
                        token_row.expires_at.isoformat()
                        if token_row.expires_at is not None
                        else None
                    ),
                },
                occurred_at=now,
            )
    except ApiError as exc:
        if exc.status == 403:
            await _record_route_denied_audit(
                request,
                principal,
                reason=exc.code,
                changes={"requested_role": body.role, "actual_role": principal.role},
                now=now,
            )
        raise

    return v1.ApiTokenCreated(
        id=token_row.id,
        name=token_row.name,
        role=_as_role(token_row.role),
        token_prefix=token_row.token_prefix,
        owner_id=token_row.user_id,
        scopes=_as_token_scopes(token_row.scopes),
        created_at=token_row.created_at,
        expires_at=token_row.expires_at,
        last_used_at=token_row.last_used_at,
        token=raw_token,
    )


@router.delete("/tokens/{token_id}", status_code=204, response_class=Response)
async def revoke_api_token_route(
    token_id: uuid.UUID,
    request: Request,
    principal: Annotated[Principal, Depends(require_role("viewer"))],
) -> None:
    """Revoke one personal API token; station tokens are always refused with ``403 forbidden``."""
    auth_writers: async_sessionmaker[AsyncSession] = request.app.state.auth_writers
    revocation_bus: RevocationBus = request.app.state.revocation_bus
    now = current_utc_time(request)
    is_admin = role_allows(principal.role, "admin")
    station_forbidden = False

    async with write(auth_writers) as db:
        target = await db.get(ApiToken, token_id)
        if target is None or target.revoked_at is not None:
            raise not_found("api_token", token_id)
        if target.owner_type == "station":
            station_forbidden = True
        else:
            if not is_admin and (
                principal.owner_type != "user"
                or principal.user_id is None
                or target.user_id != principal.user_id
            ):
                raise not_found("api_token", token_id)
            revoked = await revoke_api_token(db, token_id, now=now)
            if not revoked:
                raise not_found("api_token", token_id)
            record_audit(
                db,
                actor_type=principal.actor_type,
                actor_id=principal.actor_id,
                actor_name=principal.actor_name,
                action="auth.token_revoked",
                target_type="api_token",
                target_id=str(token_id),
                outcome="success",
                client_ip=client_ip_from_request(request),
                request_id=request_id_from_request(request),
                changes={
                    "name": target.name,
                    "owner_id": str(target.user_id) if target.user_id is not None else None,
                },
                occurred_at=now,
            )

    if station_forbidden:
        await _record_route_denied_audit(
            request,
            principal,
            reason="forbidden",
            changes={"target_owner_type": "station"},
            now=now,
        )
        raise ApiError(403, "forbidden", "Station-owned tokens cannot be revoked.")

    revocation_bus.publish(token_id=token_id)
