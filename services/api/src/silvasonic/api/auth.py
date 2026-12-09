"""Authentication, authorization, CSRF protection and station token issuance (ADR-0034).

Every non-public operation declares its lowest role in ``docs/api/openapi.yaml``
(``x-required-role``: ``viewer`` | ``operator`` | ``admin``).  Roles are stored
and compared as strings via :data:`ROLE_RANK` so additional roles can be added
later without redesigning the auth layer.
"""

from __future__ import annotations

import os
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import structlog
from fastapi import Depends, Request, Response
from silvasonic.api.auth_crypto import (
    API_TOKEN_PREFIX,
    generate_api_token,
    hash_token,
)
from silvasonic.api.deps import API_PREFIX, get_settings
from silvasonic.api.settings import ApiSettings
from silvasonic.api.writes import write
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.models.auth import ApiToken, AuthSession
from silvasonic.core.database.models.system import User
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = structlog.get_logger()

#: Session cookie name on HTTPS (ADR-0034 §2).
HTTPS_SESSION_COOKIE = "__Host-Http-silvasonic_session"

#: Session cookie name on plain HTTP until ADR-0035 HTTPS is in place (§5.3).
HTTP_SESSION_COOKIE = "silvasonic_session"

#: Long-lived HttpOnly device cookie for login throttle isolation (§2).
DEVICE_COOKIE = "silvasonic_device"

#: Device cookie lifetime (one year).
DEVICE_COOKIE_MAX_AGE_S = 365 * 24 * 60 * 60

#: Session idle expiry (14 days without use).
SESSION_IDLE_TTL = timedelta(days=14)

#: Session absolute expiry (90 days from creation).
SESSION_ABSOLUTE_TTL = timedelta(days=90)

#: Minimum interval between opportunistic ``last_used_at`` updates.
LAST_USED_TOUCH_INTERVAL = timedelta(minutes=5)

#: CSRF header required on unsafe cookie-authenticated requests.
CSRF_HEADER = "X-Silvasonic-Csrf"
CSRF_EXPECTED_VALUE = "1"

#: HTTP methods considered unsafe for CSRF and read-only token scope checks.
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: Ordered role ranks — extensible string enum, never a fixed ``is_admin`` boolean.
ROLE_RANK: dict[str, int] = {
    "public": 0,
    "viewer": 1,
    "operator": 2,
    "admin": 3,
}

#: Station-owned token name issued for the local fleet-agent (ADR-0034 §5.2).
FLEET_AGENT_TOKEN_NAME = "fleet-agent"


def role_allows(actual: str, required: str) -> bool:
    """Return ``True`` if *actual* role satisfies *required* role."""
    actual_rank = ROLE_RANK.get(actual, -1)
    required_rank = ROLE_RANK.get(required, 999)
    return actual_rank >= required_rank


def min_role(first: str, second: str) -> str:
    """Return the lower-privileged of two roles."""
    return first if ROLE_RANK.get(first, -1) <= ROLE_RANK.get(second, -1) else second


def effective_session_expiry(row: AuthSession) -> datetime:
    """Return the earlier of the session's absolute and idle expiries."""
    return min(row.expires_at, row.last_used_at + SESSION_IDLE_TTL)


@dataclass(frozen=True)
class Principal:
    """Authenticated caller resolved from a session cookie or Bearer token."""

    kind: Literal["session", "token"]
    role: str
    owner_type: Literal["user", "station"]
    user_id: uuid.UUID | None = None
    username: str | None = None
    session_id: uuid.UUID | None = None
    token_id: uuid.UUID | None = None
    token_name: str | None = None
    scopes: tuple[str, ...] | None = None
    user: User | None = None

    @property
    def actor_type(self) -> Literal["user", "token"]:
        """Audit actor type corresponding to this principal."""
        return "user" if self.kind == "session" else "token"

    @property
    def actor_id(self) -> str | None:
        """Audit actor identifier (user UUID or token UUID)."""
        if self.kind == "session" and self.user_id is not None:
            return str(self.user_id)
        if self.kind == "token" and self.token_id is not None:
            return str(self.token_id)
        return None

    @property
    def actor_name(self) -> str | None:
        """Human-readable audit actor name (username or token name)."""
        if self.kind == "session":
            return self.username
        return self.token_name


