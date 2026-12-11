"""Batched retention pruning for sessions, throttle, trusted devices and audit log (S-7, B1-F4).

Pruning is split into two stages so 100%-offline stations with an unsynchronised
clock still keep bounded storage (B1-F4):

1.  **Clock-independent row caps** (:func:`prune_auth_row_caps`): never read
    wall-clock ``now``.
    *   ``audit_log`` refusal rows (``denied``, ``*_failed`` / ``*.failed`` /
        ``*.denied`` via :func:`audit_refusal_clause`): keep at most 10,000
        newest rows (M-6), so a refusal flood can never push out operational
        records.
    *   ``audit_log`` non-refusal rows: keep at most 100,000 newest rows
        (oldest ``occurred_at ASC, id ASC`` pruned first).
    *   ``auth_throttle``: keep at most 5,000 newest rows (oldest
        ``updated_at ASC`` pruned first).
    *   ``trusted_devices``: keep at most 5,000 newest rows (oldest
        ``created_at ASC`` pruned first).

2.  **Clock-dependent age cutoffs** (:func:`prune_auth_age_cutoffs`): run only
    when the station clock is trusted.
    *   ``sessions``: prune rows past either absolute expiry (30 days) or idle
        expiry (14 days without use).
    *   ``auth_throttle``: prune rows whose ``updated_at`` is older than 24 h.
    *   ``audit_log``: prune rows whose ``occurred_at`` is older than 365 days.
    *   ``trusted_devices``: prune rows whose ``expires_at <= now``.

Every delete runs in short ``BEGIN IMMEDIATE`` batches (default 2,000 rows)
with a short wall-clock pause (:data:`DEFAULT_PRUNE_BATCH_PAUSE_S`, 25 ms)
between batches so SQLite's single write lock is held only for milliseconds and
other OS-process writers (Indexer, Controller, analyzers) waiting in SQLite's
busy handler acquire the lock cleanly (ADR-0037).
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from silvasonic.api.auth.audit import audit_refusal_clause
from silvasonic.api.auth.sessions import SESSION_IDLE_TTL
from silvasonic.api.writes import write
from silvasonic.core.database.models.auth import (
    AuditLog,
    AuthSession,
    AuthThrottle,
    TrustedDevice,
)
from silvasonic.core.database.session import READ_SNAPSHOT
from sqlalchemy import Executable, column, delete, literal, select, tuple_
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

#: Throttle buckets older than 24 hours are pruned (S-7).
THROTTLE_RETENTION = timedelta(hours=24)

#: Audit log entries older than 365 days are pruned (S-7).
AUDIT_LOG_MAX_AGE = timedelta(days=365)

#: Maximum non-refusal audit log entries kept on the station; oldest go first (S-7, M-6).
AUDIT_LOG_MAX_ROWS = 100_000

#: Maximum refusal/failure audit log entries kept apart from operational rows (M-6).
AUDIT_LOG_REFUSAL_MAX_ROWS = 10_000

#: Maximum rows kept in ``auth_throttle`` regardless of wall clock (B1-F4).
THROTTLE_MAX_ROWS = 5_000

#: Maximum rows kept in ``trusted_devices`` regardless of wall clock (B1-F4).
TRUSTED_DEVICES_MAX_ROWS = 5_000

#: Rows deleted per short ``BEGIN IMMEDIATE`` transaction to cap write-lock hold time.
DEFAULT_PRUNE_BATCH_SIZE = 2_000

#: Wall-clock pause (seconds) between consecutive pruning batches so competing
#: OS-process SQLite writers in busy-handler backoff (1..25 ms steps) wake
#: inside the unlocked window rather than escalating to 50/100 ms retries.
DEFAULT_PRUNE_BATCH_PAUSE_S = 0.025


@dataclass(frozen=True)
class RowCapPruneResult:
    """Counts of rows deleted by clock-independent row-cap pruning."""

    audit_cap_deleted: int
    audit_refusal_cap_deleted: int
    throttle_cap_deleted: int
    trusted_devices_cap_deleted: int

    @property
    def total_deleted(self) -> int:
        """Total rows deleted across all row-cap checks."""
        return (
            self.audit_cap_deleted
            + self.audit_refusal_cap_deleted
            + self.throttle_cap_deleted
            + self.trusted_devices_cap_deleted
        )


@dataclass(frozen=True)
class AgePruneResult:
    """Counts of rows deleted by clock-dependent age/expiry pruning."""

    sessions_deleted: int
    throttle_age_deleted: int
    audit_age_deleted: int
    trusted_devices_age_deleted: int

    @property
    def total_deleted(self) -> int:
        """Total rows deleted across all age-cutoff checks."""
        return (
            self.sessions_deleted
            + self.throttle_age_deleted
            + self.audit_age_deleted
            + self.trusted_devices_age_deleted
        )


@dataclass(frozen=True)
class PruneResult:
    """Counts of rows deleted across all bounded auth tables."""

    sessions_deleted: int = 0
    throttle_age_deleted: int = 0
    throttle_cap_deleted: int = 0
    audit_age_deleted: int = 0
    audit_cap_deleted: int = 0
    audit_refusal_cap_deleted: int = 0
    trusted_devices_age_deleted: int = 0
    trusted_devices_cap_deleted: int = 0

    @property
    def throttle_deleted(self) -> int:
        """Total ``auth_throttle`` rows deleted (age + cap)."""
        return self.throttle_age_deleted + self.throttle_cap_deleted

    @property
    def trusted_devices_deleted(self) -> int:
        """Total ``trusted_devices`` rows deleted (age + cap)."""
        return self.trusted_devices_age_deleted + self.trusted_devices_cap_deleted

    @property
    def total_deleted(self) -> int:
        """Total rows deleted across all auth tables."""
        return (
            self.sessions_deleted
            + self.throttle_deleted
            + self.audit_age_deleted
            + self.audit_cap_deleted
            + self.audit_refusal_cap_deleted
            + self.trusted_devices_deleted
        )


def _validate_batch_options(batch_size: int, batch_pause_s: float) -> None:
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if not math.isfinite(batch_pause_s) or batch_pause_s < 0:
        raise ValueError("batch_pause_s must be finite and non-negative")


def _validate_max_rows(max_rows: int, name: str = "max_rows") -> None:
    if max_rows < 0:
        raise ValueError(f"{name} must be non-negative")


async def _delete_in_batches(
    writers: async_sessionmaker[AsyncSession],
    stmt: Executable,
    *,
    batch_size: int,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> int:
    """Execute a bounded ``DELETE`` statement in short transactions until exhausted."""
    _validate_batch_options(batch_size, batch_pause_s)
    total = 0
    while True:
        async with write(writers) as db:
            result = await db.execute(stmt, execution_options={"synchronize_session": False})
            assert isinstance(result, CursorResult)
            deleted = max(0, int(result.rowcount or 0))
        total += deleted
        if deleted < batch_size:
            return total
        await asyncio.sleep(batch_pause_s)


async def _prune_to_row_cap(
    writers: async_sessionmaker[AsyncSession],
    boundary_stmt: Executable,
    delete_stmt_factory: Callable[[tuple[Any, Any]], Executable],
    *,
    max_rows: int,
    batch_size: int,
    batch_pause_s: float,
) -> int:
    """Enforce a clock-independent row cap anchored to a snapshot boundary row.

    Reads the newest row to prune once under ``READ_SNAPSHOT`` outside the
    write lock, then deletes only rows at or before that boundary in short
    ``BEGIN IMMEDIATE`` batches.  Overlapping pruning runs therefore never
    delete below *max_rows*, and no counting ``SELECT`` executes under the
    write lock.
    """
    _validate_batch_options(batch_size, batch_pause_s)
    _validate_max_rows(max_rows)

    async with writers() as read_db:
        await read_db.connection(execution_options={READ_SNAPSHOT: True})
        boundary_row = (await read_db.execute(boundary_stmt)).first()

    if boundary_row is None:
        return 0

    stmt = delete_stmt_factory((boundary_row[0], boundary_row[1]))
    return await _delete_in_batches(
        writers,
        stmt,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )


async def prune_expired_sessions(
    writers: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> int:
    """Delete sessions past absolute (30 d) or idle (14 d) expiry in batches."""
    _validate_batch_options(batch_size, batch_pause_s)
    ts = now or datetime.now(UTC)
    idle_cutoff = ts - SESSION_IDLE_TTL

    abs_stmt = delete(AuthSession).where(
        AuthSession.id.in_(
            select(AuthSession.id)
            .where(AuthSession.expires_at <= ts)
            .order_by(AuthSession.expires_at.asc())
            .limit(batch_size)
        )
    )
    deleted_abs = await _delete_in_batches(
        writers,
        abs_stmt,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )
    idle_stmt = delete(AuthSession).where(
        AuthSession.id.in_(
            select(AuthSession.id)
            .where(AuthSession.last_used_at <= idle_cutoff)
            .order_by(AuthSession.last_used_at.asc())
            .limit(batch_size)
        )
    )
    deleted_idle = await _delete_in_batches(
        writers,
        idle_stmt,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )
    return deleted_abs + deleted_idle


async def prune_stale_throttle(
    writers: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    max_age: timedelta = THROTTLE_RETENTION,
    batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> int:
    """Delete ``auth_throttle`` rows older than *max_age* (24 h) in batches."""
    _validate_batch_options(batch_size, batch_pause_s)
    ts = now or datetime.now(UTC)
    cutoff = ts - max_age
    stmt = delete(AuthThrottle).where(
        AuthThrottle.key_hash.in_(
            select(AuthThrottle.key_hash)
            .where(AuthThrottle.updated_at < cutoff)
            .order_by(AuthThrottle.updated_at.asc())
            .limit(batch_size)
        )
    )
    return await _delete_in_batches(
        writers,
        stmt,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )


async def prune_expired_trusted_devices(
    writers: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> int:
    """Delete ``trusted_devices`` rows whose ``expires_at <= now`` in batches."""
    _validate_batch_options(batch_size, batch_pause_s)
    ts = now or datetime.now(UTC)
    stmt = delete(TrustedDevice).where(
        TrustedDevice.token_hash.in_(
            select(TrustedDevice.token_hash)
            .where(TrustedDevice.expires_at <= ts)
            .order_by(TrustedDevice.expires_at.asc())
            .limit(batch_size)
        )
    )
    return await _delete_in_batches(
        writers,
        stmt,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )


async def prune_audit_log_age(
    writers: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    max_age: timedelta = AUDIT_LOG_MAX_AGE,
    batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> int:
    """Delete ``audit_log`` rows older than *max_age* (365 d) in batches."""
    _validate_batch_options(batch_size, batch_pause_s)
    ts = now or datetime.now(UTC)
    cutoff = ts - max_age
    age_stmt = delete(AuditLog).where(
        AuditLog.id.in_(
            select(AuditLog.id)
            .where(AuditLog.occurred_at < cutoff)
            .order_by(AuditLog.occurred_at.asc(), AuditLog.id.asc())
            .limit(batch_size)
        )
    )
    return await _delete_in_batches(
        writers,
        age_stmt,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )


async def prune_audit_log_cap(
    writers: async_sessionmaker[AsyncSession],
    *,
    max_rows: int = AUDIT_LOG_MAX_ROWS,
    max_refusal_rows: int = AUDIT_LOG_REFUSAL_MAX_ROWS,
    batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> tuple[int, int]:
    """Enforce separate row caps for operational (100k) and refusal (10k) ``audit_log`` rows (M-6).

    Clock-independent: oldest rows by ``(occurred_at ASC, id ASC)`` go first
    within each partition.  Returns ``(non_refusal_deleted, refusal_deleted)``.
    """
    _validate_max_rows(max_rows, "max_rows")
    _validate_max_rows(max_refusal_rows, "max_refusal_rows")
    refusal = audit_refusal_clause()
    non_refusal = ~refusal

    refusal_deleted = await _prune_to_row_cap(
        writers,
        select(AuditLog.occurred_at, AuditLog.id)
        .where(refusal)
        .order_by(AuditLog.occurred_at.desc(), AuditLog.id.desc())
        .offset(max_refusal_rows)
        .limit(1),
        lambda boundary: delete(AuditLog).where(
            AuditLog.id.in_(
                select(AuditLog.id)
                .where(
                    refusal,
                    tuple_(AuditLog.occurred_at, AuditLog.id)
                    <= tuple_(
                        literal(boundary[0], type_=AuditLog.occurred_at.type),
                        literal(boundary[1], type_=AuditLog.id.type),
                    ),
                )
                .order_by(AuditLog.occurred_at.asc(), AuditLog.id.asc())
                .limit(batch_size)
            )
        ),
        max_rows=max_refusal_rows,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )

    non_refusal_deleted = await _prune_to_row_cap(
        writers,
        select(AuditLog.occurred_at, AuditLog.id)
        .where(non_refusal)
        .order_by(AuditLog.occurred_at.desc(), AuditLog.id.desc())
        .offset(max_rows)
        .limit(1),
        lambda boundary: delete(AuditLog).where(
            AuditLog.id.in_(
                select(AuditLog.id)
                .where(
                    non_refusal,
                    tuple_(AuditLog.occurred_at, AuditLog.id)
                    <= tuple_(
                        literal(boundary[0], type_=AuditLog.occurred_at.type),
                        literal(boundary[1], type_=AuditLog.id.type),
                    ),
                )
                .order_by(AuditLog.occurred_at.asc(), AuditLog.id.asc())
                .limit(batch_size)
            )
        ),
        max_rows=max_rows,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )
    return non_refusal_deleted, refusal_deleted


async def prune_throttle_cap(
    writers: async_sessionmaker[AsyncSession],
    *,
    max_rows: int = THROTTLE_MAX_ROWS,
    batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> int:
    """Enforce clock-independent row cap on ``auth_throttle`` (oldest ``updated_at ASC`` first)."""
    rowid_col = column("rowid")
    return await _prune_to_row_cap(
        writers,
        select(AuthThrottle.updated_at, rowid_col)
        .order_by(AuthThrottle.updated_at.desc(), rowid_col.desc())
        .offset(max_rows)
        .limit(1),
        lambda boundary: delete(AuthThrottle).where(
            AuthThrottle.key_hash.in_(
                select(AuthThrottle.key_hash)
                .where(
                    tuple_(AuthThrottle.updated_at, rowid_col)
                    <= tuple_(
                        literal(boundary[0], type_=AuthThrottle.updated_at.type),
                        literal(boundary[1]),
                    )
                )
                .order_by(AuthThrottle.updated_at.asc(), rowid_col.asc())
                .limit(batch_size)
            )
        ),
        max_rows=max_rows,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )


async def prune_trusted_devices_cap(
    writers: async_sessionmaker[AsyncSession],
    *,
    max_rows: int = TRUSTED_DEVICES_MAX_ROWS,
    batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> int:
    """Enforce clock-independent cap on ``trusted_devices`` (oldest ``created_at ASC`` first)."""
    rowid_col = column("rowid")
    return await _prune_to_row_cap(
        writers,
        select(TrustedDevice.created_at, rowid_col)
        .order_by(TrustedDevice.created_at.desc(), rowid_col.desc())
        .offset(max_rows)
        .limit(1),
        lambda boundary: delete(TrustedDevice).where(
            TrustedDevice.token_hash.in_(
                select(TrustedDevice.token_hash)
                .where(
                    tuple_(TrustedDevice.created_at, rowid_col)
                    <= tuple_(
                        literal(boundary[0], type_=TrustedDevice.created_at.type),
                        literal(boundary[1]),
                    )
                )
                .order_by(TrustedDevice.created_at.asc(), rowid_col.asc())
                .limit(batch_size)
            )
        ),
        max_rows=max_rows,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )


async def prune_audit_log(
    writers: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    max_age: timedelta = AUDIT_LOG_MAX_AGE,
    max_rows: int = AUDIT_LOG_MAX_ROWS,
    max_refusal_rows: int = AUDIT_LOG_REFUSAL_MAX_ROWS,
    batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> tuple[int, int]:
    """Prune ``audit_log`` by age (365 d) and partitioned row caps (100k / 10k) in batches.

    Returns ``(age_deleted, total_cap_deleted)``.
    """
    age_deleted = await prune_audit_log_age(
        writers,
        now=now,
        max_age=max_age,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )
    non_refusal_del, refusal_del = await prune_audit_log_cap(
        writers,
        max_rows=max_rows,
        max_refusal_rows=max_refusal_rows,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )
    return age_deleted, non_refusal_del + refusal_del


async def prune_auth_row_caps(
    writers: async_sessionmaker[AsyncSession],
    *,
    audit_max_rows: int = AUDIT_LOG_MAX_ROWS,
    audit_refusal_max_rows: int = AUDIT_LOG_REFUSAL_MAX_ROWS,
    throttle_max_rows: int = THROTTLE_MAX_ROWS,
    trusted_devices_max_rows: int = TRUSTED_DEVICES_MAX_ROWS,
    batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> RowCapPruneResult:
    """Enforce all clock-independent row caps across auth tables (B1-F4, M-6).

    Safe to run on a 100%-offline station whose system clock is unsynchronised.
    """
    audit_cap_deleted, audit_refusal_cap_deleted = await prune_audit_log_cap(
        writers,
        max_rows=audit_max_rows,
        max_refusal_rows=audit_refusal_max_rows,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )
    throttle_cap_deleted = await prune_throttle_cap(
        writers,
        max_rows=throttle_max_rows,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )
    trusted_devices_cap_deleted = await prune_trusted_devices_cap(
        writers,
        max_rows=trusted_devices_max_rows,
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )
    return RowCapPruneResult(
        audit_cap_deleted=audit_cap_deleted,
        audit_refusal_cap_deleted=audit_refusal_cap_deleted,
        throttle_cap_deleted=throttle_cap_deleted,
        trusted_devices_cap_deleted=trusted_devices_cap_deleted,
    )


async def prune_auth_age_cutoffs(
    writers: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> AgePruneResult:
    """Enforce all wall-clock-dependent age and expiry cutoffs across auth tables."""
    ts = now or datetime.now(UTC)
    sessions_deleted = await prune_expired_sessions(
        writers, now=ts, batch_size=batch_size, batch_pause_s=batch_pause_s
    )
    throttle_age_deleted = await prune_stale_throttle(
        writers, now=ts, batch_size=batch_size, batch_pause_s=batch_pause_s
    )
    audit_age_deleted = await prune_audit_log_age(
        writers, now=ts, batch_size=batch_size, batch_pause_s=batch_pause_s
    )
    trusted_devices_age_deleted = await prune_expired_trusted_devices(
        writers, now=ts, batch_size=batch_size, batch_pause_s=batch_pause_s
    )
    return AgePruneResult(
        sessions_deleted=sessions_deleted,
        throttle_age_deleted=throttle_age_deleted,
        audit_age_deleted=audit_age_deleted,
        trusted_devices_age_deleted=trusted_devices_age_deleted,
    )


async def prune_auth_tables(
    writers: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    include_age_cutoffs: bool = True,
    batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> PruneResult:
    """Run row-cap pruning always and age-cutoff pruning when *include_age_cutoffs* is ``True``."""
    if include_age_cutoffs:
        age = await prune_auth_age_cutoffs(
            writers, now=now, batch_size=batch_size, batch_pause_s=batch_pause_s
        )
    else:
        age = AgePruneResult(
            sessions_deleted=0,
            throttle_age_deleted=0,
            audit_age_deleted=0,
            trusted_devices_age_deleted=0,
        )
    caps = await prune_auth_row_caps(writers, batch_size=batch_size, batch_pause_s=batch_pause_s)
    return PruneResult(
        sessions_deleted=age.sessions_deleted,
        throttle_age_deleted=age.throttle_age_deleted,
        throttle_cap_deleted=caps.throttle_cap_deleted,
        audit_age_deleted=age.audit_age_deleted,
        audit_cap_deleted=caps.audit_cap_deleted,
        audit_refusal_cap_deleted=caps.audit_refusal_cap_deleted,
        trusted_devices_age_deleted=age.trusted_devices_age_deleted,
        trusted_devices_cap_deleted=caps.trusted_devices_cap_deleted,
    )
