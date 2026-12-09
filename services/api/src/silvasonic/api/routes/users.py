"""Users: account management CRUD (``/users``, ADR-0034).

All mutations require an interactive ``admin`` browser session
(``session_required``); personal API tokens cannot create, alter or delete
accounts.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, cast

from fastapi import APIRouter, Request
from silvasonic.api.audit import record_audit
from silvasonic.api.auth import (
    AuthWriters,
    RequireAdmin,
    RequireAdminSession,
    client_ip_for_log,
    request_id_of,
)
from silvasonic.api.auth_crypto import hash_password, validate_password_policy
from silvasonic.api.deps import Session, Settings
from silvasonic.api.writes import write
from silvasonic.apikit.pagination import SortOrder, fetch_page
from silvasonic.apikit.params import DEFAULT_LIMIT, Cursor, Limit
from silvasonic.apikit.problems import ApiError, invalid_parameter
from silvasonic.core.database.models.auth import AuthSession
from silvasonic.core.database.models.system import User
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas import api as v1
from sqlalchemy import Integer, delete, func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["Users"])

_CREATED_US = type_coerce(User.created_at, Integer)
_USERS_ORDER = SortOrder("created_at", (_CREATED_US, User.id), (False, False), (int, uuid.UUID))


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


async def _active_admin_count(db: AsyncSession) -> int:
    return int(
        (
            await db.execute(
                select(func.count())
                .select_from(User)
                .where(User.role == "admin", User.active.is_(True))
            )
        ).scalar_one()
    )


@router.get("/users", response_model=v1.Page[v1.User])
async def list_users(
    _principal: RequireAdmin,
    session: Session,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
) -> v1.Page[v1.User]:
    """List all local station accounts, paginated."""
    items, next_cursor = await fetch_page(
        session,
        select(User),
        _USERS_ORDER,
        limit=limit,
        cursor=cursor,
        key_of=lambda row: (to_epoch_us(row[0].created_at), row[0].id),
        item_of=lambda row: _user_schema(row[0]),
    )
    return v1.Page(items=items, next_cursor=next_cursor)


@router.post("/users", response_model=v1.User, status_code=201)
async def create_user(
    body: v1.UserCreate,
    principal: RequireAdminSession,
    request: Request,
    writers: AuthWriters,
    settings: Settings,
) -> v1.User:
    """Create a local station account (interactive admin session required)."""
    username = body.username.strip()
    if not username:
        raise invalid_parameter("/username", "missing", "Username must not be empty.")
    validate_password_policy(body.password, username=username, pointer="/password")

    password_hash = hash_password(body.password)
    now = datetime.now(UTC)

    async with write(writers) as db:
        existing = (
            await db.execute(select(User).where(User.username == username))
        ).scalar_one_or_none()
        if existing is not None:
            raise ApiError(409, "conflict", f"Username {username!r} is already taken.")

        user = User(
            id=uuid7(),
            username=username,
            password_hash=password_hash,
            active=True,
            role=body.role,
            display_name=body.display_name,
            language=body.language,
            totp_enabled=False,
            created_at=now,
            updated_at=now,
        )
        db.add(user)
        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=principal.actor_name,
            action="user.created",
            target_type="user",
            target_id=str(user.id),
            outcome="success",
            client_ip=client_ip_for_log(request, settings),
            request_id=request_id_of(request),
            changes={"username": username, "role": body.role},
            occurred_at=now,
        )

    return _user_schema(user)


@router.get("/users/{user_id}", response_model=v1.User)
async def get_user(
    user_id: uuid.UUID,
    _principal: RequireAdmin,
    session: Session,
) -> v1.User:
    """Return one local station account."""
    user = await session.get(User, user_id)
    if user is None:
        raise ApiError(404, "not_found", "User not found.")
    return _user_schema(user)


@router.patch("/users/{user_id}", response_model=v1.User)
async def update_user(
    user_id: uuid.UUID,
    body: v1.UserUpdate,
    principal: RequireAdminSession,
    request: Request,
    writers: AuthWriters,
    settings: Settings,
) -> v1.User:
    """Update role, state, display name, language or reset password (session required)."""
    fields = body.model_fields_set
    if not fields:
        raise invalid_parameter("/", "missing", "Provide at least one field to update.")
    for non_null in ("role", "active", "password"):
        if non_null in fields and getattr(body, non_null) is None:
            raise invalid_parameter(
                f"/{non_null}", "null_not_allowed", f"{non_null!r} cannot be null."
            )

    now = datetime.now(UTC)
    changes: dict[str, Any] = {}

    async with write(writers) as db:
        user = await db.get(User, user_id)
        if user is None:
            raise ApiError(404, "not_found", "User not found.")

        if "password" in fields and body.password is not None:
            validate_password_policy(body.password, username=user.username, pointer="/password")

        new_role = body.role if "role" in fields and body.role is not None else user.role
        new_active = body.active if "active" in fields and body.active is not None else user.active
        removing_admin = (
            user.role == "admin" and user.active and (new_role != "admin" or not new_active)
        )
        if removing_admin and await _active_admin_count(db) <= 1:
            raise ApiError(
                409,
                "conflict",
                "The last active administrator cannot be demoted or deactivated.",
            )

        if "display_name" in fields and user.display_name != body.display_name:
            changes["display_name"] = body.display_name
            user.display_name = body.display_name
        if "language" in fields and user.language != body.language:
            changes["language"] = body.language
            user.language = body.language
        if "role" in fields and body.role is not None and user.role != body.role:
            changes["role"] = body.role
            user.role = body.role
        if "active" in fields and body.active is not None and user.active != body.active:
            changes["active"] = body.active
            user.active = body.active
        if "password" in fields and body.password is not None:
            user.password_hash = hash_password(body.password)
            changes["password_reset"] = True

        user.updated_at = now

        # Invalidate active sessions when deactivated or password reset
        if not user.active or "password_reset" in changes:
            await db.execute(delete(AuthSession).where(AuthSession.user_id == user.id))

        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=principal.actor_name,
            action="user.updated",
            target_type="user",
            target_id=str(user.id),
            outcome="success",
            client_ip=client_ip_for_log(request, settings),
            request_id=request_id_of(request),
            changes=changes or None,
            occurred_at=now,
        )

    return _user_schema(user)


@router.delete("/users/{user_id}", status_code=204)
async def delete_user(
    user_id: uuid.UUID,
    principal: RequireAdminSession,
    request: Request,
    writers: AuthWriters,
    settings: Settings,
) -> None:
    """Delete an account along with its sessions and API tokens (session required)."""
    now = datetime.now(UTC)
    async with write(writers) as db:
        user = await db.get(User, user_id)
        if user is None:
            raise ApiError(404, "not_found", "User not found.")
        if user.role == "admin" and user.active and await _active_admin_count(db) <= 1:
            raise ApiError(
                409,
                "conflict",
                "The last active administrator cannot be deleted.",
            )
        username = user.username
        await db.delete(user)
        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=principal.actor_name,
            action="user.deleted",
            target_type="user",
            target_id=str(user_id),
            outcome="success",
            client_ip=client_ip_for_log(request, settings),
            request_id=request_id_of(request),
            changes={"username": username},
            occurred_at=now,
        )
