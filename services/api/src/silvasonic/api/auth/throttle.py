"""Server-verified trusted devices and atomic sliding-window login/setup throttle (ADR-0034 §2).

Security invariants (B1-F3, B1-F4, B1-F10, Q-7 #3, L-3):
*   **Only allowlisted crypto primitives:** delegates to :mod:`silvasonic.api.auth.crypto`
    (``secrets.token_bytes(32)`` + ``hashlib.sha256``). Zero reuse of
    ``SILVASONIC_ENCRYPTION_KEY`` and zero HMAC/custom primitives.
*   **Server-verified device trust (``trusted_devices``, Q-7 #3):** a browser
    presenting a valid, unexpired ``silvasonic_device`` cookie for the target
    user skips BOTH the shared ``account`` bucket AND the ``ip`` bucket so LAN
    attackers behind NAT or rootless Podman ``rootlessport`` cannot lock out
    the owner.  Consecutive failed sign-ins increment
    ``trusted_devices.failed_attempts`` inside the same ``BEGIN IMMEDIATE``
    transaction, and the tenth consecutive failure deletes the row so the
    browser falls back to the ordinary buckets.  A successful sign-in resets
    ``failed_attempts`` to 0.
*   **No ``account_device`` rows:** missing, forged, expired, or wrong-user
    cookies never create or modify ``trusted_devices`` rows and never create
    ``account_device`` rows in ``auth_throttle``; they fall straight through to
    ``account`` (and ``ip`` when a trusted proxy supplies a client IP).
*   **Atomic check + record (B1-F10):** slot checks and failure/slot accounting
    execute in **one** SQLite ``BEGIN IMMEDIATE`` transaction before Argon2id
    runs, so N concurrent guesses can never race past the per-window cap.
*   **Rotating-username storage bound (B1-F4):** at most
    :data:`NEW_ACCOUNT_KEY_BUDGET` (63) distinct new untrusted ``account`` rows
    are created per 15-minute window; excess untrusted attempts fall back to one
    shared overflow bucket (at most 64 rows total) returning ``429`` equally for
    known and unknown usernames without an enumeration oracle, while verified
    ``trusted_devices`` remain immune.
"""

from __future__ import annotations

import contextlib
import threading
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from silvasonic.api.auth.crypto import (
    constant_time_equal,
    generate_device_id,
    hash_token,
    is_valid_utf8,
)
from silvasonic.api.writes import write
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.models.auth import AuthThrottle, TrustedDevice
from silvasonic.core.database.models.system import User
from sqlalchemy import delete, func, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session as SyncSession

#: Lifetime of a server-issued ``silvasonic_device`` cookie (ADR-0034 §2).
TRUSTED_DEVICE_TTL = timedelta(days=365)

#: Maximum newest trusted devices retained per user account.
TRUSTED_DEVICE_MAX_PER_USER = 32

#: Consecutive failed sign-ins on a verified device before its row is deleted (Q-7 #3).
TRUSTED_DEVICE_MAX_FAILURES = 10

#: Defensive raw length cap on untrusted incoming cookie strings before hashing.
TRUSTED_DEVICE_COOKIE_MAX_LENGTH = 256

#: Sliding throttle window duration (15 minutes).
THROTTLE_WINDOW = timedelta(minutes=15)
_THROTTLE_WINDOW_S = int(THROTTLE_WINDOW.total_seconds())

#: Shared per-account failure limit per 15-minute window (untrusted browsers).
ACCOUNT_LIMIT = 10

#: Per-client-IP failure limit per 15-minute window (checked only when client IP is known).
IP_LIMIT = 20

#: Logical setup identifier for ``POST /setup`` throttling (never device-exempted).
SETUP_SCOPE_KEY = "__setup__"

#: Setup claim failure limits per 15-minute window (20 per IP / 30 global fallback).
SETUP_IP_LIMIT = 20
SETUP_GLOBAL_LIMIT = 30

#: Maximum distinct new untrusted ``account`` rows inserted per 15-minute window (B1-F4).
#: Plus 1 shared overflow row = at most 64 rows in ``auth_throttle``.
NEW_ACCOUNT_KEY_BUDGET = 63

#: Failure cap on the shared rotating-username overflow bucket per 15-minute window.
ACCOUNT_OVERFLOW_LIMIT = 10

#: Maximum distinct engine/DB budget entries retained in-process.
_MAX_TRACKED_BUDGETS = 128


