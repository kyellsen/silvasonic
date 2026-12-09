"""Sliding-window login and setup throttling across three hashed keys (ADR-0034 §2).

Keys:
* ``account_device``: ``(username, device_id)`` — protects a known browser's
  attempts without letting LAN guessing lock out the station owner's browser.
* ``account``: ``username`` — shared limit for requests without a known device
  cookie, so distributed guessing on the LAN is stopped.
* ``ip``: client IP (only when behind a trusted proxy) — stops volumetric
  guessing from a single network source.

All keys are stored as SHA-256 hashes in ``auth_throttle`` so usernames and
IP addresses are never persisted in plain text in the throttle table.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

from silvasonic.api.auth_crypto import hash_token
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.models.auth import AuthThrottle
from sqlalchemy.ext.asyncio import AsyncSession

#: Sliding window duration in seconds (15 minutes).
WINDOW_S = 15 * 60

#: Maximum failures per scope within :data:`WINDOW_S` before throttling.
LIMITS: dict[str, int] = {
    "account_device": 5,
    "account": 10,
    "ip": 20,
}


def _key_hash(scope: str, identifier: str) -> str:
    return hash_token(f"{scope}:{identifier}")


def _prune(timestamps: list[int], now_s: int) -> list[int]:
    cutoff = now_s - WINDOW_S
    return [ts for ts in timestamps if ts > cutoff]


def _retry_after(timestamps: list[int], limit: int, now_s: int) -> int | None:
    if len(timestamps) < limit:
        return None
    oldest_in_limit = sorted(timestamps)[-limit]
    remaining = (oldest_in_limit + WINDOW_S) - now_s
    return max(1, math.ceil(remaining))


def _keys_to_check(
    username: str,
    *,
    device_id: str | None,
    trusted_ip: str | None,
) -> list[tuple[str, str]]:
    """Return ``(scope, key_hash)`` pairs checked before verifying credentials.

    A browser carrying a ``silvasonic_device`` cookie is checked against its
    own ``account_device`` bucket (plus ``ip`` when behind a trusted proxy),
    never locked out by other devices exhausting the shared ``account`` bucket.
    """
    norm = username.strip().lower()
    keys: list[tuple[str, str]] = []
    if device_id:
        keys.append(("account_device", _key_hash("account_device", f"{norm}:{device_id}")))
    else:
        keys.append(("account", _key_hash("account", norm)))
    if trusted_ip:
        keys.append(("ip", _key_hash("ip", trusted_ip)))
    return keys


def _keys_to_record(
    username: str,
    *,
    device_id: str | None,
    trusted_ip: str | None,
) -> list[tuple[str, str]]:
    """Return ``(scope, key_hash)`` pairs updated on a failed attempt."""
    norm = username.strip().lower()
    keys: list[tuple[str, str]] = [("account", _key_hash("account", norm))]
    if device_id:
        keys.append(("account_device", _key_hash("account_device", f"{norm}:{device_id}")))
    if trusted_ip:
        keys.append(("ip", _key_hash("ip", trusted_ip)))
    return keys


async def check_throttle(
    session: AsyncSession,
    username: str,
    *,
    device_id: str | None,
    trusted_ip: str | None,
    now: datetime | None = None,
) -> None:
    """Raise ``429 rate_limited`` with ``Retry-After`` if any applicable bucket is full."""
    current = now or datetime.now(UTC)
    now_s = int(current.timestamp())
    max_retry: int | None = None

    for scope, key in _keys_to_check(username, device_id=device_id, trusted_ip=trusted_ip):
        row = await session.get(AuthThrottle, key)
        if row is None:
            continue
        if row.locked_until is not None and row.locked_until > current:
            wait = max(1, math.ceil((row.locked_until - current).total_seconds()))
            max_retry = wait if max_retry is None else max(max_retry, wait)
            continue
        recent = _prune(list(row.failure_timestamps), now_s)
        retry = _retry_after(recent, LIMITS[scope], now_s)
        if retry is not None:
            max_retry = retry if max_retry is None else max(max_retry, retry)

    if max_retry is not None:
        raise ApiError(
            429,
            "rate_limited",
            "Too many failed authentication attempts; try again later.",
            headers={"Retry-After": str(max_retry)},
        )


async def record_failure(
    session: AsyncSession,
    username: str,
    *,
    device_id: str | None,
    trusted_ip: str | None,
    now: datetime | None = None,
) -> None:
    """Record one failed authentication attempt in every applicable throttle bucket."""
    current = now or datetime.now(UTC)
    now_s = int(current.timestamp())

    for scope, key in _keys_to_record(username, device_id=device_id, trusted_ip=trusted_ip):
        row = await session.get(AuthThrottle, key)
        if row is None:
            timestamps = [now_s]
            locked_until = (
                current + timedelta(seconds=WINDOW_S) if len(timestamps) >= LIMITS[scope] else None
            )
            session.add(
                AuthThrottle(
                    key_hash=key,
                    scope=scope,
                    failure_timestamps=timestamps,
                    locked_until=locked_until,
                    updated_at=current,
                )
            )
        else:
            timestamps = [*_prune(list(row.failure_timestamps), now_s), now_s]
            retry = _retry_after(timestamps, LIMITS[scope], now_s)
            row.failure_timestamps = timestamps
            row.locked_until = current + timedelta(seconds=retry) if retry is not None else None
            row.updated_at = current


async def clear_device_throttle(
    session: AsyncSession,
    username: str,
    *,
    device_id: str | None,
) -> None:
    """Clear the ``account_device`` bucket after a successful sign-in."""
    if not device_id:
        return
    norm = username.strip().lower()
    key = _key_hash("account_device", f"{norm}:{device_id}")
    row = await session.get(AuthThrottle, key)
    if row is not None:
        await session.delete(row)
