"""User account CRUD HTTP routes under ``/api/v1/users`` (ADR-0034).

Implements the five administrator-only account management endpoints:

*   ``GET /users`` — ``admin``, cursor-paginated (``created_at ASC, id ASC``),
    never exposing ``password_hash``.
*   ``POST /users`` — ``admin`` with interactive browser session
    (``session_required=True``); validates role and password policy, hashes
    with Argon2id off the event loop before ``BEGIN IMMEDIATE``, inserts user
    and ``user.created`` audit entry, maps username collisions to ``409``.
*   ``GET /users/{user_id}`` — ``admin``, returns ``v1.User`` or ``404``.
*   ``PATCH /users/{user_id}`` — ``admin`` with interactive session, accepts
    ``application/merge-patch+json``; atomically enforces the last usable
    administrator guard using ``usable_admin_clause()``, delegates password
    resets to :func:`reset_user_password`, revokes sessions, personal tokens,
    and ``trusted_devices`` on deactivation, publishes to ``revocation_bus`` on
    deactivation/demotion/password reset, and appends redacted audit rows.
*   ``DELETE /users/{user_id}`` — ``admin`` with interactive session; inside
    one ``BEGIN IMMEDIATE`` transaction checks existence, last usable admin
    (``409 conflict``), and detection reviews (``409 user_has_reviews``,
    preserving review attribution; Q-7 #6); otherwise revokes sessions,
    personal tokens and ``trusted_devices``, deletes the user, appends
    ``user.deleted``, and publishes to ``revocation_bus``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Request, Response
from silvasonic.api.auth.audit import record_audit, record_audit_sync
from silvasonic.api.auth.credentials import reset_user_password
from silvasonic.api.auth.crypto import hash_password, validate_password_policy
from silvasonic.api.auth.deps import require_role
from silvasonic.api.auth.middleware import (
    clear_session_cookie,
    client_ip_from_request,
    is_https_request,
)
from silvasonic.api.auth.policy import ASSIGNABLE_ROLES, ROLE_RANK, Principal, role_allows
from silvasonic.api.auth.revocation import RevocationBus
from silvasonic.api.auth.sessions import (
    SESSION_IDLE_TTL,
    is_session_expired,
    revoke_user_sessions,
)
from silvasonic.api.auth.setup import active_admin_count, usable_admin_clause
from silvasonic.api.auth.throttle import revoke_user_trusted_devices
from silvasonic.api.auth.tokens import revoke_user_tokens
from silvasonic.api.routes.auth import (
    current_utc_time,
    request_id_from_request,
    user_to_schema,
)
from silvasonic.api.writes import write
from silvasonic.apikit.pagination import SortOrder, fetch_page
from silvasonic.apikit.params import DEFAULT_LIMIT, Cursor, Limit
from silvasonic.apikit.problems import ApiError, invalid_parameter, not_found
from silvasonic.core.database.models.auth import AuthSession
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.database.models.system import User
from silvasonic.core.database.session import READ_SNAPSHOT
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas import api as v1
from sqlalchemy import Integer, delete, event, func, select, type_coerce
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session as SyncSession
from sqlalchemy.orm import SessionTransaction

router = APIRouter(prefix="/users", tags=["Users"])

#: Operational ``audit_log`` actions written by ``/users*`` routes.
USERS_OPERATIONAL_AUDIT_ACTIONS: frozenset[str] = frozenset(
    {
        "user.created",
        "user.updated",
        "user.password_reset",
        "user.deleted",
    }
)

_MAX_LANGUAGE_LENGTH = 35
_CREATED_US = type_coerce(User.created_at, Integer())
_USERS_ORDER = SortOrder("users", (_CREATED_US, User.id), (False, False), (int, uuid.UUID))


def _clean_language(value: str | None, *, pointer: str = "/language") -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > _MAX_LANGUAGE_LENGTH:
        raise invalid_parameter(
            pointer,
            "invalid_value",
            f"Language tag must be between 1 and {_MAX_LANGUAGE_LENGTH} characters.",
        )
    return cleaned


def _clean_display_name(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


async def _reverify_admin_session(
    db: AsyncSession,
    principal: Principal,
    *,
    now: datetime,
) -> User:
    """Re-verify the caller's interactive admin session inside ``BEGIN IMMEDIATE``."""
    assert principal.session_id is not None and principal.user_id is not None
    session_row = await db.get(AuthSession, principal.session_id)
    if session_row is None or is_session_expired(session_row, now=now):
        raise ApiError(401, "unauthenticated", "Authentication is required.")
    actor_user = await db.get(User, session_row.user_id)
    if actor_user is None or not actor_user.active:
        raise ApiError(401, "unauthenticated", "Authentication is required.")
    if not role_allows(actor_user.role, "admin"):
        raise ApiError(403, "forbidden", "This operation requires the 'admin' role.")
    return actor_user