class _NewAccountKeyBudget:
    """Rolling 15-minute budget bounding newly inserted untrusted ``account`` rows (B1-F4)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._timestamps: deque[int] = deque()

    def _evict_locked(self, now_s: int, window_s: int) -> None:
        cutoff = now_s - window_s
        future_cutoff = now_s + window_s
        while self._timestamps and (
            self._timestamps[0] <= cutoff or self._timestamps[0] > future_cutoff
        ):
            self._timestamps.popleft()

    def has_capacity(self, now_s: int, window_s: int, limit: int) -> bool:
        with self._lock:
            self._evict_locked(now_s, window_s)
            return len(self._timestamps) < limit

    def record(self, now_s: int, window_s: int) -> None:
        with self._lock:
            self._evict_locked(now_s, window_s)
            self._timestamps.append(now_s)

    def undo_last(self, ts_s: int) -> None:
        with self._lock:
            if self._timestamps and self._timestamps[-1] == ts_s:
                self._timestamps.pop()


_BUDGETS_LOCK = threading.Lock()
_ACCOUNT_BUDGETS: OrderedDict[object, _NewAccountKeyBudget] = OrderedDict()


def _budget_key(writers: async_sessionmaker[AsyncSession]) -> object:
    bind = writers.kw.get("bind")
    url = getattr(bind, "url", None)
    database = getattr(url, "database", None)
    if isinstance(database, str) and database and database != ":memory:":
        return str(Path(database).resolve())
    return id(bind if bind is not None else writers)


def _budget_for_writers(writers: async_sessionmaker[AsyncSession]) -> _NewAccountKeyBudget:
    key = _budget_key(writers)
    with _BUDGETS_LOCK:
        budget = _ACCOUNT_BUDGETS.get(key)
        if budget is None:
            budget = _NewAccountKeyBudget()
            _ACCOUNT_BUDGETS[key] = budget
            while len(_ACCOUNT_BUDGETS) > _MAX_TRACKED_BUDGETS:
                _ACCOUNT_BUDGETS.popitem(last=False)
        else:
            _ACCOUNT_BUDGETS.move_to_end(key)
        return budget


def reset_throttle_budgets() -> None:
    """Clear in-process rotating-username throttle budgets (for tests)."""
    with _BUDGETS_LOCK:
        _ACCOUNT_BUDGETS.clear()


@dataclass(frozen=True)
class ThrottleLease:
    """Outcome of an atomic throttle acquisition prior to credential verification."""

    trusted_device_used: bool
    trusted_device_deleted: bool = False
    trusted_device_hash: str | None = None
    trusted_device_user_id: uuid.UUID | None = None
    trusted_device_created_at: datetime | None = None
    trusted_device_expires_at: datetime | None = None
    trusted_device_credential_digest: str | None = None
    recorded_keys: tuple[str, ...] = ()
    slot_ts_s: int = 0


def _normalize_key_part(value: str) -> str:
    clean = value.strip().lower()[:256]
    return clean.encode("utf-8", errors="replace").decode("utf-8")


def _account_key_hash(username: str) -> str:
    return hash_token(f"account:{_normalize_key_part(username)}")


def _account_overflow_key_hash() -> str:
    return hash_token("account:__overflow__")


def _ip_key_hash(client_ip: str) -> str:
    return hash_token(f"ip:{_normalize_key_part(client_ip)}")


def _setup_global_key_hash() -> str:
    return hash_token(f"setup:global:{SETUP_SCOPE_KEY}")


def _setup_ip_key_hash(client_ip: str) -> str:
    return hash_token(f"setup:ip:{SETUP_SCOPE_KEY}:{_normalize_key_part(client_ip)}")


def _active_timestamps(row: AuthThrottle | None, *, now_s: int, window_s: int) -> list[int]:
    if row is None or not row.failure_timestamps:
        return []
    cutoff = now_s - window_s
    future_cutoff = now_s + window_s
    return sorted(
        t
        for t in row.failure_timestamps
        if isinstance(t, int) and not isinstance(t, bool) and cutoff < t <= future_cutoff
    )


def _retry_after_if_throttled(
    active: list[int],
    *,
    now_s: int,
    window_s: int,
    limit: int,
) -> int | None:
    if len(active) < limit:
        return None
    oldest = active[0]
    return max(1, (oldest + window_s) - now_s)


def _record_bucket_slot(
    db: AsyncSession,
    *,
    key_hash: str,
    scope: str,
    row: AuthThrottle | None,
    active: list[int],
    now: datetime,
    now_s: int,
    window_s: int,
    limit: int,
) -> None:
    updated = [*active, now_s]
    locked_until = (
        datetime.fromtimestamp(updated[0] + window_s, tz=UTC) if len(updated) >= limit else None
    )
    if row is None:
        db.add(
            AuthThrottle(
                key_hash=key_hash,
                scope=scope,
                failure_timestamps=updated,
                locked_until=locked_until,
                updated_at=now,
            )
        )
    else:
        row.failure_timestamps = updated
        row.locked_until = locked_until
        row.updated_at = now


async def _get_valid_trusted_device(
    db: AsyncSession,
    raw_cookie: str | None,
    user_id: uuid.UUID | None,
    *,
    now: datetime,
) -> TrustedDevice | None:
    if (
        raw_cookie is None
        or user_id is None
        or not raw_cookie
        or len(raw_cookie) > TRUSTED_DEVICE_COOKIE_MAX_LENGTH
        or not is_valid_utf8(raw_cookie)
    ):
        return None
    token_hash = hash_token(raw_cookie)
    row = await db.get(TrustedDevice, token_hash)
    if row is None or row.user_id != user_id or row.expires_at <= now:
        return None
    return row


async def issue_trusted_device(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    now: datetime | None = None,
    ttl: timedelta = TRUSTED_DEVICE_TTL,
    max_per_user: int = TRUSTED_DEVICE_MAX_PER_USER,
) -> tuple[TrustedDevice, str]:
    """Issue a 256-bit trusted device cookie for *user_id* and enforce the per-user device cap.

    Stores only the SHA-256 hex digest in ``trusted_devices`` and returns
    ``(row, raw_cookie)``.
    """
    if max_per_user < 1:
        raise ValueError("max_per_user must be at least 1")
    ts = now or datetime.now(UTC)
    raw_cookie = generate_device_id()
    token_hash = hash_token(raw_cookie)
    row = TrustedDevice(
        token_hash=token_hash,
        user_id=user_id,
        failed_attempts=0,
        created_at=ts,
        expires_at=ts + ttl,
    )
    db.add(row)
    await db.flush()

    existing_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(TrustedDevice)
                .where(TrustedDevice.user_id == user_id)
            )
        ).scalar_one()
    )
    excess = existing_count - max_per_user
    if excess > 0:
        await db.execute(
            delete(TrustedDevice).where(
                TrustedDevice.token_hash.in_(
                    select(TrustedDevice.token_hash)
                    .where(
                        TrustedDevice.user_id == user_id,
                        TrustedDevice.token_hash != token_hash,
                    )
                    .order_by(TrustedDevice.created_at.asc())
                    .limit(excess)
                )
            ),
            execution_options={"synchronize_session": False},
        )
    return row, raw_cookie


async def verify_trusted_device(
    db: AsyncSession,
    raw_cookie: str | None,
    user_id: uuid.UUID | None,
    *,
    now: datetime | None = None,
) -> str | None:
    """Return the stored ``token_hash`` iff *raw_cookie* matches an unexpired row for *user_id*."""
    ts = now or datetime.now(UTC)
    row = await _get_valid_trusted_device(db, raw_cookie, user_id, now=ts)
    return row.token_hash if row is not None else None


async def revoke_user_trusted_devices(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Delete all ``trusted_devices`` rows owned by *user_id* and return the count."""
    result = await db.execute(
        delete(TrustedDevice).where(TrustedDevice.user_id == user_id),
        execution_options={"synchronize_session": False},
    )
    assert isinstance(result, CursorResult)
    return max(0, int(result.rowcount or 0))