def _is_trusted_proxy(request: Request, settings: ApiSettings) -> bool:
    if not settings.API_TRUSTED_PROXIES or request.client is None:
        return False
    return request.client.host in settings.API_TRUSTED_PROXIES


def is_https_request(request: Request, settings: ApiSettings) -> bool:
    """Whether the client reached the station over HTTPS (ADR-0034 §5.3)."""
    if _is_trusted_proxy(request, settings):
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        if proto:
            return proto == "https"
    return request.url.scheme == "https"


def trusted_client_ip(request: Request, settings: ApiSettings) -> str | None:
    """Client IP from ``X-Forwarded-For`` when behind a trusted proxy, else ``None``."""
    if not _is_trusted_proxy(request, settings):
        return None
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return forwarded or None


def client_ip_for_log(request: Request, settings: ApiSettings) -> str | None:
    """Best-effort client IP for session metadata and audit log entries."""
    forwarded = trusted_client_ip(request, settings)
    if forwarded:
        return forwarded
    return request.client.host if request.client is not None else None


def request_id_of(request: Request) -> str | None:
    """Return the request's ``X-Request-Id`` if middleware attached one."""
    value: object = getattr(request.state, "request_id", None)
    return str(value) if value is not None else request.headers.get("x-request-id")


def session_cookie_name(request: Request, settings: ApiSettings) -> str:
    """Choose ``__Host-Http-silvasonic_session`` on HTTPS or ``silvasonic_session`` on HTTP."""
    return HTTPS_SESSION_COOKIE if is_https_request(request, settings) else HTTP_SESSION_COOKIE


def set_session_cookie(
    response: Response,
    raw_token: str,
    request: Request,
    settings: ApiSettings,
) -> None:
    """Attach the session cookie with ADR-0034 attributes."""
    https = is_https_request(request, settings)
    response.set_cookie(
        key=HTTPS_SESSION_COOKIE if https else HTTP_SESSION_COOKIE,
        value=raw_token,
        httponly=True,
        secure=https,
        samesite="strict",
        path="/",
        max_age=int(SESSION_ABSOLUTE_TTL.total_seconds()),
    )


def clear_session_cookies(response: Response, request: Request, settings: ApiSettings) -> None:
    """Clear both HTTPS and HTTP session cookie names on logout."""
    https = is_https_request(request, settings)
    response.delete_cookie(
        key=HTTP_SESSION_COOKIE,
        path="/",
        httponly=True,
        secure=False,
        samesite="strict",
    )
    if https:
        response.delete_cookie(
            key=HTTPS_SESSION_COOKIE,
            path="/",
            httponly=True,
            secure=True,
            samesite="strict",
        )


def set_device_cookie(
    response: Response,
    device_id: str,
    request: Request,
    settings: ApiSettings,
) -> None:
    """Attach the one-year ``HttpOnly`` device cookie for login throttle isolation."""
    response.set_cookie(
        key=DEVICE_COOKIE,
        value=device_id,
        httponly=True,
        secure=is_https_request(request, settings),
        samesite="lax",
        path="/",
        max_age=DEVICE_COOKIE_MAX_AGE_S,
    )


def _extract_session_cookie(request: Request) -> str | None:
    return request.cookies.get(HTTPS_SESSION_COOKIE) or request.cookies.get(HTTP_SESSION_COOKIE)


def _extract_bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization")
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _check_csrf(request: Request, settings: ApiSettings) -> None:
    """Enforce CSRF defences on unsafe cookie-authenticated requests (ADR-0034 §2)."""
    if request.method.upper() not in UNSAFE_METHODS:
        return
    if request.headers.get(CSRF_HEADER) != CSRF_EXPECTED_VALUE:
        raise ApiError(
            403,
            "csrf_rejected",
            f"Cookie-authenticated unsafe requests require {CSRF_HEADER}: {CSRF_EXPECTED_VALUE}.",
        )
    sec_fetch_site = request.headers.get("sec-fetch-site")
    if sec_fetch_site and sec_fetch_site.strip().lower() not in {"same-origin", "none"}:
        raise ApiError(
            403,
            "csrf_rejected",
            "Cross-site request rejected by Sec-Fetch-Site policy.",
        )
    origin = request.headers.get("origin")
    if origin:
        parsed = urlsplit(origin)
        expected_scheme = "https" if is_https_request(request, settings) else "http"
        expected_host = request.headers.get("host", "").strip().lower()
        if _is_trusted_proxy(request, settings):
            forwarded_host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
            if forwarded_host:
                expected_host = forwarded_host.lower()
        if parsed.scheme.lower() != expected_scheme or parsed.netloc.lower() != expected_host:
            raise ApiError(
                403,
                "csrf_rejected",
                "Cross-origin request rejected by Origin policy.",
            )


