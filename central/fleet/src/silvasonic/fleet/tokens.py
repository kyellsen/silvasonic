"""Station tokens: what a station proves its identity with (ADR-0047 §2.3).

A token is ``sft_`` followed by 32 random bytes.  The server stores its
SHA-256 hash and shows the secret once.  The secret is long and random, so
a plain hash is enough: there is nothing to guess that a slow hash would
protect.  A revoked token is deleted, so an unknown and a revoked one are
the same to the server.
"""

import hashlib
import secrets
import uuid
from datetime import datetime

from silvasonic.core.schemas.fleet import STATION_TOKEN_PREFIX
from silvasonic.fleet import models
from silvasonic.fleet.lifecycle import Lifecycle
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

#: Characters of the secret after ``sft_`` that the server keeps to recognise it.
PREFIX_LENGTH = 4


class RetiredStationError(Exception):
    """Raised when a token is requested for a station whose lifecycle is ``retired``."""


def new_secret() -> str:
    """Return a new token secret: the prefix and 32 random bytes, URL-safe."""
    return STATION_TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_secret(secret: str) -> str:
    """The form in which a secret is stored and looked up."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def prefix_of(secret: str) -> str:
    """The first characters of a secret, enough to recognise it by."""
    return secret[: len(STATION_TOKEN_PREFIX) + PREFIX_LENGTH]


async def create_token(
    session: AsyncSession, name: str, *, now: datetime, station_id: uuid.UUID | None = None
) -> tuple[models.Token, str]:
    """Add a token and return it with its secret.

    Args:
        session: A write session; the caller commits.
        name: Whom the token is for.
        now: The server's time.
        station_id: A known station to bind the token to at once; without
            it, the token's first report binds it, and only to a station the
            server does not know (review finding 6).

    Raises:
        LookupError: If ``station_id`` names no station.
        RetiredStationError: If ``station_id`` names a ``retired`` station.
    """
    if station_id is not None:
        station = await session.get(models.Station, station_id)
        if station is None:
            raise LookupError(station_id)
        if station.lifecycle == Lifecycle.RETIRED.value:
            raise RetiredStationError(station_id)
    secret = new_secret()
    token = models.Token(
        name=name,
        token_hash=hash_secret(secret),
        token_prefix=prefix_of(secret),
        station_id=station_id,
        created_at=now,
        last_used_at=None,
    )
    session.add(token)
    await session.flush()
    return token, secret


async def find_token(session: AsyncSession, secret: str) -> models.Token | None:
    """The token with this secret, or ``None`` for an unknown or revoked one."""
    if not secret.startswith(STATION_TOKEN_PREFIX):
        return None
    result = await session.execute(
        select(models.Token).where(models.Token.token_hash == hash_secret(secret))
    )
    return result.scalar_one_or_none()


async def revoke_token(session: AsyncSession, token_id: uuid.UUID) -> bool:
    """Delete a token; ``False`` if there is none with this id."""
    result = await session.execute(
        delete(models.Token).where(models.Token.id == token_id).returning(models.Token.id)
    )
    return result.first() is not None


async def revoke_station_tokens(session: AsyncSession, station_id: uuid.UUID) -> int:
    """Delete every token bound to ``station_id`` in the current transaction."""
    result = await session.execute(
        delete(models.Token).where(models.Token.station_id == station_id).returning(models.Token.id)
    )
    return len(result.all())