def revoke_user_trusted_devices_sync(db: SyncSession, user_id: uuid.UUID) -> int:
    """Synchronously delete all ``trusted_devices`` rows owned by *user_id* (for CLI recovery)."""
    result = db.execute(
        delete(TrustedDevice).where(TrustedDevice.user_id == user_id),
        execution_options={"synchronize_session": False},
    )
    assert isinstance(result, CursorResult)
    return max(0, int(result.rowcount or 0))


async def clear_setup_throttle(db: AsyncSession) -> int:
    """Delete all ``__setup__`` throttle rows (global and per-IP) and return the count."""
    result = await db.execute(
        delete(AuthThrottle).where(AuthThrottle.scope == "setup"),
        execution_options={"synchronize_session": False},
    )
    assert isinstance(result, CursorResult)
    return max(0, int(result.rowcount or 0))


def clear_setup_throttle_sync(db: SyncSession) -> int:
    """Synchronously delete all ``__setup__`` throttle rows inside a recovery transaction (L-3)."""
    result = db.execute(
        delete(AuthThrottle).where(AuthThrottle.scope == "setup"),
        execution_options={"synchronize_session": False},
    )
    assert isinstance(result, CursorResult)
    return max(0, int(result.rowcount or 0))


async def acquire_login_throttle(
    writers: async_sessionmaker[AsyncSession],
    *,
    username: str,
    user_id: uuid.UUID | None = None,
    device_cookie: str | None = None,
    client_ip: str | None = None,
    allow_device_exemption: bool = True,
    now: datetime | None = None,
) -> ThrottleLease:
    """Atomically check and reserve one sign-in attempt in a single ``BEGIN IMMEDIATE`` tx.

    When *allow_device_exemption* is ``True`` and *device_cookie* matches an
    unexpired ``trusted_devices`` row for *user_id*:
    *   BOTH the shared ``account`` bucket and the ``ip`` bucket are skipped
        (protecting the station owner from LAN lockout under NAT / rootlessport).
    *   ``trusted_devices.failed_attempts`` is incremented atomically; on the
        tenth consecutive failure (:data:`TRUSTED_DEVICE_MAX_FAILURES`), the
        row is deleted in the same transaction.

    Otherwise (missing, forged, expired, wrong-user cookie, or exemption disabled):
    *   Checks and records the ``account`` bucket (or shared overflow bucket once
        :data:`NEW_ACCOUNT_KEY_BUDGET` distinct new untrusted accounts have been
        created in the current 15-minute window) and, if *client_ip* is present,
        the ``ip`` bucket.
    *   Raises ``ApiError(429, "rate_limited", headers={"Retry-After": ...})``
        when any applicable bucket is saturated.
    """
    ts = now or datetime.now(UTC)
    now_s = int(ts.timestamp())
    budget = _budget_for_writers(writers)
    budget_recorded = False

    try:
        async with write(writers) as db:
            if allow_device_exemption:
                device_row = await _get_valid_trusted_device(db, device_cookie, user_id, now=ts)
                if device_row is not None:
                    token_hash = device_row.token_hash
                    owner_id = device_row.user_id
                    created_at = device_row.created_at
                    expires_at = device_row.expires_at
                    next_failures = device_row.failed_attempts + 1
                    deleted = next_failures >= TRUSTED_DEVICE_MAX_FAILURES
                    credential_digest: str | None = None
                    if deleted:
                        owner = await db.get(User, owner_id)
                        if owner is not None:
                            credential_digest = hash_token(owner.password_hash)
                        await db.execute(
                            delete(TrustedDevice).where(TrustedDevice.token_hash == token_hash),
                            execution_options={"synchronize_session": False},
                        )
                    else:
                        device_row.failed_attempts = next_failures
                    return ThrottleLease(
                        trusted_device_used=True,
                        trusted_device_deleted=deleted,
                        trusted_device_hash=token_hash,
                        trusted_device_user_id=owner_id,
                        trusted_device_created_at=created_at,
                        trusted_device_expires_at=expires_at,
                        trusted_device_credential_digest=credential_digest,
                        recorded_keys=(),
                        slot_ts_s=now_s,
                    )

            # Untrusted path: determine account bucket (or shared overflow bucket).
            acct_hash = _account_key_hash(username)
            acct_row = await db.get(AuthThrottle, acct_hash)
            is_new_acct = False
            if acct_row is not None:
                buckets: list[tuple[str, str, AuthThrottle | None, int]] = [
                    (acct_hash, "account", acct_row, ACCOUNT_LIMIT)
                ]
            elif budget.has_capacity(now_s, _THROTTLE_WINDOW_S, NEW_ACCOUNT_KEY_BUDGET):
                buckets = [(acct_hash, "account", None, ACCOUNT_LIMIT)]
                is_new_acct = True
            else:
                overflow_hash = _account_overflow_key_hash()
                overflow_row = await db.get(AuthThrottle, overflow_hash)
                buckets = [(overflow_hash, "account", overflow_row, ACCOUNT_OVERFLOW_LIMIT)]

            if client_ip is not None and client_ip.strip():
                ip_hash = _ip_key_hash(client_ip)
                ip_row = await db.get(AuthThrottle, ip_hash)
                buckets.append((ip_hash, "ip", ip_row, IP_LIMIT))

            # Check ALL buckets before mutating any row.
            prepared: list[tuple[str, str, AuthThrottle | None, list[int], int]] = []
            max_retry_after = 0
            for key_hash, scope, row, limit in buckets:
                active = _active_timestamps(row, now_s=now_s, window_s=_THROTTLE_WINDOW_S)
                retry_after = _retry_after_if_throttled(
                    active, now_s=now_s, window_s=_THROTTLE_WINDOW_S, limit=limit
                )
                if retry_after is not None:
                    max_retry_after = max(max_retry_after, retry_after)
                prepared.append((key_hash, scope, row, active, limit))

            if max_retry_after > 0:
                raise ApiError(
                    429,
                    "rate_limited",
                    "Too many failed sign-in attempts; try again later.",
                    headers={"Retry-After": str(max_retry_after)},
                )

            if is_new_acct:
                budget.record(now_s, _THROTTLE_WINDOW_S)
                budget_recorded = True

            for key_hash, scope, row, active, limit in prepared:
                _record_bucket_slot(
                    db,
                    key_hash=key_hash,
                    scope=scope,
                    row=row,
                    active=active,
                    now=ts,
                    now_s=now_s,
                    window_s=_THROTTLE_WINDOW_S,
                    limit=limit,
                )

            return ThrottleLease(
                trusted_device_used=False,
                recorded_keys=tuple(key_hash for key_hash, _, _, _, _ in prepared),
                slot_ts_s=now_s,
            )
    except BaseException:
        if budget_recorded:
            budget.undo_last(now_s)
        raise


