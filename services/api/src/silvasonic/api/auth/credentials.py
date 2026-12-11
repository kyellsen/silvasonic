"""Atomic password change and admin password reset (ADR-0034, B1-F8).

Both operations perform Argon2id verification/hashing off the event loop and
outside any SQLite transaction, then update ``users.password_hash``, revoke the
user's sessions **and** personal API tokens, and append the ``audit_log`` row
inside a **single** ``BEGIN IMMEDIATE`` write transaction.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from silvasonic.api.auth.audit import record_audit
from silvasonic.api.auth.crypto import (
    hash_password,
    validate_password_policy,
    verify_password,
)
from silvasonic.api.auth.policy import Principal, authorize_principal
from silvasonic.api.auth.sessions import revoke_user_sessions
from silvasonic.api.auth.throttle import revoke_user_trusted_devices
from silvasonic.api.auth.tokens import revoke_user_tokens
from silvasonic.api.writes import write
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.models.system import User
from silvasonic.core.database.session import READ_SNAPSHOT
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def _read_user_snapshot(
    writers: async_sessionmaker[AsyncSession],
    user_id: uuid.UUID,
) -> User | None:
    """Read a user row without taking SQLite's write lock."""
    async with writers() as db:
        await db.connection(execution_options={READ_SNAPSHOT: True})
        return await db.get(User, user_id)


async def change_user_password(
    writers: async_sessionmaker[AsyncSession],
    *,
    user_id: uuid.UUID,
    current_password: str,
    new_password: str,
    keep_session_id: uuid.UUID | None = None,
    client_ip: str | None = None,
    request_id: str | None = None,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Change a user's password and revoke sessions and personal tokens in one transaction (B1-F8).

    Returns ``(sessions_revoked, tokens_revoked)``.
    """
    snapshot = await _read_user_snapshot(writers, user_id)
    if snapshot is None or not snapshot.active:
        raise ApiError(401, "unauthenticated", "Authentication is required.")

    if not await verify_password(snapshot.password_hash, current_password):
        raise ApiError(401, "invalid_credentials", "Current password is incorrect.")

    validate_password_policy(
        new_password,
        username=snapshot.username,
        pointer="/new_password",
    )
    new_hash = await hash_password(new_password)
    ts = now or datetime.now(UTC)

    async with write(writers) as db:
        db_user = await db.get(User, user_id)
        if db_user is None or not db_user.active:
            raise ApiError(401, "unauthenticated", "Authentication is required.")
        if db_user.password_hash != snapshot.password_hash:
            raise ApiError(401, "invalid_credentials", "Current password is incorrect.")

        db_user.password_hash = new_hash
        db_user.updated_at = ts
        sessions_revoked = await revoke_user_sessions(db, user_id, keep_session_id=keep_session_id)
        tokens_revoked = await revoke_user_tokens(db, user_id, now=ts)
        trusted_devices_revoked = await revoke_user_trusted_devices(db, user_id)
        record_audit(
            db,
            actor_type="user",
            actor_id=str(db_user.id),
            actor_name=db_user.username,
            action="auth.password_changed",
            target_type="user",
            target_id=str(db_user.id),
            outcome="success",
            client_ip=client_ip,
            request_id=request_id,
            changes={
                "sessions_revoked": sessions_revoked,
                "tokens_revoked": tokens_revoked,
                "trusted_devices_revoked": trusted_devices_revoked,
            },
            occurred_at=ts,
        )

    return sessions_revoked, tokens_revoked


async def reset_user_password(
    writers: async_sessionmaker[AsyncSession],
    *,
    user_id: uuid.UUID,
    new_password: str,
    actor: Principal,
    client_ip: str | None = None,
    request_id: str | None = None,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Reset *user_id*'s password as an admin and revoke ALL sessions and personal tokens (B1-F8).

    Enforces interactive ``admin`` session authorization on *actor* directly so
    non-admin callers and API tokens cannot bypass authorization outside HTTP.
    Returns ``(sessions_revoked, tokens_revoked)``.
    """
    authorize_principal(actor, "admin", method="PATCH", session_required=True)

    snapshot = await _read_user_snapshot(writers, user_id)
    if snapshot is None:
        raise ApiError(404, "not_found", "User not found.")

    validate_password_policy(
        new_password,
        username=snapshot.username,
        pointer="/password",
    )
    new_hash = await hash_password(new_password)
    ts = now or datetime.now(UTC)

    async with write(writers) as db:
        db_user = await db.get(User, user_id)
        if db_user is None:
            raise ApiError(404, "not_found", "User not found.")

        db_user.password_hash = new_hash
        db_user.updated_at = ts
        sessions_revoked = await revoke_user_sessions(db, user_id, keep_session_id=None)
        tokens_revoked = await revoke_user_tokens(db, user_id, now=ts)
        trusted_devices_revoked = await revoke_user_trusted_devices(db, user_id)
        record_audit(
            db,
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            actor_name=actor.actor_name,
            action="user.password_reset",
            target_type="user",
            target_id=str(db_user.id),
            outcome="success",
            client_ip=client_ip,
            request_id=request_id,
            changes={
                "username": db_user.username,
                "sessions_revoked": sessions_revoked,
                "tokens_revoked": tokens_revoked,
                "trusted_devices_revoked": trusted_devices_revoked,
            },
            occurred_at=ts,
        )

    return sessions_revoked, tokens_revoked