async def _is_last_usable_admin(db: AsyncSession, user_id: uuid.UUID) -> bool:
    """Return ``True`` iff *user_id* is the station's only usable administrator."""
    is_usable = (
        await db.execute(select(User.id).where(User.id == user_id, usable_admin_clause()))
    ).scalar_one_or_none() is not None
    if not is_usable:
        return False
    return await active_admin_count(db) <= 1


def _validate_user_patch(body: v1.UserUpdate) -> tuple[set[str], dict[str, Any]]:
    """Validate merge-patch fields of ``UserUpdate`` and return ``(fields_set, non_pw_values)``."""
    fields = set(body.model_fields_set)
    if not fields:
        raise invalid_parameter("", "missing", "Name at least one field to change.")

    if "role" in fields:
        if body.role is None:
            raise invalid_parameter("/role", "null_not_allowed", "Role cannot be null.")
        if body.role not in ASSIGNABLE_ROLES:
            raise invalid_parameter(
                "/role",
                "invalid_value",
                f"Role must be one of {sorted(ASSIGNABLE_ROLES)}.",
            )
    if "active" in fields and body.active is None:
        raise invalid_parameter("/active", "null_not_allowed", "Active flag cannot be null.")
    if "password" in fields and body.password is None:
        raise invalid_parameter("/password", "null_not_allowed", "Password cannot be null.")

    non_pw: dict[str, Any] = {}
    if "display_name" in fields:
        non_pw["display_name"] = _clean_display_name(body.display_name)
    if "language" in fields:
        non_pw["language"] = _clean_language(body.language)
    if "role" in fields:
        assert body.role is not None
        non_pw["role"] = body.role
    if "active" in fields:
        assert body.active is not None
        non_pw["active"] = body.active
    return fields, non_pw