async def acquire_setup_throttle(
    writers: async_sessionmaker[AsyncSession],
    *,
    client_ip: str | None = None,
    now: datetime | None = None,
) -> ThrottleLease:
    """Atomically check and reserve one ``POST /setup`` attempt (20/IP, 30 global)."""
    ts = now or datetime.now(UTC)
    now_s = int(ts.timestamp())

    async with write(writers) as db:
        global_hash = _setup_global_key_hash()
        global_row = await db.get(AuthThrottle, global_hash)
        buckets: list[tuple[str, str, AuthThrottle | None, int]] = [
            (global_hash, "setup", global_row, SETUP_GLOBAL_LIMIT)
        ]
        if client_ip is not None and client_ip.strip():
            ip_hash = _setup_ip_key_hash(client_ip)
            ip_row = await db.get(AuthThrottle, ip_hash)
            buckets.append((ip_hash, "setup", ip_row, SETUP_IP_LIMIT))

        prepared: list[tuple[str, str, AuthThrottle | None, list[int], int]] = []
        max_retry_after = 0
        for key_hash, scope, row, limit in buckets:
            active = _active_timestamps(row, now_s=now_s, window_s=_THROTTLE_WINDOW_S)
            retry_after = _retry_after_if_throttled(
                active, now_s=now_s, window_s=_THROTTLE_WINDOW_S, limit=limit
            )
            if retry_after is not None:
                max_retry_after = max(max_retry_after, retry_after)
            prepared.append((key_hash, scope, row, active, limit))

        if max_retry_after > 0:
            raise ApiError(
                429,
                "rate_limited",
                "Too many failed setup attempts; try again later.",
                headers={"Retry-After": str(max_retry_after)},
            )

        for key_hash, scope, row, active, limit in prepared:
            _record_bucket_slot(
                db,
                key_hash=key_hash,
                scope=scope,
                row=row,
                active=active,
                now=ts,
                now_s=now_s,
                window_s=_THROTTLE_WINDOW_S,
                limit=limit,
            )

        return ThrottleLease(
            trusted_device_used=False,
            recorded_keys=tuple(key_hash for key_hash, _, _, _, _ in prepared),
            slot_ts_s=now_s,
        )


