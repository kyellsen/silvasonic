"""Personal and station-owned Bearer API tokens (ADR-0034, B1-F12).

Only the SHA-256 hex digest and the 8-character display prefix of each ``sst_``
secret are stored.  Personal tokens accept an optional ``["read"]`` scope
restriction (``None`` = full permissions of the token's role); effective role is
always ``min(token.role, user.role)`` on every verification.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import stat
import tempfile
import uuid
import weakref
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import structlog
from silvasonic.api.auth.crypto import API_TOKEN_PREFIX, generate_api_token, hash_token
from silvasonic.api.auth.policy import (
    ASSIGNABLE_ROLES,
    VALID_TOKEN_SCOPES,
    Principal,
    min_role,
    role_allows,
)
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

#: Maximum personal token name length (matches ``ApiTokenCreate.name`` in OpenAPI).
API_TOKEN_NAME_MAX_LENGTH = 100

#: Per-event-loop lock serializing concurrent ``issue_fleet_agent_token`` calls.
_FLEET_TOKEN_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _fleet_token_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _FLEET_TOKEN_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _FLEET_TOKEN_LOCKS[loop] = lock
    return lock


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
    if not owner.active:
        raise ApiError(403, "forbidden", "Inactive users cannot create API tokens.")
    if role not in ASSIGNABLE_ROLES:
        raise invalid_parameter(
            "/role",
            "invalid_value",
            f"Token role must be one of {sorted(ASSIGNABLE_ROLES)}.",
        )
    if not role_allows(owner.role, role):
        raise ApiError(
            403,
            "forbidden",
            "Cannot create an API token with a higher role than your own.",
        )
    clean_name = name.strip()
    if not clean_name:
        raise invalid_parameter("/name", "missing", "Token name must not be empty.")
    if len(clean_name) > API_TOKEN_NAME_MAX_LENGTH:
        raise invalid_parameter(
            "/name",
            "too_long",
            f"Token name must be at most {API_TOKEN_NAME_MAX_LENGTH} characters long.",
        )
    if expires_at is not None:
        if expires_at.tzinfo is None or expires_at.utcoffset() is None:
            raise invalid_parameter(
                "/expires_at",
                "timezone_required",
                "Token expiry must include a timezone offset.",
            )
        if expires_at <= ts:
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
    """Refresh ``last_used_at`` when unset or at least :data:`LAST_USED_TOUCH_INTERVAL` old.

    Refuses to touch missing, revoked, or expired tokens so deferred touches
    never record usage after revocation or expiry.
    """
    ts = now or datetime.now(UTC)
    row = await db.get(ApiToken, token_id)
    if row is None or row.revoked_at is not None:
        return False
    if row.expires_at is not None and row.expires_at <= ts:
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
    # Filter on user_id directly so SQLite seeks ix_api_tokens_user_id instead of
    # ix_api_tokens_owner_type; CONSTRAINT api_tokens_owner_user guarantees every
    # non-NULL user_id row has owner_type = 'user' (station tokens have NULL user_id).
    result = await db.execute(
        update(ApiToken)
        .where(
            ApiToken.user_id == user_id,
            ApiToken.revoked_at.is_(None),
        )
        .values(revoked_at=ts)
    )
    assert isinstance(result, CursorResult)
    return int(result.rowcount or 0)


def _stage_secret_file(path: Path, secret: str) -> str:
    """Write *secret* to a mode ``0600`` temporary file beside *path* and return its path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".token.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(secret + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return tmp_name


def _restore_secret_file(path: Path, data: bytes, *, mode: int) -> None:
    """Best-effort rollback restore if SQLite ``COMMIT`` fails after ``os.replace``."""
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".token-restore.")
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


async def issue_fleet_agent_token(
    writers: async_sessionmaker[AsyncSession],
    token_path: Path,
    *,
    now: datetime | None = None,
) -> str:
    """Issue a fresh station-owned read-only ``viewer`` token for ``fleet-agent`` (ADR-0034 §5.2).

    Stages the mode ``0600`` secret file beside *token_path* first so an
    unwritable runtime directory fails before any SQLite mutation, then replaces
    the previous station-owned ``fleet-agent`` token and swaps the staged file
    into place while holding both the per-loop lock and SQLite's write lock
    before ``COMMIT``.  If ``os.replace`` fails, SQLite rolls back so any prior
    token remains valid; if ``COMMIT`` fails after swap, the previous file is
    restored.  Returns the raw secret (never logged).
    """
    async with _fleet_token_lock():
        if token_path.is_dir():
            raise IsADirectoryError(
                errno.EISDIR, "Fleet agent token path is a directory", str(token_path)
            )
        raw, prefix, token_hash = generate_api_token()
        ts = now or datetime.now(UTC)
        tmp_name: str | None = _stage_secret_file(token_path, raw)
        prior_bytes: bytes | None = None
        prior_mode = 0o600
        if token_path.is_file() and not token_path.is_symlink():
            with contextlib.suppress(OSError):
                prior_mode = stat.S_IMODE(token_path.stat().st_mode)
                prior_bytes = token_path.read_bytes()
        replaced_on_disk = False
        try:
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
                await db.flush()
                assert tmp_name is not None
                os.replace(tmp_name, token_path)
                tmp_name = None
                replaced_on_disk = True
        except BaseException:
            if tmp_name is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
            if replaced_on_disk:
                if prior_bytes is not None:
                    with contextlib.suppress(OSError):
                        _restore_secret_file(token_path, prior_bytes, mode=prior_mode)
                else:
                    with contextlib.suppress(OSError):
                        token_path.unlink(missing_ok=True)
            raise
    log.info("api.fleet_agent_token_issued", prefix=prefix, path=str(token_path))
    return raw