def _apply_non_password_fields(target: User, non_pw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Apply validated non-password updates to *target* and return ``{field: {old, new}}``."""
    diff: dict[str, dict[str, Any]] = {}
    for field in ("display_name", "language", "role", "active"):
        if field not in non_pw:
            continue
        new_value = non_pw[field]
        old_value = getattr(target, field)
        if old_value != new_value:
            setattr(target, field, new_value)
            diff[field] = {"old": old_value, "new": new_value}
    return diff


class _PasswordResetPatchSessionMaker(async_sessionmaker[AsyncSession]):
    """Sessionmaker proxy applying non-password PATCH fields atomically inside reset_user_password.

    :func:`reset_user_password` runs Argon2id off the event loop and then opens
    one ``BEGIN IMMEDIATE`` write transaction that updates ``password_hash``,
    revokes all sessions/tokens/trusted devices, and appends ``user.password_reset``.
    Hooking ``after_begin`` (before revocations run) enforces caller session
    re-verification and the last usable administrator guard; hooking
    ``before_commit`` applies any co-submitted ``UserUpdate`` fields, appends
    ``user.updated`` if needed, and captures the committed ``v1.User`` snapshot
    inside the same single SQLite transaction.
    """

    def __init__(
        self,
        inner: async_sessionmaker[AsyncSession],
        *,
        user_id: uuid.UUID,
        principal: Principal,
        non_pw: dict[str, Any],
        client_ip: str | None,
        request_id: str | None,
        now: datetime,
    ) -> None:
        super().__init__(class_=inner.class_, **inner.kw)
        self._inner = inner
        self._user_id = user_id
        self._principal = principal
        self._non_pw = non_pw
        self._client_ip = client_ip
        self._request_id = request_id
        self._now = now
        self._actor_username: str | None = principal.username
        self._in_write_tx = False
        self.updated_user: v1.User | None = None

    def __call__(self, **local_kw: Any) -> AsyncSession:
        session = self._inner(**local_kw)
        event.listen(session.sync_session, "after_begin", self._on_after_begin)
        event.listen(session.sync_session, "before_commit", self._on_before_commit)
        return session

    def _on_after_begin(
        self,
        _session: SyncSession,
        _transaction: SessionTransaction,
        connection: Connection,
    ) -> None:
        if connection.get_execution_options().get(READ_SNAPSHOT):
            return
        self._in_write_tx = True
        assert self._principal.session_id is not None
        sess_row = connection.execute(
            select(
                AuthSession.user_id,
                AuthSession.expires_at,
                AuthSession.last_used_at,
            ).where(AuthSession.id == self._principal.session_id)
        ).one_or_none()
        if sess_row is None:
            raise ApiError(401, "unauthenticated", "Authentication is required.")
        sess_user_id, expires_at, last_used_at = sess_row
        if min(expires_at, last_used_at + SESSION_IDLE_TTL) <= self._now:
            raise ApiError(401, "unauthenticated", "Authentication is required.")
        actor_row = connection.execute(
            select(User.username, User.role, User.active).where(User.id == sess_user_id)
        ).one_or_none()
        if actor_row is None or not actor_row.active:
            raise ApiError(401, "unauthenticated", "Authentication is required.")
        if not role_allows(actor_row.role, "admin"):
            raise ApiError(403, "forbidden", "This operation requires the 'admin' role.")
        self._actor_username = actor_row.username

        would_drop_admin = (
            "role" in self._non_pw and self._non_pw["role"] != "admin"
        ) or self._non_pw.get("active") is False
        if would_drop_admin:
            is_usable = (
                connection.execute(
                    select(User.id).where(User.id == self._user_id, usable_admin_clause())
                ).scalar_one_or_none()
                is not None
            )
            if is_usable:
                usable_count = int(
                    connection.execute(
                        select(func.count()).select_from(User).where(usable_admin_clause())
                    ).scalar_one()
                )
                if usable_count <= 1:
                    raise ApiError(
                        409,
                        "conflict",
                        "Cannot demote or deactivate the last active administrator.",
                    )

    def _on_before_commit(self, sync_session: SyncSession) -> None:
        if not self._in_write_tx:
            return
        db_user = sync_session.get(User, self._user_id)
        if db_user is None:
            return
        if self._non_pw:
            diff = _apply_non_password_fields(db_user, self._non_pw)
            if diff:
                record_audit_sync(
                    sync_session,
                    actor_type=self._principal.actor_type,
                    actor_id=self._principal.actor_id,
                    actor_name=self._actor_username,
                    action="user.updated",
                    target_type="user",
                    target_id=str(db_user.id),
                    outcome="success",
                    client_ip=self._client_ip,
                    request_id=self._request_id,
                    changes={"username": db_user.username, "fields": diff},
                    occurred_at=self._now,
                )
                sync_session.flush()
        self.updated_user = user_to_schema(db_user)


@router.get(
    "",
    response_model=v1.Page[v1.User],
    dependencies=[Depends(require_role("admin"))],
)
async def list_users(
    request: Request,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
) -> v1.Page[v1.User]:
    """List local accounts ordered by ``created_at ASC, id ASC``."""
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    async with sessions() as db:
        items, next_cursor = await fetch_page(
            db,
            select(User),
            _USERS_ORDER,
            limit=limit,
            cursor=cursor,
            key_of=lambda row: (to_epoch_us(row[0].created_at), row[0].id),
            item_of=lambda row: user_to_schema(row[0]),
        )
    return v1.Page[v1.User](items=items, next_cursor=next_cursor)


@router.post("", status_code=201, response_model=v1.User)
async def create_user(
    body: v1.UserCreate,
    request: Request,
    principal: Annotated[Principal, Depends(require_role("admin", session_required=True))],
) -> v1.User:
    """Create a new local station account."""
    auth_writers: async_sessionmaker[AsyncSession] = request.app.state.auth_writers
    client_ip = client_ip_from_request(request)
    request_id = request_id_from_request(request)
    now = current_utc_time(request)

    clean_username = body.username.strip()
    if not clean_username or len(clean_username) > 64:
        raise invalid_parameter(
            "/username",
            "invalid_value",
            "Username must be between 1 and 64 characters.",
        )
    if body.role not in ASSIGNABLE_ROLES:
        raise invalid_parameter(
            "/role",
            "invalid_value",
            f"Role must be one of {sorted(ASSIGNABLE_ROLES)}.",
        )
    if "language" in body.model_fields_set and body.language is None:
        raise invalid_parameter("/language", "null_not_allowed", "Language cannot be null.")

    clean_display_name = _clean_display_name(body.display_name)
    clean_language = _clean_language(body.language)
    validate_password_policy(body.password, username=clean_username, pointer="/password")

    # Hash off the event loop and outside SQLite's write lock.
    password_hash = await hash_password(body.password)

    try:
        async with write(auth_writers) as db:
            actor_user = await _reverify_admin_session(db, principal, now=now)
            existing = (
                await db.execute(select(User).where(User.username == clean_username))
            ).scalar_one_or_none()
            if existing is not None:
                raise ApiError(
                    409,
                    "conflict",
                    f"Username {clean_username!r} is already taken.",
                )

            new_user = User(
                id=uuid7(),
                username=clean_username,
                password_hash=password_hash,
                role=body.role,
                active=True,
                display_name=clean_display_name,
                language=clean_language,
                totp_enabled=False,
                last_login_at=None,
                created_at=now,
                updated_at=now,
            )
            db.add(new_user)
            await db.flush()

            record_audit(
                db,
                actor_type=principal.actor_type,
                actor_id=principal.actor_id,
                actor_name=actor_user.username,
                action="user.created",
                target_type="user",
                target_id=str(new_user.id),
                outcome="success",
                client_ip=client_ip,
                request_id=request_id,
                changes={
                    "username": new_user.username,
                    "role": new_user.role,
                    "active": new_user.active,
                    "display_name": new_user.display_name,
                    "language": new_user.language,
                },
                occurred_at=now,
            )
            created = user_to_schema(new_user)
    except IntegrityError as exc:
        raise ApiError(
            409,
            "conflict",
            f"Username {clean_username!r} is already taken.",
        ) from exc

    return created


@router.get(
    "/{user_id}",
    response_model=v1.User,
    dependencies=[Depends(require_role("admin"))],
)
async def get_user(
    user_id: uuid.UUID,
    request: Request,
) -> v1.User:
    """Return one local account by ID."""
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    async with sessions() as db:
        user = await db.get(User, user_id)
    if user is None:
        raise not_found("user", user_id)
    return user_to_schema(user)


@router.patch("/{user_id}", response_model=v1.User)
async def update_user(
    user_id: uuid.UUID,
    body: Annotated[v1.UserUpdate, Body(media_type="application/merge-patch+json")],
    request: Request,
    principal: Annotated[Principal, Depends(require_role("admin", session_required=True))],
) -> v1.User:
    """Update role, active flag, profile metadata, or reset the password of an account."""
    auth_writers: async_sessionmaker[AsyncSession] = request.app.state.auth_writers
    revocation_bus: RevocationBus = request.app.state.revocation_bus
    client_ip = client_ip_from_request(request)
    request_id = request_id_from_request(request)
    now = current_utc_time(request)

    fields, non_pw = _validate_user_patch(body)

    if "password" in fields:
        assert body.password is not None
        proxy = _PasswordResetPatchSessionMaker(
            auth_writers,
            user_id=user_id,
            principal=principal,
            non_pw=non_pw,
            client_ip=client_ip,
            request_id=request_id,
            now=now,
        )
        await reset_user_password(
            proxy,
            user_id=user_id,
            new_password=body.password,
            actor=principal,
            client_ip=client_ip,
            request_id=request_id,
            now=now,
        )
        revocation_bus.publish(user_id=user_id)
        if proxy.updated_user is not None:
            return proxy.updated_user
        async with request.app.state.sessions() as db:
            reloaded = await db.get(User, user_id)
        if reloaded is None:
            raise not_found("user", user_id)
        return user_to_schema(reloaded)

    publish_revocation = False
    async with write(auth_writers) as db:
        actor_user = await _reverify_admin_session(db, principal, now=now)
        target = await db.get(User, user_id)
        if target is None:
            raise not_found("user", user_id)

        old_role = target.role
        new_role = str(non_pw.get("role", target.role))
        new_active = bool(non_pw.get("active", target.active))

        if (new_role != "admin" or not new_active) and await _is_last_usable_admin(db, target.id):
            raise ApiError(
                409,
                "conflict",
                "Cannot demote or deactivate the last active administrator.",
            )

        diff = _apply_non_password_fields(target, non_pw)
        deactivating = non_pw.get("active") is False
        demoted = "role" in diff and ROLE_RANK.get(new_role, -1) < ROLE_RANK.get(old_role, -1)

        sessions_revoked = 0
        tokens_revoked = 0
        trusted_devices_revoked = 0
        if deactivating:
            sessions_revoked = await revoke_user_sessions(db, target.id)
            tokens_revoked = await revoke_user_tokens(db, target.id, now=now)
            trusted_devices_revoked = await revoke_user_trusted_devices(db, target.id)

        if diff or sessions_revoked or tokens_revoked or trusted_devices_revoked:
            target.updated_at = now
            audit_changes: dict[str, Any] = {
                "username": target.username,
                "fields": diff,
            }
            if deactivating:
                audit_changes["sessions_revoked"] = sessions_revoked
                audit_changes["tokens_revoked"] = tokens_revoked
                audit_changes["trusted_devices_revoked"] = trusted_devices_revoked
            record_audit(
                db,
                actor_type=principal.actor_type,
                actor_id=principal.actor_id,
                actor_name=actor_user.username,
                action="user.updated",
                target_type="user",
                target_id=str(target.id),
                outcome="success",
                client_ip=client_ip,
                request_id=request_id,
                changes=audit_changes,
                occurred_at=now,
            )

        publish_revocation = deactivating or demoted
        updated = user_to_schema(target)

    if publish_revocation:
        revocation_bus.publish(user_id=user_id)
    return updated


@router.delete("/{user_id}", status_code=204, response_class=Response)
async def delete_user(
    user_id: uuid.UUID,
    request: Request,
    response: Response,
    principal: Annotated[Principal, Depends(require_role("admin", session_required=True))],
) -> None:
    """Delete an account without reviewed detections, revoking its credentials atomically."""
    auth_writers: async_sessionmaker[AsyncSession] = request.app.state.auth_writers
    revocation_bus: RevocationBus = request.app.state.revocation_bus
    client_ip = client_ip_from_request(request)
    request_id = request_id_from_request(request)
    now = current_utc_time(request)

    async with write(auth_writers) as db:
        actor_user = await _reverify_admin_session(db, principal, now=now)
        target = await db.get(User, user_id)
        if target is None:
            raise not_found("user", user_id)

        if await _is_last_usable_admin(db, target.id):
            raise ApiError(
                409,
                "conflict",
                "Cannot delete the last active administrator.",
            )

        # Q-7 #6: an account with reviewed detections is never deleted so review
        # attribution stays intact; the administrator deactivates it instead.
        has_review = (
            await db.execute(select(Detection.id).where(Detection.reviewed_by == user_id).limit(1))
        ).scalar_one_or_none()
        if has_review is not None:
            raise ApiError(
                409,
                "user_has_reviews",
                "Cannot delete an account that has reviewed detections; "
                "deactivate it with PATCH /users/{user_id} instead.",
            )

        deleted_username = target.username
        deleted_role = target.role
        sessions_revoked = await revoke_user_sessions(db, user_id)
        tokens_revoked = await revoke_user_tokens(db, user_id, now=now)
        trusted_devices_revoked = await revoke_user_trusted_devices(db, user_id)

        await db.execute(delete(User).where(User.id == user_id))
        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=actor_user.username,
            action="user.deleted",
            target_type="user",
            target_id=str(user_id),
            outcome="success",
            client_ip=client_ip,
            request_id=request_id,
            changes={
                "username": deleted_username,
                "role": deleted_role,
                "sessions_revoked": sessions_revoked,
                "tokens_revoked": tokens_revoked,
                "trusted_devices_revoked": trusted_devices_revoked,
            },
            occurred_at=now,
        )

    revocation_bus.publish(user_id=user_id)
    if principal.user_id == user_id:
        clear_session_cookie(response, is_https=is_https_request(request))