async def _maybe_restore_deleted_trusted_device(
    db: AsyncSession,
    lease: ThrottleLease,
    *,
    failed_attempts: int,
    ts: datetime,
) -> None:
    if not (
        lease.trusted_device_deleted
        and lease.trusted_device_hash is not None
        and lease.trusted_device_user_id is not None
        and lease.trusted_device_created_at is not None
        and lease.trusted_device_expires_at is not None
        and lease.trusted_device_expires_at > ts
        and lease.trusted_device_credential_digest is not None
    ):
        return
    user = await db.get(User, lease.trusted_device_user_id)
    if (
        user is not None
        and user.active
        and constant_time_equal(
            hash_token(user.password_hash),
            lease.trusted_device_credential_digest,
        )
    ):
        db.add(
            TrustedDevice(
                token_hash=lease.trusted_device_hash,
                user_id=lease.trusted_device_user_id,
                failed_attempts=failed_attempts,
                created_at=lease.trusted_device_created_at,
                expires_at=lease.trusted_device_expires_at,
            )
        )


async def _release_untrusted_slot(
    db: AsyncSession,
    lease: ThrottleLease,
    *,
    now_s: int,
) -> None:
    for key_hash in lease.recorded_keys:
        row = await db.get(AuthThrottle, key_hash)
        if row is None:
            continue
        active = _active_timestamps(row, now_s=now_s, window_s=_THROTTLE_WINDOW_S)
        with contextlib.suppress(ValueError):
            active.remove(lease.slot_ts_s)
        if not active:
            await db.delete(row)
        else:
            row.failure_timestamps = active
            row.locked_until = None
            row.updated_at = datetime.fromtimestamp(active[-1], tz=UTC)