async def _authenticate_bearer(
    raw_token: str,
    session: AsyncSession,
    now: datetime,
) -> Principal:
    if not raw_token.startswith(API_TOKEN_PREFIX):
        raise ApiError(401, "unauthenticated", "Authentication is required.")
    token_hash = hash_token(raw_token)
    row = (
        await session.execute(select(ApiToken).where(ApiToken.token_hash == token_hash))
    ).scalar_one_or_none()
    if row is None or row.revoked_at is not None:
        raise ApiError(401, "unauthenticated", "Authentication is required.")
    if row.expires_at is not None and row.expires_at <= now:
        raise ApiError(401, "unauthenticated", "Authentication is required.")

    scopes = tuple(row.scopes) if row.scopes is not None else None
    if row.owner_type == "station":
        return Principal(
            kind="token",
            role=row.role,
            owner_type="station",
            token_id=row.id,
            token_name=row.name,
            scopes=scopes,
        )

    if row.user_id is None:
        raise ApiError(401, "unauthenticated", "Authentication is required.")
    user = await session.get(User, row.user_id)
    if user is None or not user.active:
        raise ApiError(401, "unauthenticated", "Authentication is required.")

    effective_role = min_role(row.role, user.role)
    return Principal(
        kind="token",
        role=effective_role,
        owner_type="user",
        user_id=user.id,
        username=user.username,
        token_id=row.id,
        token_name=row.name,
        scopes=scopes,
        user=user,
    )


async def _authenticate_session(
    raw_token: str,
    session: AsyncSession,
    now: datetime,
) -> Principal:
    token_hash = hash_token(raw_token)
    row = (
        await session.execute(select(AuthSession).where(AuthSession.token_hash == token_hash))
    ).scalar_one_or_none()
    if row is None:
        raise ApiError(401, "unauthenticated", "Authentication is required.")
    if effective_session_expiry(row) <= now:
        raise ApiError(401, "unauthenticated", "Session has expired.")

    user = await session.get(User, row.user_id)
    if user is None or not user.active:
        raise ApiError(401, "unauthenticated", "Authentication is required.")

    return Principal(
        kind="session",
        role=user.role,
        owner_type="user",
        user_id=user.id,
        username=user.username,
        session_id=row.id,
        user=user,
    )


async def _touch_usage(
    request: Request,
    principal: Principal,
    now: datetime,
) -> None:
    """Opportunistically refresh ``last_used_at`` without failing read-only apps."""
    auth_writers: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "auth_writers", None
    )
    if auth_writers is None:
        return
    try:
        async with auth_writers() as db, db.begin():
            if principal.kind == "session" and principal.session_id is not None:
                row = await db.get(AuthSession, principal.session_id)
                if row is not None and (now - row.last_used_at) >= LAST_USED_TOUCH_INTERVAL:
                    row.last_used_at = now
            elif principal.kind == "token" and principal.token_id is not None:
                tok = await db.get(ApiToken, principal.token_id)
                if tok is not None and (
                    tok.last_used_at is None or (now - tok.last_used_at) >= LAST_USED_TOUCH_INTERVAL
                ):
                    tok.last_used_at = now
    except Exception:
        # Never break a request if touching last_used_at hits a busy lock
        log.debug("auth.touch_last_used_skipped")


async def authenticate(
    request: Request,
    settings: Annotated[ApiSettings, Depends(get_settings)],
) -> Principal:
    """Authenticate a request from Bearer token or session cookie.

    Opens its own short-lived read session so it never pins a WAL snapshot
    across a route's write transaction or a streaming response.
    """
    cached: Principal | None = getattr(request.state, "principal", None)
    if cached is not None:
        return cached

    now = datetime.now(UTC)
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    bearer = _extract_bearer_token(request)
    async with sessions() as session:
        if bearer is not None:
            principal = await _authenticate_bearer(bearer, session, now)
            if (
                principal.scopes is not None
                and request.method.upper() in UNSAFE_METHODS
                and "write" not in principal.scopes
            ):
                raise ApiError(
                    403,
                    "forbidden",
                    "This API token is restricted to read-only operations.",
                )
        else:
            cookie = _extract_session_cookie(request)
            if cookie is None:
                raise ApiError(401, "unauthenticated", "Authentication is required.")
            principal = await _authenticate_session(cookie, session, now)
            _check_csrf(request, settings)

    await _touch_usage(request, principal, now)
    request.state.principal = principal
    return principal


