"""Integration tests for batched auth retention pruning on real SQLite files (S-7, R7).

Tests exact 1-second boundaries for sessions (30d absolute / 14d idle),
auth_throttle (24h), and audit_log (365d + 100,000-row cap, oldest first), plus
a 100,000-row audit pruning benchmark asserting both wall-clock time and max
single-transaction write-lock hold duration.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import statistics
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from silvasonic.api.auth.crypto import hash_password, hash_token
from silvasonic.api.auth.retention import (
    AUDIT_LOG_MAX_AGE,
    AUDIT_LOG_MAX_ROWS,
    DEFAULT_PRUNE_BATCH_PAUSE_S,
    DEFAULT_PRUNE_BATCH_SIZE,
    THROTTLE_RETENTION,
    prune_audit_log,
    prune_auth_tables,
    prune_expired_sessions,
    prune_stale_throttle,
)
from silvasonic.api.auth.sessions import SESSION_ABSOLUTE_TTL, SESSION_IDLE_TTL
from silvasonic.api.writes import write
from silvasonic.core.database.models.auth import AuditLog, AuthSession, AuthThrottle
from silvasonic.core.database.models.system import User
from silvasonic.core.database.session import READ_SNAPSHOT, create_station_engine
from silvasonic.core.database.types import to_epoch_us
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)

#: Stated upper bounds for pruning 100,000 audit rows (R7; measured ~1.7-2.0 s / ~6-19 ms max
#: lock across 50 batches of 2,000 rows with the 25 ms inter-batch pause).
MAX_PRUNE_100K_TOTAL_S = 10.0
MAX_PRUNE_100K_LOCK_HOLD_MS = 250.0


@pytest.fixture
async def db_pair(
    tmp_path: Path,
) -> AsyncIterator[tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]]:
    """Fresh SQLite station file at schema v4 with writable async engine + sessionmaker."""
    db_path = tmp_path / "retention.db"
    engine = create_station_engine(db_path)
    writers = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.connect() as conn:
        await conn.exec_driver_sql("SELECT 1")
    try:
        yield db_path, engine, writers
    finally:
        await engine.dispose()


@pytest.mark.integration
class TestRetentionBoundaries:
    """Exact 1-second boundary tests for sessions, throttle and audit_log (S-7, R7)."""

    async def test_session_pruning_boundaries_absolute_and_idle(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Sessions 1 s before absolute/idle limits stay; at/after limits are pruned."""
        _, _, writers = db_pair
        pw_hash = await hash_password("fake-retention-pass-1234")
        user = User(username="alice", password_hash=pw_hash, role="admin", active=True)

        async with write(writers) as db:
            db.add(user)
            await db.flush()
            # Kept: 1 s before absolute expiry and used recently.
            s_abs_keep = AuthSession(
                token_hash=hash_token("s-abs-keep"),
                user_id=user.id,
                created_at=NOW - SESSION_ABSOLUTE_TTL + timedelta(seconds=1),
                last_used_at=NOW - timedelta(hours=1),
                expires_at=NOW + timedelta(seconds=1),
            )
            # Pruned: 1 s past absolute expiry even though recently used.
            s_abs_expired = AuthSession(
                token_hash=hash_token("s-abs-expired"),
                user_id=user.id,
                created_at=NOW - SESSION_ABSOLUTE_TTL - timedelta(seconds=1),
                last_used_at=NOW - timedelta(minutes=1),
                expires_at=NOW - timedelta(seconds=1),
            )
            # Kept: 1 s before idle expiry and well inside absolute expiry.
            s_idle_keep = AuthSession(
                token_hash=hash_token("s-idle-keep"),
                user_id=user.id,
                created_at=NOW - SESSION_IDLE_TTL + timedelta(seconds=1),
                last_used_at=NOW - SESSION_IDLE_TTL + timedelta(seconds=1),
                expires_at=NOW + timedelta(days=15),
            )
            # Pruned: 1 s past idle expiry even though absolute expiry is still in the future.
            s_idle_expired = AuthSession(
                token_hash=hash_token("s-idle-expired"),
                user_id=user.id,
                created_at=NOW - SESSION_IDLE_TTL - timedelta(seconds=1),
                last_used_at=NOW - SESSION_IDLE_TTL - timedelta(seconds=1),
                expires_at=NOW + timedelta(days=15),
            )
            db.add_all([s_abs_keep, s_abs_expired, s_idle_keep, s_idle_expired])

        deleted = await prune_expired_sessions(writers, now=NOW, batch_size=1)
        assert deleted == 2

        async with writers() as db:
            remaining = {
                row.token_hash for row in (await db.execute(select(AuthSession))).scalars()
            }
        assert remaining == {hash_token("s-abs-keep"), hash_token("s-idle-keep")}

    async def test_throttle_pruning_24h_boundary(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Throttle rows older than 24 h are pruned; 24 h and newer stay (S-7)."""
        assert timedelta(hours=24) == THROTTLE_RETENTION
        _, _, writers = db_pair

        async with write(writers) as db:
            db.add_all(
                [
                    AuthThrottle(
                        key_hash=hash_token("t-keep-1s"),
                        scope="account",
                        updated_at=NOW - THROTTLE_RETENTION + timedelta(seconds=1),
                    ),
                    AuthThrottle(
                        key_hash=hash_token("t-keep-exact"),
                        scope="account",
                        updated_at=NOW - THROTTLE_RETENTION,
                    ),
                    AuthThrottle(
                        key_hash=hash_token("t-prune-1s"),
                        scope="account",
                        updated_at=NOW - THROTTLE_RETENTION - timedelta(seconds=1),
                    ),
                ]
            )

        deleted = await prune_stale_throttle(writers, now=NOW, batch_size=1)
        assert deleted == 1

        async with writers() as db:
            remaining = {row.key_hash for row in (await db.execute(select(AuthThrottle))).scalars()}
        assert remaining == {hash_token("t-keep-1s"), hash_token("t-keep-exact")}

    async def test_audit_log_365d_age_and_oldest_first_cap_boundaries(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Audit log keeps 365 days and newest rows up to cap, pruning oldest first (S-7)."""
        assert timedelta(days=365) == AUDIT_LOG_MAX_AGE
        assert AUDIT_LOG_MAX_ROWS == 100_000
        _, _, writers = db_pair

        async with write(writers) as db:
            db.add_all(
                [
                    # 1 s older than 365 d -> pruned by age.
                    AuditLog(
                        occurred_at=NOW - AUDIT_LOG_MAX_AGE - timedelta(seconds=1),
                        actor_type="system",
                        action="age.too_old",
                        outcome="success",
                    ),
                    # Exactly 365 d old -> kept by age, then pruned first when cap applies.
                    AuditLog(
                        occurred_at=NOW - AUDIT_LOG_MAX_AGE,
                        actor_type="system",
                        action="age.boundary_exact",
                        outcome="success",
                    ),
                    # 1 s newer than 365 d -> kept by age, pruned second when cap=2.
                    AuditLog(
                        occurred_at=NOW - AUDIT_LOG_MAX_AGE + timedelta(seconds=1),
                        actor_type="system",
                        action="age.boundary_inside",
                        outcome="success",
                    ),
                    AuditLog(
                        occurred_at=NOW - timedelta(days=2),
                        actor_type="system",
                        action="recent.second_newest",
                        outcome="success",
                    ),
                    AuditLog(
                        occurred_at=NOW - timedelta(days=1),
                        actor_type="system",
                        action="recent.newest",
                        outcome="success",
                    ),
                ]
            )

        # First verify age-only boundary with default 100,000 cap.
        result = await prune_auth_tables(writers, now=NOW, batch_size=2)
        assert result.audit_age_deleted == 1
        assert result.audit_cap_deleted == 0

        async with writers() as db:
            after_age = [
                row.action
                for row in (
                    await db.execute(select(AuditLog).order_by(AuditLog.occurred_at.asc()))
                ).scalars()
            ]
        assert after_age == [
            "age.boundary_exact",
            "age.boundary_inside",
            "recent.second_newest",
            "recent.newest",
        ]

        # Now enforce a tight cap of 2: the 2 oldest rows go first, 2 newest survive.
        age_del, cap_del = await prune_audit_log(writers, now=NOW, max_rows=2, batch_size=1)
        assert (age_del, cap_del) == (0, 2)

        async with writers() as db:
            after_cap = [
                row.action
                for row in (
                    await db.execute(select(AuditLog).order_by(AuditLog.occurred_at.asc()))
                ).scalars()
            ]
        assert after_cap == ["recent.second_newest", "recent.newest"]


@pytest.mark.integration
class TestAuditPruning100kScale:
    """Pruning 100,000 audit rows stays fast and holds SQLite's write lock briefly (R7)."""

    async def test_pruning_100k_audit_rows_meets_time_and_write_lock_bounds(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """200,000 audit rows pruned to 100,000 finish fast with short write-lock holds."""
        db_path, engine, writers = db_pair
        total_rows = 200_000
        expected_deleted = total_rows - AUDIT_LOG_MAX_ROWS
        base_us = to_epoch_us(NOW - timedelta(days=10))

        # Seed 200,000 audit rows directly in SQLite (monotonic occurred_at + id).
        con = sqlite3.connect(db_path)
        try:
            con.executemany(
                "INSERT INTO audit_log "
                "(id, occurred_at, actor_type, actor_id, actor_name, action, outcome) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    (
                        f"{i:032x}",
                        base_us + i * 1_000,
                        "user",
                        "019ad5c0-0000-7000-8000-000000000001",
                        "alice",
                        "auth.login",
                        "success",
                    )
                    for i in range(total_rows)
                ),
            )
            con.commit()
        finally:
            con.close()

        # Instrument EVERY write transaction (BEGIN IMMEDIATE -> COMMIT/ROLLBACK) on engine,
        # plus the unlocked gap between consecutive batches so external writers can interleave.
        write_tx_holds_ms: list[float] = []
        inter_batch_gaps_ms: list[float] = []
        tx_start: dict[int, float] = {}
        last_tx_end: float | None = None

        def on_begin(conn: Any) -> None:
            if not conn.get_execution_options().get(READ_SNAPSHOT):
                now_t = time.perf_counter()
                tx_start[id(conn)] = now_t
                if last_tx_end is not None:
                    inter_batch_gaps_ms.append((now_t - last_tx_end) * 1000.0)

        def on_end(conn: Any) -> None:
            nonlocal last_tx_end
            started = tx_start.pop(id(conn), None)
            if started is not None:
                now_t = time.perf_counter()
                write_tx_holds_ms.append((now_t - started) * 1000.0)
                last_tx_end = now_t

        event.listen(engine.sync_engine, "begin", on_begin)
        event.listen(engine.sync_engine, "commit", on_end)
        event.listen(engine.sync_engine, "rollback", on_end)

        # Simulate a concurrent station writer (like the Indexer) interleaving writes during prune.
        indexer_engine = create_station_engine(db_path)
        indexer_writers = async_sessionmaker(indexer_engine, expire_on_commit=False)
        indexer_wait_ms: list[float] = []

        async def simulate_indexer(stop: asyncio.Event) -> None:
            while not stop.is_set():
                t_req = time.perf_counter()
                async with write(indexer_writers) as db:
                    await db.execute(
                        select(User).limit(1)  # takes BEGIN IMMEDIATE and releases immediately
                    )
                indexer_wait_ms.append((time.perf_counter() - t_req) * 1000.0)
                await asyncio.sleep(0.01)

        stop_indexer = asyncio.Event()
        indexer_task = asyncio.create_task(simulate_indexer(stop_indexer))
        try:
            t0 = time.perf_counter()
            age_del, cap_del = await prune_audit_log(
                writers,
                now=NOW,
                max_rows=AUDIT_LOG_MAX_ROWS,
                batch_size=DEFAULT_PRUNE_BATCH_SIZE,
            )
            elapsed_s = time.perf_counter() - t0
            stop_indexer.set()
            await indexer_task
        finally:
            event.remove(engine.sync_engine, "begin", on_begin)
            event.remove(engine.sync_engine, "commit", on_end)
            event.remove(engine.sync_engine, "rollback", on_end)
            await indexer_engine.dispose()

        assert age_del == 0
        assert cap_del == expected_deleted
        assert elapsed_s < MAX_PRUNE_100K_TOTAL_S, (
            f"Pruning {expected_deleted} rows took {elapsed_s:.2f} s "
            f"(bound {MAX_PRUNE_100K_TOTAL_S:.1f} s)"
        )
        assert len(write_tx_holds_ms) >= expected_deleted // DEFAULT_PRUNE_BATCH_SIZE
        max_hold_ms = max(write_tx_holds_ms)
        assert max_hold_ms < MAX_PRUNE_100K_LOCK_HOLD_MS, (
            f"Single write transaction held SQLite lock for {max_hold_ms:.1f} ms "
            f"(bound {MAX_PRUNE_100K_LOCK_HOLD_MS:.1f} ms)"
        )
        # Batches must leave a real inter-batch unlocked gap >= 20 ms configured / >= 15 ms
        # observed so external OS writers in SQLite's 1..25 ms busy-handler backoff wake inside
        # the unlocked window rather than escalating to 50/100 ms retries (R2-F6, Finding 5).
        assert DEFAULT_PRUNE_BATCH_PAUSE_S >= 0.020
        assert inter_batch_gaps_ms
        median_gap_ms = statistics.median(inter_batch_gaps_ms)
        assert median_gap_ms >= 15.0, (
            f"Inter-batch unlocked gap was only {median_gap_ms:.2f} ms; external writers risk "
            "starvation in SQLite's exponential busy handler"
        )
        assert len(indexer_wait_ms) >= 5
        assert max(indexer_wait_ms) < MAX_PRUNE_100K_LOCK_HOLD_MS

        # Verify exact oldest 100,000 rows were removed and newest 100,000 remain.
        con = sqlite3.connect(db_path)
        try:
            remaining_count, oldest_remaining_id, newest_remaining_id = con.execute(
                "SELECT COUNT(*), MIN(id), MAX(id) FROM audit_log"
            ).fetchone()
        finally:
            con.close()

        assert remaining_count == AUDIT_LOG_MAX_ROWS
        assert oldest_remaining_id == f"{expected_deleted:032x}"
        assert newest_remaining_id == f"{total_rows - 1:032x}"

    async def test_external_process_writer_is_not_starved_during_100k_prune(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        tmp_path: Path,
    ) -> None:
        """A separate OS process writing every 5 ms is not starved across a 100k prune (R2-F6)."""
        db_path, _, writers = db_pair
        total_rows = 200_000
        base_us = to_epoch_us(NOW - timedelta(days=10))

        con = sqlite3.connect(db_path)
        try:
            con.executemany(
                "INSERT INTO audit_log "
                "(id, occurred_at, actor_type, actor_id, actor_name, action, outcome) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    (
                        f"{i:032x}",
                        base_us + i * 1_000,
                        "user",
                        "019ad5c0-0000-7000-8000-000000000001",
                        "alice",
                        "auth.login",
                        "success",
                    )
                    for i in range(total_rows)
                ),
            )
            con.commit()
        finally:
            con.close()

        ready_file = tmp_path / "writer.ready"
        stop_file = tmp_path / "writer.stop"
        helper_code = (
            "import json, pathlib, sqlite3, sys, time\n"
            "db_path, ready_p, stop_p = sys.argv[1], pathlib.Path(sys.argv[2]), "
            "pathlib.Path(sys.argv[3])\n"
            "con = sqlite3.connect(db_path, isolation_level=None, timeout=5.0)\n"
            "con.execute('PRAGMA busy_timeout = 5000')\n"
            "waits = []\n"
            "ready_p.write_text('ok')\n"
            "while not stop_p.exists():\n"
            "    t0 = time.perf_counter()\n"
            "    con.execute('BEGIN IMMEDIATE')\n"
            "    con.execute('COMMIT')\n"
            "    waits.append((time.perf_counter() - t0) * 1000.0)\n"
            "    time.sleep(0.005)\n"
            "con.close()\n"
            "print(json.dumps(waits))\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", helper_code, str(db_path), str(ready_file), str(stop_file)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.perf_counter() + 5.0
            while not ready_file.exists():
                assert time.perf_counter() < deadline, "external writer failed to start"
                await asyncio.sleep(0.01)

            t0 = time.perf_counter()
            age_del, cap_del = await prune_audit_log(
                writers,
                now=NOW,
                max_rows=AUDIT_LOG_MAX_ROWS,
                batch_size=DEFAULT_PRUNE_BATCH_SIZE,
            )
            elapsed_s = time.perf_counter() - t0
        finally:
            stop_file.write_text("stop")
            stdout, stderr = proc.communicate(timeout=10)

        assert proc.returncode == 0, stderr
        assert age_del == 0
        assert cap_del == total_rows - AUDIT_LOG_MAX_ROWS
        assert elapsed_s < MAX_PRUNE_100K_TOTAL_S
        waits_ms: list[float] = json.loads(stdout)
        assert len(waits_ms) >= 10
        assert max(waits_ms) < MAX_PRUNE_100K_LOCK_HOLD_MS, (
            f"External OS writer waited {max(waits_ms):.1f} ms during 100k prune "
            f"(bound {MAX_PRUNE_100K_LOCK_HOLD_MS:.1f} ms)"
        )