async def record_throttle_success(
    db: AsyncSession,
    lease: ThrottleLease,
    *,
    now: datetime | None = None,
) -> None:
    """Release a reserved throttle slot inside *db*'s transaction after authentication succeeded.

    For a verified trusted device, resets ``failed_attempts`` to 0 (restoring
    the row if the tenth attempt succeeded and the account's password was not
    changed or deactivated in the meantime).  For untrusted or setup leases,
    removes the single reserved slot timestamp without wiping earlier failures.
    """
    ts = now or datetime.now(UTC)
    now_s = int(ts.timestamp())

    if lease.trusted_device_used:
        if lease.trusted_device_hash is None:
            return
        row = await db.get(TrustedDevice, lease.trusted_device_hash)
        if row is not None:
            row.failed_attempts = 0
            return
        await _maybe_restore_deleted_trusted_device(db, lease, failed_attempts=0, ts=ts)
        return

    await _release_untrusted_slot(db, lease, now_s=now_s)


async def release_throttle_lease(
    writers: async_sessionmaker[AsyncSession],
    lease: ThrottleLease,
    *,
    now: datetime | None = None,
) -> None:
    """Open one ``BEGIN IMMEDIATE`` transaction and release *lease* after a successful attempt."""
    async with write(writers) as db:
        await record_throttle_success(db, lease, now=now)


async def rollback_unjudged_throttle(
    db: AsyncSession,
    lease: ThrottleLease,
    *,
    now: datetime | None = None,
) -> None:
    """Undo a single throttle reservation when the attempt was never judged (e.g. 503 auth_busy).

    Unlike :func:`record_throttle_success`, this never resets earlier failed
    attempts on a trusted device: it decrements ``failed_attempts`` by one (or
    restores a tenth-attempt row at ``TRUSTED_DEVICE_MAX_FAILURES - 1`` if the
    account is still active with the same password hash).  For untrusted or
    setup leases, it removes only the single reserved slot timestamp.
    """
    ts = now or datetime.now(UTC)
    now_s = int(ts.timestamp())

    if lease.trusted_device_used:
        if lease.trusted_device_hash is None:
            return
        row = await db.get(TrustedDevice, lease.trusted_device_hash)
        if row is not None:
            row.failed_attempts = max(0, row.failed_attempts - 1)
            return
        await _maybe_restore_deleted_trusted_device(
            db,
            lease,
            failed_attempts=TRUSTED_DEVICE_MAX_FAILURES - 1,
            ts=ts,
        )
        return

    await _release_untrusted_slot(db, lease, now_s=now_s)


async def rollback_unjudged_throttle_lease(
    writers: async_sessionmaker[AsyncSession],
    lease: ThrottleLease,
    *,
    now: datetime | None = None,
) -> None:
    """Open one ``BEGIN IMMEDIATE`` transaction and roll back an unjudged *lease*."""
    async with write(writers) as db:
        await rollback_unjudged_throttle(db, lease, now=now)
