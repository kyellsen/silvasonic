"""Auth: sessions, passwords and revocable API tokens (ADR-0034)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Query, Request, Response
from silvasonic.api.audit import record_audit
from silvasonic.api.auth import (
    DEVICE_COOKIE,
    SESSION_ABSOLUTE_TTL,
    AuthWriters,
    RequireViewer,
    RequireViewerSession,
    clear_session_cookies,
    client_ip_for_log,
    effective_session_expiry,
    request_id_of,
    role_allows,
    set_device_cookie,
    set_session_cookie,
    trusted_client_ip,
)
from silvasonic.api.auth_crypto import (
    generate_api_token,
    generate_device_id,
    generate_session_token,
    hash_password,
    needs_rehash,
    validate_password_policy,
    verify_dummy_password,
    verify_password,
)
from silvasonic.api.auth_throttle import check_throttle, clear_device_throttle, record_failure
from silvasonic.api.deps import Session, Settings
from silvasonic.api.writes import write
from silvasonic.apikit.problems import ApiError, invalid_parameter
from silvasonic.core.database.models.auth import ApiToken, AuthSession
from silvasonic.core.database.models.system import SettingsSection, User
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas import api as v1
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["Auth"])

#: Fallback UUID for a station-owned token when ``settings.station.id`` is not seeded yet.
_STATION_FALLBACK_OWNER_ID = uuid.UUID("00000000-0000-0000-0000-000000000000")


def _user_schema(user: User) -> v1.User:
    return v1.User(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        role=cast(v1.Role, user.role),
        active=user.active,
        language=user.language,
        totp_enabled=user.totp_enabled,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
    )


def _session_schema(row: AuthSession, user: User, *, current: bool) -> v1.Session:
    return v1.Session(
        id=row.id,
        user=_user_schema(user),
        auth_method=row.auth_method,
        created_at=row.created_at,
        last_used_at=row.last_used_at,
        expires_at=effective_session_expiry(row),
        current=current,
        client=v1.SessionClient(user_agent=row.user_agent, ip=row.client_ip),
    )


async def _station_owner_id(session: AsyncSession) -> uuid.UUID:
    row = await session.get(SettingsSection, "station")
    if row is not None and isinstance(row.value, dict):
        raw_id = row.value.get("id")
        if isinstance(raw_id, str):
            try:
                return uuid.UUID(raw_id)
            except ValueError:
                pass
    return _STATION_FALLBACK_OWNER_ID


def _token_schema(row: ApiToken, *, station_owner_id: uuid.UUID) -> v1.ApiToken:
    owner_id = row.user_id if row.user_id is not None else station_owner_id
    return v1.ApiToken(
        id=row.id,
        name=row.name,
        role=cast(v1.Role, row.role),
        token_prefix=row.token_prefix,
        owner_id=owner_id,
        created_at=row.created_at,
        expires_at=row.expires_at,
        last_used_at=row.last_used_at,
    )


@router.post("/auth/login", response_model=v1.Session)
async def login(
    body: v1.LoginRequest,
    request: Request,
    response: Response,
    writers: AuthWriters,
    settings: Settings,
) -> v1.Session:
    """Start a server-side session with username and password (ADR-0034 §2)."""
    username = body.username.strip()
    device_id = request.cookies.get(DEVICE_COOKIE)
    trusted_ip = trusted_client_ip(request, settings)
    client_ip = client_ip_for_log(request, settings)
    req_id = request_id_of(request)
    now = datetime.now(UTC)

    async with write(writers) as db:
        await check_throttle(
            db,
            username,
            device_id=device_id,
            trusted_ip=trusted_ip,
            now=now,
        )
        user = (
            await db.execute(select(User).where(User.username == username))
        ).scalar_one_or_none()

    if user is None or not user.active:
        # Run one dummy Argon2id verification to prevent timing-based user enumeration
        verify_dummy_password(body.password)
        async with write(writers) as db:
            await record_failure(
                db,
                username,
                device_id=device_id,
                trusted_ip=trusted_ip,
                now=now,
            )
            record_audit(
                db,
                actor_type="user",
                actor_id=str(user.id) if user is not None else None,
                actor_name=username or None,
                action="auth.login_failed",
                outcome="failed",
                client_ip=client_ip,
                request_id=req_id,
                occurred_at=now,
            )
        raise ApiError(401, "invalid_credentials", "Invalid username or password.")

    if not verify_password(user.password_hash, body.password):
        async with write(writers) as db:
            await record_failure(
                db,
                username,
                device_id=device_id,
                trusted_ip=trusted_ip,
                now=now,
            )
            record_audit(
                db,
                actor_type="user",
                actor_id=str(user.id),
                actor_name=user.username,
                action="auth.login_failed",
                outcome="failed",
                client_ip=client_ip,
                request_id=req_id,
                occurred_at=now,
            )
        raise ApiError(401, "invalid_credentials", "Invalid username or password.")

    new_hash = hash_password(body.password) if needs_rehash(user.password_hash) else None
    raw_session_token, session_hash = generate_session_token()
    new_device_id = device_id or generate_device_id()

    async with write(writers) as db:
        db_user = await db.get(User, user.id)
        if db_user is None or not db_user.active:
            raise ApiError(401, "invalid_credentials", "Invalid username or password.")
        if new_hash is not None:
            db_user.password_hash = new_hash
        db_user.last_login_at = now
        db_user.updated_at = now

        session_row = AuthSession(
            id=uuid7(),
            token_hash=session_hash,
            user_id=db_user.id,
            auth_method="password",
            created_at=now,
            last_used_at=now,
            expires_at=now + SESSION_ABSOLUTE_TTL,
            user_agent=request.headers.get("user-agent"),
            client_ip=client_ip,
        )
        db.add(session_row)
        await clear_device_throttle(db, username, device_id=device_id)
        record_audit(
            db,
            actor_type="user",
            actor_id=str(db_user.id),
            actor_name=db_user.username,
            action="auth.login",
            target_type="session",
            target_id=str(session_row.id),
            outcome="success",
            client_ip=client_ip,
            request_id=req_id,
            occurred_at=now,
        )

    set_session_cookie(response, raw_session_token, request, settings)
    set_device_cookie(response, new_device_id, request, settings)
    return _session_schema(session_row, db_user, current=True)


@router.post("/auth/logout", status_code=204)
async def logout(
    principal: RequireViewer,
    request: Request,
    response: Response,
    writers: AuthWriters,
    settings: Settings,
) -> None:
    """End the current session and clear the session cookie."""
    now = datetime.now(UTC)
    if principal.kind == "session" and principal.session_id is not None:
        async with write(writers) as db:
            row = await db.get(AuthSession, principal.session_id)
            if row is not None:
                await db.delete(row)
            record_audit(
                db,
                actor_type=principal.actor_type,
                actor_id=principal.actor_id,
                actor_name=principal.actor_name,
                action="auth.logout",
                target_type="session",
                target_id=str(principal.session_id),
                outcome="success",
                client_ip=client_ip_for_log(request, settings),
                request_id=request_id_of(request),
                occurred_at=now,
            )
    clear_session_cookies(response, request, settings)


@router.get("/auth/session", response_model=v1.Session)
async def get_current_session(
    principal: RequireViewerSession,
    session: Session,
) -> v1.Session:
    """Return the signed-in user's current session."""
    assert principal.session_id is not None
    row = await session.get(AuthSession, principal.session_id)
    if row is None or principal.user is None:
        raise ApiError(401, "unauthenticated", "Authentication is required.")
    return _session_schema(row, principal.user, current=True)


