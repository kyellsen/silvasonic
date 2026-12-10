"""Personal and station-owned Bearer API tokens (ADR-0034, B1-F12).

Only the SHA-256 hex digest and the 8-character display prefix of each ``sst_``
secret are stored.  Personal tokens accept an optional ``["read"]`` scope
restriction (``None`` = full permissions of the token's role); effective role is
always ``min(token.role, user.role)`` on every verification.
"""

from __future__ import annotations

import os
import tempfile
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import structlog
from silvasonic.api.auth.crypto import API_TOKEN_PREFIX, generate_api_token, hash_token
from silvasonic.api.auth.policy import VALID_TOKEN_SCOPES, Principal, min_role, role_allows
from silvasonic.api.auth.sessions import LAST_USED_TOUCH_INTERVAL
from silvasonic.api.writes import write
from silvasonic.apikit.problems import ApiError, invalid_parameter
from silvasonic.core.database.models.auth import ApiToken
from silvasonic.core.database.models.system import User
from silvasonic.core.ids import uuid7
from sqlalchemy import delete, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

log = structlog.get_logger()

#: Station-owned token name issued for the local fleet-agent (ADR-0034 §5.2).
FLEET_AGENT_TOKEN_NAME = "fleet-agent"


def normalize_token_scopes(scopes: Sequence[str] | None) -> list[str] | None:
    """Validate and normalize optional token scopes (``None`` or ``["read"]``)."""
    if scopes is None:
        return None
    normalized = sorted({scope.strip() for scope in scopes})
    if not normalized or any(scope not in VALID_TOKEN_SCOPES for scope in normalized):
        raise invalid_parameter(
            "/scopes",
            "invalid_value",
            f"Token scopes must be omitted/null or a subset of {sorted(VALID_TOKEN_SCOPES)}.",
        )
    return normalized


def create_personal_token(
    db: AsyncSession,
    owner: User,
    *,
    name: str,
    role: str,
    scopes: Sequence[str] | None = None,
    expires_at: datetime | None = None,
    now: datetime | None = None,
) -> tuple[ApiToken, str]:
    """Stage a new personal API token for *owner* and return ``(row, raw_secret)``."""
    ts = now or datetime.now(UTC)
    if not role_allows(owner.role, role):
        raise ApiError(
            403,
            "forbidden",
            "Cannot create an API token with a higher role than your own.",
        )
    clean_name = name.strip()
    if not clean_name:
        raise invalid_parameter("/name", "missing", "Token name must not be empty.")
    if expires_at is not None and expires_at <= ts:
        raise invalid_parameter(
            "/expires_at",
            "invalid_value",
            "Token expiry must be in the future.",
        )
    clean_scopes = normalize_token_scopes(scopes)

    raw_token, prefix, token_hash = generate_api_token()
    row = ApiToken(
        id=uuid7(),
        name=clean_name,
        token_hash=token_hash,
        token_prefix=prefix,
        owner_type="user",
        user_id=owner.id,
        role=role,
        scopes=clean_scopes,
        created_at=ts,
        expires_at=expires_at,
    )
    db.add(row)
    return row, raw_token


async def verify_api_token(
    db: AsyncSession,
    raw_token: str,
    *,
    now: datetime | None = None,
) -> Principal:
    """Verify a Bearer *raw_token* against ``api_tokens`` and return :class:`Principal`."""
    ts = now or datetime.now(UTC)
    if not raw_token.startswith(API_TOKEN_PREFIX):
        raise ApiError(401, "unauthenticated", "Authentication is required.")

    token_hash = hash_token(raw_token)
    row = (
        await db.execute(select(ApiToken).where(ApiToken.token_hash == token_hash))
    ).scalar_one_or_none()
    if row is None or row.revoked_at is not None:
        raise ApiError(401, "unauthenticated", "Authentication is required.")
    if row.expires_at is not None and row.expires_at <= ts:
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
    user = await db.get(User, row.user_id)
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


async def touch_token_last_used(
    db: AsyncSession,
    token_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> bool:
    """Refresh ``last_used_at`` when unset or at least :data:`LAST_USED_TOUCH_INTERVAL` old."""
    ts = now or datetime.now(UTC)
    row = await db.get(ApiToken, token_id)
    if row is None:
        return False
    if row.last_used_at is not None and (ts - row.last_used_at) < LAST_USED_TOUCH_INTERVAL:
        return False
    row.last_used_at = ts
    return True


async def revoke_api_token(
    db: AsyncSession,
    token_id: uuid.UUID,
    *,
    now: datetime | None = None,
    allow_station: bool = False,
) -> bool:
    """Revoke one API token by *token_id*; station-owned tokens are refused by default."""
    row = await db.get(ApiToken, token_id)
    if row is None:
        return False
    if row.owner_type == "station" and not allow_station:
        raise ApiError(403, "forbidden", "Station-owned tokens cannot be revoked.")
    if row.revoked_at is not None:
        return False
    row.revoked_at = now or datetime.now(UTC)
    return True


async def revoke_user_tokens(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> int:
    """Revoke every active personal API token owned by *user_id* and return the count."""
    ts = now or datetime.now(UTC)
    result = await db.execute(
        update(ApiToken)
        .where(
            ApiToken.owner_type == "user",
            ApiToken.user_id == user_id,
            ApiToken.revoked_at.is_(None),
        )
        .values(revoked_at=ts)
    )
    assert isinstance(result, CursorResult)
    return int(result.rowcount or 0)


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
    *,
    now: datetime | None = None,
) -> str:
    """Issue a fresh station-owned read-only ``viewer`` token for ``fleet-agent`` (ADR-0034 §5.2).

    Replaces any previous station-owned ``fleet-agent`` token in a single
    transaction and writes the secret to *token_path* (mode ``0600``).  Returns
    the raw secret (never logged).
    """
    raw, prefix, token_hash = generate_api_token()
    ts = now or datetime.now(UTC)
    async with write(writers) as db:
        await db.execute(
            delete(ApiToken).where(
                ApiToken.owner_type == "station",
                ApiToken.name == FLEET_AGENT_TOKEN_NAME,
            )
        )
        db.add(
            ApiToken(
                id=uuid7(),
                name=FLEET_AGENT_TOKEN_NAME,
                token_hash=token_hash,
                token_prefix=prefix,
                owner_type="station",
                user_id=None,
                role="viewer",
                scopes=["read"],
                created_at=ts,
            )
        )
    _write_secret_file(token_path, raw)
    log.info("api.fleet_agent_token_issued", prefix=prefix, path=str(token_path))
    return raw