class RoleRequirement:
    """FastAPI dependency enforcing a minimum role and optional interactive session."""

    def __init__(self, required_role: str, *, session_required: bool = False) -> None:
        """Store the required role and whether personal API tokens are refused."""
        self.required_role = required_role
        self.session_required = session_required

    async def __call__(
        self,
        principal: Annotated[Principal, Depends(authenticate)],
    ) -> Principal:
        """Authorize *principal* against this requirement."""
        if self.session_required and principal.kind != "session":
            raise ApiError(
                403,
                "session_required",
                "This operation requires an interactive browser session; "
                "API tokens are not accepted.",
            )
        if not role_allows(principal.role, self.required_role):
            raise ApiError(
                403,
                "forbidden",
                f"This operation requires the {self.required_role!r} role.",
            )
        return principal


def require_role(
    role: str,
    *,
    session_required: bool = False,
) -> RoleRequirement:
    """Dependency enforcing minimum role and optional interactive session requirement."""
    return RoleRequirement(role, session_required=session_required)


def get_auth_writers(request: Request) -> async_sessionmaker[AsyncSession]:
    """Return the writable session factory for auth/setup/users/tokens/audit tables."""
    writers: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "auth_writers", None
    )
    if writers is None:
        raise ApiError(
            503,
            "database_unavailable",
            "The station database is not open for authentication writes.",
        )
    return writers


AuthWriters = Annotated[async_sessionmaker[AsyncSession], Depends(get_auth_writers)]

RequireViewer = Annotated[Principal, Depends(require_role("viewer"))]
RequireOperator = Annotated[Principal, Depends(require_role("operator"))]
RequireAdmin = Annotated[Principal, Depends(require_role("admin"))]
RequireViewerSession = Annotated[Principal, Depends(require_role("viewer", session_required=True))]
RequireAdminSession = Annotated[Principal, Depends(require_role("admin", session_required=True))]


class NoStoreAuthMiddleware:
    """Pure ASGI middleware attaching ``Cache-Control: no-store`` to setup/auth responses."""

    _PREFIXES = (f"{API_PREFIX}/setup", f"{API_PREFIX}/auth")

    def __init__(self, app: ASGIApp) -> None:
        """Wrap *app*."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass non-auth requests straight through; add ``Cache-Control: no-store`` on auth."""
        if scope["type"] != "http" or not any(
            scope["path"].startswith(prefix) for prefix in self._PREFIXES
        ):
            await self.app(scope, receive, send)
            return

        async def send_no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_no_store)


def _write_secret_file(path: Path, secret: str) -> None:
    """Atomically write *secret* to *path* with mode ``0600``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".token.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(secret + "\n")
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


async def issue_fleet_agent_token(
    writers: async_sessionmaker[AsyncSession],
    token_path: Path,
) -> None:
    """Issue a fresh station-owned ``viewer`` token for ``fleet-agent`` (ADR-0034 §5.2).

    Replaces any previous station-owned ``fleet-agent`` token in a single
    transaction and writes the secret to *token_path* (mode ``0600``, in tmpfs).
    """
    raw, prefix, token_hash = generate_api_token()
    now = datetime.now(UTC)
    async with write(writers) as db:
        await db.execute(
            delete(ApiToken).where(
                ApiToken.owner_type == "station",
                ApiToken.name == FLEET_AGENT_TOKEN_NAME,
            )
        )
        db.add(
            ApiToken(
                name=FLEET_AGENT_TOKEN_NAME,
                token_hash=token_hash,
                token_prefix=prefix,
                owner_type="station",
                user_id=None,
                role="viewer",
                scopes=["read"],
                created_at=now,
            )
        )
    _write_secret_file(token_path, raw)
    log.info("api.fleet_agent_token_issued", prefix=prefix, path=str(token_path))