@router.get("/auth/sessions", response_model=v1.Page[v1.Session])
async def list_sessions(
    principal: RequireViewer,
    session: Session,
) -> v1.Page[v1.Session]:
    """List the signed-in user's active sessions across all devices."""
    if principal.user_id is None or principal.user is None:
        return v1.Page(items=[], next_cursor=None)
    now = datetime.now(UTC)
    rows = (
        (
            await session.execute(
                select(AuthSession)
                .where(AuthSession.user_id == principal.user_id)
                .order_by(AuthSession.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    items = [
        _session_schema(row, principal.user, current=(row.id == principal.session_id))
        for row in rows
        if effective_session_expiry(row) > now
    ]
    return v1.Page(items=items, next_cursor=None)


@router.delete("/auth/sessions/{session_id}", status_code=204)
async def revoke_session(
    session_id: uuid.UUID,
    principal: RequireViewer,
    request: Request,
    writers: AuthWriters,
    settings: Settings,
) -> None:
    """Revoke one session (own session, or any session for an admin)."""
    now = datetime.now(UTC)
    async with write(writers) as db:
        row = await db.get(AuthSession, session_id)
        if row is None:
            raise ApiError(404, "not_found", "Session not found.")
        if row.user_id != principal.user_id and not role_allows(principal.role, "admin"):
            raise ApiError(404, "not_found", "Session not found.")
        await db.delete(row)
        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=principal.actor_name,
            action="auth.session_revoked",
            target_type="session",
            target_id=str(session_id),
            outcome="success",
            client_ip=client_ip_for_log(request, settings),
            request_id=request_id_of(request),
            occurred_at=now,
        )


@router.put("/auth/password", status_code=204)
async def change_password(
    body: v1.PasswordChange,
    principal: RequireViewerSession,
    request: Request,
    writers: AuthWriters,
    settings: Settings,
) -> None:
    """Change the signed-in user's password and end every other session."""
    assert principal.user_id is not None and principal.user is not None
    if not verify_password(principal.user.password_hash, body.current_password):
        raise ApiError(401, "invalid_credentials", "Current password is incorrect.")
    validate_password_policy(
        body.new_password,
        username=principal.username,
        pointer="/new_password",
    )
    new_hash = hash_password(body.new_password)
    now = datetime.now(UTC)

    async with write(writers) as db:
        db_user = await db.get(User, principal.user_id)
        if db_user is None:
            raise ApiError(401, "unauthenticated", "Authentication is required.")
        db_user.password_hash = new_hash
        db_user.updated_at = now
        await db.execute(
            delete(AuthSession).where(
                AuthSession.user_id == principal.user_id,
                AuthSession.id != principal.session_id,
            )
        )
        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=principal.actor_name,
            action="auth.password_changed",
            target_type="user",
            target_id=str(principal.user_id),
            outcome="success",
            client_ip=client_ip_for_log(request, settings),
            request_id=request_id_of(request),
            occurred_at=now,
        )


@router.get("/auth/tokens", response_model=v1.Page[v1.ApiToken])
async def list_api_tokens(
    principal: RequireViewer,
    session: Session,
    owner: Annotated[Literal["me", "all"], Query()] = "me",
) -> v1.Page[v1.ApiToken]:
    """List non-revoked API tokens of the signed-in user (or all tokens for admin)."""
    if owner == "all":
        if not role_allows(principal.role, "admin"):
            raise ApiError(403, "forbidden", "Listing all API tokens requires the 'admin' role.")
        stmt = (
            select(ApiToken)
            .where(ApiToken.revoked_at.is_(None))
            .order_by(ApiToken.created_at.desc())
        )
    else:
        if principal.user_id is None:
            return v1.Page(items=[], next_cursor=None)
        stmt = (
            select(ApiToken)
            .where(
                ApiToken.revoked_at.is_(None),
                ApiToken.owner_type == "user",
                ApiToken.user_id == principal.user_id,
            )
            .order_by(ApiToken.created_at.desc())
        )
    rows = (await session.execute(stmt)).scalars().all()
    station_owner_id = await _station_owner_id(session)
    return v1.Page(
        items=[_token_schema(row, station_owner_id=station_owner_id) for row in rows],
        next_cursor=None,
    )


@router.post("/auth/tokens", response_model=v1.ApiTokenCreated, status_code=201)
async def create_api_token(
    body: v1.ApiTokenCreate,
    principal: RequireViewerSession,
    request: Request,
    writers: AuthWriters,
    settings: Settings,
) -> v1.ApiTokenCreated:
    """Create a personal API token (interactive session required; secret shown once)."""
    assert principal.user_id is not None
    if not role_allows(principal.role, body.role):
        raise ApiError(
            403,
            "forbidden",
            "Cannot create an API token with a higher role than your own.",
        )
    now = datetime.now(UTC)
    if body.expires_at is not None and body.expires_at <= now:
        raise invalid_parameter(
            "/expires_at", "invalid_value", "Token expiry must be in the future."
        )

    name = body.name.strip()
    if not name:
        raise invalid_parameter("/name", "missing", "Token name must not be empty.")

    raw_token, prefix, token_hash = generate_api_token()
    row = ApiToken(
        id=uuid7(),
        name=name,
        token_hash=token_hash,
        token_prefix=prefix,
        owner_type="user",
        user_id=principal.user_id,
        role=body.role,
        scopes=None,
        created_at=now,
        expires_at=body.expires_at,
    )
    async with write(writers) as db:
        db.add(row)
        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=principal.actor_name,
            action="token.created",
            target_type="token",
            target_id=str(row.id),
            outcome="success",
            client_ip=client_ip_for_log(request, settings),
            request_id=request_id_of(request),
            changes={"name": name, "role": body.role},
            occurred_at=now,
        )

    return v1.ApiTokenCreated(
        id=row.id,
        name=row.name,
        role=cast(v1.Role, row.role),
        token_prefix=row.token_prefix,
        owner_id=principal.user_id,
        created_at=row.created_at,
        expires_at=row.expires_at,
        last_used_at=row.last_used_at,
        token=raw_token,
    )


@router.delete("/auth/tokens/{token_id}", status_code=204)
async def revoke_api_token(
    token_id: uuid.UUID,
    principal: RequireViewer,
    request: Request,
    writers: AuthWriters,
    settings: Settings,
) -> None:
    """Revoke a personal API token (own token, or any user token for an admin)."""
    now = datetime.now(UTC)
    async with write(writers) as db:
        row = await db.get(ApiToken, token_id)
        if row is None or row.revoked_at is not None:
            raise ApiError(404, "not_found", "API token not found.")
        if row.owner_type == "station":
            raise ApiError(
                403,
                "forbidden",
                "Station-owned tokens cannot be revoked through the API.",
            )
        if row.user_id != principal.user_id and not role_allows(principal.role, "admin"):
            raise ApiError(404, "not_found", "API token not found.")
        row.revoked_at = now
        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=principal.actor_name,
            action="token.revoked",
            target_type="token",
            target_id=str(token_id),
            outcome="success",
            client_ip=client_ip_for_log(request, settings),
            request_id=request_id_of(request),
            changes={"name": row.name},
            occurred_at=now,
        )
