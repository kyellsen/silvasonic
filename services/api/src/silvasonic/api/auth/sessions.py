"""Server-side browser sessions: create, verify, touch, expire and revoke (ADR-0034).

Session lifetime bounds (B1-F11, OWASP ASVS 4.0 L1 V3.3.2):
*   Idle timeout: 14 days without use (:data:`SESSION_IDLE_TTL`).
*   Absolute timeout: 30 days from creation (:data:`SESSION_ABSOLUTE_TTL`).

Only the SHA-256 hex digest of the 256-bit session identifier is persisted in
``sessions.token_hash``; the raw secret is returned once at creation.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from silvasonic.api.auth.crypto import generate_session_token, hash_token
from silvasonic.api.auth.policy import Principal
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.models.auth import AuthSession
from silvasonic.core.database.models.system import User
from silvasonic.core.ids import uuid7
from sqlalchemy import delete, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

#: Session idle expiry (14 days without use).
SESSION_IDLE_TTL = timedelta(days=14)

#: Session absolute expiry (30 days from creation — B1-F11, ASVS L1 V3.3.2).
SESSION_ABSOLUTE_TTL = timedelta(days=30)

#: Minimum interval between opportunistic ``last_used_at`` updates.
LAST_USED_TOUCH_INTERVAL = timedelta(minutes=5)


def effective_session_expiry(row: AuthSession) -> datetime:
    """Return the earlier of the session's absolute and idle expiries."""
    return min(row.expires_at, row.last_used_at + SESSION_IDLE_TTL)


def is_session_expired(row: AuthSession, *, now: datetime | None = None) -> bool:
    """Return ``True`` when *row* has reached or passed its effective expiry."""
    ts = now or datetime.now(UTC)
    return effective_session_expiry(row) <= ts


def create_session(
    db: AsyncSession,
    user: User,
    *,
    auth_method: str = "password",
    user_agent: str | None = None,
    client_ip: str | None = None,
    now: datetime | None = None,
) -> tuple[AuthSession, str]:
    """Stage a new server-side session for *user* and return ``(row, raw_secret)``."""
    ts = now or datetime.now(UTC)
    raw_token, token_hash = generate_session_token()
    row = AuthSession(
        id=uuid7(),
        token_hash=token_hash,
        user_id=user.id,
        auth_method=auth_method,
        created_at=ts,
        last_used_at=ts,
        expires_at=ts + SESSION_ABSOLUTE_TTL,
        user_agent=user_agent,
        client_ip=client_ip,
    )
    db.add(row)
    return row, raw_token


async def verify_session(
    db: AsyncSession,
    raw_token: str,
    *,
    now: datetime | None = None,
) -> Principal:
    """Verify *raw_token* against ``sessions`` and return the authenticated :class:`Principal`."""
    ts = now or datetime.now(UTC)
    token_hash = hash_token(raw_token)
    row = (
        await db.execute(select(AuthSession).where(AuthSession.token_hash == token_hash))
    ).scalar_one_or_none()
    if row is None:
        raise ApiError(401, "unauthenticated", "Authentication is required.")
    if is_session_expired(row, now=ts):
        raise ApiError(401, "unauthenticated", "Session has expired.")

    user = await db.get(User, row.user_id)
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


async def touch_session_last_used(
    db: AsyncSession,
    session_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> bool:
    """Refresh ``last_used_at`` on an active session when the touch interval elapsed.

    Refuses to update an already idle-expired or absolute-expired session so a
    stale touch can never revive an expired session.
    """
    ts = now or datetime.now(UTC)
    row = await db.get(AuthSession, session_id)
    if row is None or is_session_expired(row, now=ts):
        return False
    if (ts - row.last_used_at) < LAST_USED_TOUCH_INTERVAL:
        return False
    row.last_used_at = ts
    return True


async def revoke_session(db: AsyncSession, session_id: uuid.UUID) -> bool:
    """Delete one session row by *session_id*; return ``True`` if a row was removed."""
    result = await db.execute(delete(AuthSession).where(AuthSession.id == session_id))
    assert isinstance(result, CursorResult)
    return int(result.rowcount or 0) > 0


async def revoke_user_sessions(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    keep_session_id: uuid.UUID | None = None,
) -> int:
    """Delete sessions of *user_id* (optionally keeping *keep_session_id*) and return count."""
    stmt = delete(AuthSession).where(AuthSession.user_id == user_id)
    if keep_session_id is not None:
        stmt = stmt.where(AuthSession.id != keep_session_id)
    result = await db.execute(stmt)
    assert isinstance(result, CursorResult)
    return int(result.rowcount or 0)
