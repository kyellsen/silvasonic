"""Batched retention pruning for sessions, login throttle and audit log (S-7, R7).

Retention bounds:
*   ``sessions``: prune rows past either absolute expiry (30 days) or idle
    expiry (14 days without use).
*   ``auth_throttle``: prune rows whose ``updated_at`` is older than 24 hours.
*   ``audit_log``: keep at most 365 days and at most 100,000 rows, pruning the
    oldest rows first (by ``occurred_at ASC, id ASC``).

Every delete runs in short ``BEGIN IMMEDIATE`` batches (default 2,000 rows)
with a short wall-clock pause (:data:`DEFAULT_PRUNE_BATCH_PAUSE_S`, 25 ms)
between batches so SQLite's single write lock is held only for milliseconds and
other OS-process writers (Indexer, Controller, analyzers) waiting in SQLite's
busy handler acquire the lock cleanly (ADR-0037).
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from silvasonic.api.auth.sessions import SESSION_IDLE_TTL
from silvasonic.api.writes import write
from silvasonic.core.database.session import READ_SNAPSHOT
from silvasonic.core.database.types import to_epoch_us
from sqlalchemy import text
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

#: Throttle buckets older than 24 hours are pruned (S-7).
THROTTLE_RETENTION = timedelta(hours=24)

#: Audit log entries older than 365 days are pruned (S-7).
AUDIT_LOG_MAX_AGE = timedelta(days=365)

#: Maximum audit log entries kept on the station; oldest rows go first (S-7).
AUDIT_LOG_MAX_ROWS = 100_000

#: Rows deleted per short ``BEGIN IMMEDIATE`` transaction to cap write-lock hold time.
DEFAULT_PRUNE_BATCH_SIZE = 2_000

#: Wall-clock pause (seconds) between consecutive pruning batches so competing
#: OS-process SQLite writers in busy-handler backoff (1..25 ms steps) wake
#: inside the unlocked window rather than escalating to 50/100 ms retries.
DEFAULT_PRUNE_BATCH_PAUSE_S = 0.025


@dataclass(frozen=True)
class PruneResult:
    """Counts of rows deleted across the three bounded auth tables."""

    sessions_deleted: int
    throttle_deleted: int
    audit_age_deleted: int
    audit_cap_deleted: int

    @property
    def total_deleted(self) -> int:
        """Total rows deleted across all auth tables."""
        return (
            self.sessions_deleted
            + self.throttle_deleted
            + self.audit_age_deleted
            + self.audit_cap_deleted
        )


def _validate_batch_options(batch_size: int, batch_pause_s: float) -> None:
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if not math.isfinite(batch_pause_s) or batch_pause_s < 0:
        raise ValueError("batch_pause_s must be finite and non-negative")


async def _delete_in_batches(
    writers: async_sessionmaker[AsyncSession],
    sql: str,
    params: dict[str, object],
    *,
    batch_size: int,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> int:
    """Execute a bounded ``DELETE`` statement in short transactions until exhausted."""
    _validate_batch_options(batch_size, batch_pause_s)
    stmt = text(sql)
    total = 0
    while True:
        async with write(writers) as db:
            result = await db.execute(stmt, {**params, "batch_size": batch_size})
            assert isinstance(result, CursorResult)
            deleted = max(0, int(result.rowcount or 0))
        total += deleted
        if deleted < batch_size:
            return total
        await asyncio.sleep(batch_pause_s)


async def prune_expired_sessions(
    writers: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> int:
    """Delete sessions past absolute (30 d) or idle (14 d) expiry in batches."""
    ts = now or datetime.now(UTC)
    now_us = to_epoch_us(ts)
    idle_cutoff_us = to_epoch_us(ts - SESSION_IDLE_TTL)

    deleted_abs = await _delete_in_batches(
        writers,
        "DELETE FROM sessions WHERE id IN ("
        "SELECT id FROM sessions WHERE expires_at <= :now_us "
        "ORDER BY expires_at ASC LIMIT :batch_size"
        ")",
        {"now_us": now_us},
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )
    deleted_idle = await _delete_in_batches(
        writers,
        "DELETE FROM sessions WHERE id IN ("
        "SELECT id FROM sessions WHERE last_used_at <= :idle_cutoff_us "
        "ORDER BY last_used_at ASC LIMIT :batch_size"
        ")",
        {"idle_cutoff_us": idle_cutoff_us},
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
    ts = now or datetime.now(UTC)
    cutoff_us = to_epoch_us(ts - max_age)
    return await _delete_in_batches(
        writers,
        "DELETE FROM auth_throttle WHERE key_hash IN ("
        "SELECT key_hash FROM auth_throttle WHERE updated_at < :cutoff_us "
        "ORDER BY updated_at ASC LIMIT :batch_size"
        ")",
        {"cutoff_us": cutoff_us},
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )


async def prune_audit_log(
    writers: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    max_age: timedelta = AUDIT_LOG_MAX_AGE,
    max_rows: int = AUDIT_LOG_MAX_ROWS,
    batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> tuple[int, int]:
    """Prune ``audit_log`` by age (365 d) and row cap (100,000, oldest first) in batches.

    Returns ``(age_deleted, cap_deleted)``.
    """
    _validate_batch_options(batch_size, batch_pause_s)
    if max_rows < 0:
        raise ValueError("max_rows must be non-negative")

    ts = now or datetime.now(UTC)
    cutoff_us = to_epoch_us(ts - max_age)

    age_deleted = await _delete_in_batches(
        writers,
        "DELETE FROM audit_log WHERE id IN ("
        "SELECT id FROM audit_log WHERE occurred_at < :cutoff_us "
        "ORDER BY occurred_at ASC, id ASC LIMIT :batch_size"
        ")",
        {"cutoff_us": cutoff_us},
        batch_size=batch_size,
        batch_pause_s=batch_pause_s,
    )

    # Lock-free pre-check: avoid taking any write lock when already within row cap.
    async with writers() as read_db:
        await read_db.connection(execution_options={READ_SNAPSHOT: True})
        current_count = int(
            (await read_db.execute(text("SELECT COUNT(*) FROM audit_log"))).scalar_one()
        )

    if current_count <= max_rows:
        return age_deleted, 0

    cap_deleted = 0
    delete_oldest = text(
        "DELETE FROM audit_log WHERE id IN ("
        "SELECT id FROM audit_log ORDER BY occurred_at ASC, id ASC LIMIT :take"
        ")"
    )
    count_stmt = text("SELECT COUNT(*) FROM audit_log")
    while True:
        async with write(writers) as db:
            total = int((await db.execute(count_stmt)).scalar_one())
            excess = total - max_rows
            if excess <= 0:
                break
            take = min(batch_size, excess)
            result = await db.execute(delete_oldest, {"take": take})
            assert isinstance(result, CursorResult)
            deleted = max(0, int(result.rowcount or 0))
        cap_deleted += deleted
        if deleted == 0 or excess <= batch_size:
            break
        await asyncio.sleep(batch_pause_s)

    return age_deleted, cap_deleted


async def prune_auth_tables(
    writers: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
    batch_pause_s: float = DEFAULT_PRUNE_BATCH_PAUSE_S,
) -> PruneResult:
    """Run all auth retention pruners (sessions, throttle, audit log) and return counts."""
    ts = now or datetime.now(UTC)
    sessions_deleted = await prune_expired_sessions(
        writers, now=ts, batch_size=batch_size, batch_pause_s=batch_pause_s
    )
    throttle_deleted = await prune_stale_throttle(
        writers, now=ts, batch_size=batch_size, batch_pause_s=batch_pause_s
    )
    audit_age_deleted, audit_cap_deleted = await prune_audit_log(
        writers, now=ts, batch_size=batch_size, batch_pause_s=batch_pause_s
    )
    return PruneResult(
        sessions_deleted=sessions_deleted,
        throttle_deleted=throttle_deleted,
        audit_age_deleted=audit_age_deleted,
        audit_cap_deleted=audit_cap_deleted,
    )
