"""Integration tests for batched auth retention pruning on real SQLite files (S-7, R7).

Tests exact 1-second boundaries for sessions (30d absolute / 14d idle),
auth_throttle (24h), and audit_log (365d + 100,000-row cap, oldest first), plus
a 100,000-row audit pruning benchmark asserting both wall-clock time and max
single-transaction write-lock hold duration.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import secrets
import sqlite3
import statistics
import subprocess
import sys
import time
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from silvasonic.api.auth import retention as auth_retention
from silvasonic.api.auth.crypto import hash_password, hash_token
from silvasonic.api.auth.retention import (
    AUDIT_LOG_MAX_AGE,
    AUDIT_LOG_MAX_ROWS,
    AUDIT_LOG_REFUSAL_MAX_ROWS,
    DEFAULT_PRUNE_BATCH_PAUSE_S,
    DEFAULT_PRUNE_BATCH_SIZE,
    THROTTLE_MAX_ROWS,
    THROTTLE_RETENTION,
    TRUSTED_DEVICES_MAX_ROWS,
    prune_audit_log,
    prune_auth_age_cutoffs,
    prune_auth_row_caps,
    prune_auth_tables,
    prune_expired_sessions,
    prune_expired_trusted_devices,
    prune_stale_throttle,
    prune_throttle_cap,
    prune_trusted_devices_cap,
)
from silvasonic.api.auth.sessions import SESSION_ABSOLUTE_TTL, SESSION_IDLE_TTL
from silvasonic.api.writes import write
from silvasonic.core.database.models.auth import (
    AuditLog,
    AuthSession,
    AuthThrottle,
    TrustedDevice,
)
from silvasonic.core.database.models.system import User
from silvasonic.core.database.session import READ_SNAPSHOT, create_station_engine
from silvasonic.core.database.types import to_epoch_us
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)

#: Generous ceilings tolerated even on a loaded CI machine (Addendum #11);
#: the core non-starvation property is proved deterministically via per-tx
#: deletion counts, inter-batch pause counts, and writer interleaving points.
MAX_PRUNE_100K_TOTAL_S = 30.0
MAX_PRUNE_100K_CEILING_WAIT_MS = 2_500.0
EXPECTED_PRUNE_BATCH_SIZE = 2_000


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

    async def test_trusted_devices_age_and_split_offline_row_caps(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Offline mode (include_age_cutoffs=False) caps rows without touching wall-clock age."""
        assert THROTTLE_MAX_ROWS == 5_000
        assert TRUSTED_DEVICES_MAX_ROWS == 5_000
        assert AUDIT_LOG_REFUSAL_MAX_ROWS == 10_000
        _, _, writers = db_pair

        pw_hash = await hash_password(f"pw-{secrets.token_hex(12)}")
        user = User(username="offline-owner", password_hash=pw_hash, role="admin", active=True)

        async with write(writers) as db:
            db.add(user)
            await db.flush()
            # Expired session (should NOT be deleted when include_age_cutoffs=False).
            db.add(
                AuthSession(
                    token_hash=hash_token(secrets.token_hex(16)),
                    user_id=user.id,
                    created_at=NOW - timedelta(days=60),
                    last_used_at=NOW - timedelta(days=60),
                    expires_at=NOW - timedelta(days=30),
                )
            )
            # 4 throttle rows (some >24h old): cap to 2 keeps the 2 newest updated_at rows.
            for idx in range(4):
                db.add(
                    AuthThrottle(
                        key_hash=hash_token(f"th-{idx}"),
                        scope="account",
                        updated_at=NOW - timedelta(hours=30) + timedelta(hours=idx),
                    )
                )
            # 4 trusted devices (including expired ones): cap to 2 keeps newest created_at rows.
            for idx in range(4):
                db.add(
                    TrustedDevice(
                        token_hash=hash_token(f"td-{idx}"),
                        user_id=user.id,
                        failed_attempts=0,
                        created_at=NOW - timedelta(days=10) + timedelta(days=idx),
                        expires_at=NOW - timedelta(days=1) if idx < 3 else NOW + timedelta(days=1),
                    )
                )
            # Old (>365d) audit row: must NOT be deleted by age when include_age_cutoffs=False.
            db.add(
                AuditLog(
                    occurred_at=NOW - timedelta(days=400),
                    actor_type="user",
                    action="user.created",
                    outcome="success",
                )
            )

        # Clock-independent row caps prune only throttle and trusted_devices over cap.
        cap_result = await prune_auth_row_caps(
            writers,
            audit_max_rows=10,
            audit_refusal_max_rows=10,
            throttle_max_rows=2,
            trusted_devices_max_rows=2,
            batch_size=1,
            batch_pause_s=0.0,
        )
        assert cap_result.throttle_cap_deleted == 2
        assert cap_result.trusted_devices_cap_deleted == 2
        assert cap_result.audit_cap_deleted == 0
        assert cap_result.audit_refusal_cap_deleted == 0

        async with writers() as db:
            assert len((await db.execute(select(AuthSession))).scalars().all()) == 1
            assert len((await db.execute(select(AuditLog))).scalars().all()) == 1
            rem_th = {r.key_hash for r in (await db.execute(select(AuthThrottle))).scalars()}
            rem_td = {r.token_hash for r in (await db.execute(select(TrustedDevice))).scalars()}
        assert rem_th == {hash_token("th-2"), hash_token("th-3")}
        assert rem_td == {hash_token("td-2"), hash_token("td-3")}

        # prune_auth_tables(include_age_cutoffs=False) still skips all time-based expiry!
        offline_result = await prune_auth_tables(
            writers, now=NOW, include_age_cutoffs=False, batch_size=2, batch_pause_s=0.0
        )
        assert offline_result.sessions_deleted == 0
        assert offline_result.audit_age_deleted == 0
        assert offline_result.throttle_age_deleted == 0
        assert offline_result.trusted_devices_age_deleted == 0

        # Age cutoffs prune the expired session, >24h throttle rows, >365d audit, and expired td-2.
        age_result = await prune_auth_age_cutoffs(writers, now=NOW, batch_size=1, batch_pause_s=0.0)
        assert age_result.sessions_deleted == 1
        assert age_result.throttle_age_deleted == 2
        assert age_result.audit_age_deleted == 1
        assert age_result.trusted_devices_age_deleted == 1

        async with writers() as db:
            rem_td_after = {
                r.token_hash for r in (await db.execute(select(TrustedDevice))).scalars()
            }
        assert rem_td_after == {hash_token("td-3")}

        # Exact 1-second boundary on prune_expired_trusted_devices: <= now pruned, +1s kept.
        async with write(writers) as db:
            db.add_all(
                [
                    TrustedDevice(
                        token_hash=hash_token("td-exact"),
                        user_id=user.id,
                        failed_attempts=0,
                        created_at=NOW - timedelta(days=365),
                        expires_at=NOW,
                    ),
                    TrustedDevice(
                        token_hash=hash_token("td-plus-1s"),
                        user_id=user.id,
                        failed_attempts=0,
                        created_at=NOW - timedelta(days=365),
                        expires_at=NOW + timedelta(seconds=1),
                    ),
                ]
            )
        deleted_td = await prune_expired_trusted_devices(
            writers, now=NOW, batch_size=1, batch_pause_s=0.0
        )
        assert deleted_td == 1
        async with writers() as db:
            rem_hashes = {r.token_hash for r in (await db.execute(select(TrustedDevice))).scalars()}
        assert hash_token("td-exact") not in rem_hashes
        assert hash_token("td-plus-1s") in rem_hashes

    async def test_refusal_flood_is_capped_at_10k_and_never_evicts_non_refusal_rows(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Refusal rows have their own 10,000 cap and never push out user.created (M-6 / M7)."""
        db_path, _, writers = db_pair
        base_us = to_epoch_us(NOW - timedelta(days=5))
        old_user_created_id = f"{0:032x}"
        refusal_total = 105_000
        refusal_actions = ("denied", "auth.login_failed", "setup.failed")

        # Seed 1 old user.created row + 105,000 newer refusal rows (> 100k AND > 10k!).
        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "INSERT INTO audit_log "
                "(id, occurred_at, actor_type, actor_name, action, outcome) "
                "VALUES (?, ?, 'user', 'owner', 'user.created', 'success')",
                (old_user_created_id, base_us),
            )
            con.executemany(
                "INSERT INTO audit_log "
                "(id, occurred_at, actor_type, action, outcome) "
                "VALUES (?, ?, 'system', ?, ?)",
                (
                    (
                        f"{i + 1:032x}",
                        base_us + (i + 1) * 1_000,
                        refusal_actions[i % len(refusal_actions)],
                        "denied"
                        if refusal_actions[i % len(refusal_actions)] == "denied"
                        else "failed",
                    )
                    for i in range(refusal_total)
                ),
            )
            con.commit()
        finally:
            con.close()

        result = await prune_auth_row_caps(writers, batch_pause_s=0.0)
        assert result.audit_cap_deleted == 0
        assert result.audit_refusal_cap_deleted == refusal_total - AUDIT_LOG_REFUSAL_MAX_ROWS

        con = sqlite3.connect(db_path)
        try:
            kept_user_created = con.execute(
                "SELECT id FROM audit_log WHERE action = 'user.created'"
            ).fetchall()
            refusal_remaining = con.execute(
                "SELECT COUNT(*) FROM audit_log WHERE action != 'user.created'"
            ).fetchone()[0]
            oldest_refusal_id = con.execute(
                "SELECT MIN(id) FROM audit_log WHERE action != 'user.created'"
            ).fetchone()[0]
        finally:
            con.close()

        assert kept_user_created == [(old_user_created_id,)]
        assert refusal_remaining == AUDIT_LOG_REFUSAL_MAX_ROWS
        assert oldest_refusal_id == f"{refusal_total - AUDIT_LOG_REFUSAL_MAX_ROWS + 1:032x}"

        # Also prove non-refusal cap counts ONLY non-refusal rows even when refusals are at cap:
        # 1 old user.created + 9 more non-refusal (= 10) + 10,000 refusals with audit_max_rows=10
        # must delete 0 non-refusal rows (kills mutant counting refusals inside audit_max_rows).
        con = sqlite3.connect(db_path)
        try:
            con.executemany(
                "INSERT INTO audit_log "
                "(id, occurred_at, actor_type, actor_name, action, outcome) "
                "VALUES (?, ?, 'user', 'owner', 'settings.updated', 'success')",
                (
                    (f"{refusal_total + 10 + j:032x}", base_us + (refusal_total + 10 + j) * 1_000)
                    for j in range(9)
                ),
            )
            con.commit()
        finally:
            con.close()

        tight_result = await prune_auth_row_caps(
            writers,
            audit_max_rows=10,
            audit_refusal_max_rows=AUDIT_LOG_REFUSAL_MAX_ROWS,
            batch_pause_s=0.0,
        )
        assert tight_result.audit_cap_deleted == 0
        assert tight_result.audit_refusal_cap_deleted == 0
        con = sqlite3.connect(db_path)
        try:
            assert (
                con.execute(
                    "SELECT COUNT(*) FROM audit_log WHERE id = ?", (old_user_created_id,)
                ).fetchone()[0]
                == 1
            )
        finally:
            con.close()

    async def test_row_cap_pruning_never_runs_count_query_inside_write_transaction(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """Row-cap pruning counts once outside the lock, never COUNT inside BEGIN IMMEDIATE."""
        _, engine, writers = db_pair
        pw_hash = await hash_password(f"pw-{secrets.token_hex(12)}")
        user = User(username="count-lock-owner", password_hash=pw_hash, role="admin", active=True)

        async with write(writers) as db:
            db.add(user)
            await db.flush()
            for idx in range(10):
                db.add(
                    AuditLog(
                        occurred_at=NOW - timedelta(minutes=20) + timedelta(seconds=idx),
                        actor_type="user",
                        action="settings.updated",
                        outcome="success",
                    )
                )
                db.add(
                    AuditLog(
                        occurred_at=NOW - timedelta(minutes=20) + timedelta(seconds=idx),
                        actor_type="system",
                        action="auth.login_failed",
                        outcome="failed",
                    )
                )
                db.add(
                    AuthThrottle(
                        key_hash=hash_token(f"cap-th-{idx}"),
                        scope="account",
                        updated_at=NOW - timedelta(minutes=20) + timedelta(seconds=idx),
                    )
                )
                db.add(
                    TrustedDevice(
                        token_hash=hash_token(f"cap-td-{idx}"),
                        user_id=user.id,
                        failed_attempts=0,
                        created_at=NOW - timedelta(minutes=20) + timedelta(seconds=idx),
                        expires_at=NOW + timedelta(days=30),
                    )
                )

        in_write_tx: set[int] = set()
        count_queries_in_write_tx: list[str] = []
        deletes_in_write_tx = 0

        def on_begin(conn: Any) -> None:
            if not conn.get_execution_options().get(READ_SNAPSHOT):
                in_write_tx.add(id(conn))

        def on_before_execute(
            conn: Any,
            _cursor: Any,
            statement: str,
            _params: Any,
            _ctx: Any,
            _execmany: bool,
        ) -> None:
            nonlocal deletes_in_write_tx
            if id(conn) not in in_write_tx:
                return
            upper = statement.lstrip().upper()
            if upper.startswith("DELETE"):
                deletes_in_write_tx += 1
            elif upper.startswith("SELECT") and "COUNT(" in upper:
                count_queries_in_write_tx.append(statement)

        def on_end(conn: Any) -> None:
            in_write_tx.discard(id(conn))

        event.listen(engine.sync_engine, "begin", on_begin)
        event.listen(engine.sync_engine, "before_cursor_execute", on_before_execute)
        event.listen(engine.sync_engine, "commit", on_end)
        event.listen(engine.sync_engine, "rollback", on_end)
        try:
            result = await prune_auth_row_caps(
                writers,
                audit_max_rows=2,
                audit_refusal_max_rows=2,
                throttle_max_rows=2,
                trusted_devices_max_rows=2,
                batch_size=3,
                batch_pause_s=0.0,
            )
        finally:
            event.remove(engine.sync_engine, "begin", on_begin)
            event.remove(engine.sync_engine, "before_cursor_execute", on_before_execute)
            event.remove(engine.sync_engine, "commit", on_end)
            event.remove(engine.sync_engine, "rollback", on_end)

        assert result.audit_cap_deleted == 8
        assert result.audit_refusal_cap_deleted == 8
        assert result.throttle_cap_deleted == 8
        assert result.trusted_devices_cap_deleted == 8
        assert deletes_in_write_tx == 12  # 4 tables x 3 batches (3 + 3 + 2)
        assert count_queries_in_write_tx == [], (
            f"Found {len(count_queries_in_write_tx)} COUNT(*) queries inside write transactions: "
            f"{count_queries_in_write_tx[:2]}"
        )

    async def test_prune_auth_tables_always_enforces_row_caps_offline_and_online(
        self, db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]]
    ) -> None:
        """prune_auth_tables enforces row caps with include_age_cutoffs both False and True."""
        db_path, _, writers = db_pair
        pw_hash = await hash_password(f"pw-{secrets.token_hex(12)}")
        user = User(username="cap-owner", password_hash=pw_hash, role="admin", active=True)

        async with write(writers) as db:
            db.add(user)
            await db.flush()
            db.add(
                AuthSession(
                    token_hash=hash_token(secrets.token_hex(16)),
                    user_id=user.id,
                    created_at=NOW - timedelta(days=60),
                    last_used_at=NOW - timedelta(days=60),
                    expires_at=NOW - timedelta(days=30),
                )
            )

        # Seed THROTTLE_MAX_ROWS + 5 recent rows (all within 1 h so age pruning deletes 0).
        recent_us = to_epoch_us(NOW - timedelta(minutes=30))
        con = sqlite3.connect(db_path)
        try:
            con.executemany(
                "INSERT INTO auth_throttle (key_hash, scope, updated_at) VALUES (?, 'account', ?)",
                ((f"{i:064x}", recent_us + i) for i in range(THROTTLE_MAX_ROWS + 5)),
            )
            con.commit()
        finally:
            con.close()

        # Offline mode (include_age_cutoffs=False): enforces row cap (5 deleted), skips expiry.
        offline = await prune_auth_tables(
            writers, now=NOW, include_age_cutoffs=False, batch_pause_s=0.0
        )
        assert offline.throttle_cap_deleted == 5
        assert offline.throttle_age_deleted == 0
        assert offline.sessions_deleted == 0

        con = sqlite3.connect(db_path)
        try:
            assert (
                con.execute("SELECT COUNT(*) FROM auth_throttle").fetchone()[0] == THROTTLE_MAX_ROWS
            )
            assert con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
            # Add 5 more recent rows to prove include_age_cutoffs=True ALSO runs row caps.
            con.executemany(
                "INSERT INTO auth_throttle (key_hash, scope, updated_at) VALUES (?, 'account', ?)",
                (
                    (f"{THROTTLE_MAX_ROWS + 100 + j:064x}", recent_us + THROTTLE_MAX_ROWS + 100 + j)
                    for j in range(5)
                ),
            )
            con.commit()
        finally:
            con.close()

        online = await prune_auth_tables(
            writers, now=NOW, include_age_cutoffs=True, batch_pause_s=0.0
        )
        assert online.throttle_cap_deleted == 5
        assert online.throttle_age_deleted == 0
        assert online.sessions_deleted == 1

        con = sqlite3.connect(db_path)
        try:
            assert (
                con.execute("SELECT COUNT(*) FROM auth_throttle").fetchone()[0] == THROTTLE_MAX_ROWS
            )
            assert con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        finally:
            con.close()

    async def test_concurrent_row_cap_prunes_never_delete_below_cap(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two overlapping pruning runs never delete below the cap on any table (L-1)."""
        db_path, _, writers = db_pair
        base_us = to_epoch_us(NOW - timedelta(days=5))
        real_write = auth_retention.write

        async def _run_synchronized_pair(coro_factory: Any) -> None:
            # Synchronize both tasks right after their READ_SNAPSHOT pre-check and before their
            # first BEGIN IMMEDIATE write, making overlap deterministic regardless of CPU load.
            arrived: set[int] = set()
            both_ready = asyncio.Event()

            @asynccontextmanager
            async def _barrier_write(
                session_factory: async_sessionmaker[AsyncSession],
            ) -> AsyncGenerator[AsyncSession]:
                task_id = id(asyncio.current_task())
                if task_id not in arrived:
                    arrived.add(task_id)
                    if len(arrived) >= 2:
                        both_ready.set()
                    else:
                        await asyncio.wait_for(both_ready.wait(), timeout=5.0)
                async with real_write(session_factory) as db:
                    yield db

            monkeypatch.setattr(auth_retention, "write", _barrier_write)
            try:
                await asyncio.gather(coro_factory(), coro_factory())
            finally:
                monkeypatch.setattr(auth_retention, "write", real_write)

        # 1. Operational audit_log: 5,000 rows, cap 1,000, batch 500 -> exactly 1,000 remain.
        con = sqlite3.connect(db_path)
        try:
            con.executemany(
                "INSERT INTO audit_log "
                "(id, occurred_at, actor_type, actor_name, action, outcome) "
                "VALUES (?, ?, 'user', 'owner', 'user.created', 'success')",
                ((f"{i:032x}", base_us + i) for i in range(5_000)),
            )
            con.commit()
        finally:
            con.close()

        await _run_synchronized_pair(
            lambda: prune_auth_row_caps(
                writers, audit_max_rows=1_000, batch_size=500, batch_pause_s=0.0
            )
        )
        con = sqlite3.connect(db_path)
        try:
            op_count, op_min, op_max = con.execute(
                "SELECT COUNT(*), MIN(id), MAX(id) FROM audit_log WHERE action = 'user.created'"
            ).fetchone()
        finally:
            con.close()
        assert op_count == 1_000
        assert op_min == f"{4_000:032x}"
        assert op_max == f"{4_999:032x}"

        # 2. Refusal audit_log: 1,050 rows, cap 1,000 (single-batch excess) -> exactly 1,000 remain.
        con = sqlite3.connect(db_path)
        try:
            con.executemany(
                "INSERT INTO audit_log "
                "(id, occurred_at, actor_type, actor_name, action, outcome) "
                "VALUES (?, ?, 'system', NULL, 'denied', 'denied')",
                ((f"{10_000 + i:032x}", base_us + i) for i in range(1_050)),
            )
            con.commit()
        finally:
            con.close()

        await _run_synchronized_pair(
            lambda: prune_auth_row_caps(
                writers,
                audit_max_rows=1_000,
                audit_refusal_max_rows=1_000,
                batch_size=2_000,
                batch_pause_s=0.0,
            )
        )
        con = sqlite3.connect(db_path)
        try:
            ref_count = con.execute(
                "SELECT COUNT(*) FROM audit_log WHERE action = 'denied'"
            ).fetchone()[0]
        finally:
            con.close()
        assert ref_count == 1_000

        # 3. auth_throttle & trusted_devices: 500 rows each, cap 100 -> exactly 100 remain each.
        pw_hash = await hash_password(f"pw-{secrets.token_hex(12)}")
        user = User(username="overlap-owner", password_hash=pw_hash, role="admin", active=True)
        async with write(writers) as db:
            db.add(user)
            await db.flush()
            owner_id_hex = user.id.hex

        con = sqlite3.connect(db_path)
        try:
            con.executemany(
                "INSERT INTO auth_throttle (key_hash, scope, updated_at) VALUES (?, 'account', ?)",
                ((f"{i:064x}", base_us + (i // 5)) for i in range(500)),
            )
            con.executemany(
                "INSERT INTO trusted_devices "
                "(token_hash, user_id, failed_attempts, created_at, expires_at) "
                "VALUES (?, ?, 0, ?, ?)",
                (
                    (f"{i:064x}", owner_id_hex, base_us + (i // 5), base_us + 86_400_000_000)
                    for i in range(500)
                ),
            )
            con.commit()
        finally:
            con.close()

        await _run_synchronized_pair(
            lambda: prune_throttle_cap(writers, max_rows=100, batch_size=50, batch_pause_s=0.0)
        )
        await _run_synchronized_pair(
            lambda: prune_trusted_devices_cap(
                writers, max_rows=100, batch_size=50, batch_pause_s=0.0
            )
        )

        con = sqlite3.connect(db_path)
        try:
            assert con.execute("SELECT COUNT(*) FROM auth_throttle").fetchone()[0] == 100
            assert con.execute("SELECT COUNT(*) FROM trusted_devices").fetchone()[0] == 100
        finally:
            con.close()


@pytest.mark.integration
class TestAuditPruning100kScale:
    """Pruning 100,000 audit rows stays batched, paused, and non-starving (R7, Addendum #11)."""

    async def test_pruning_100k_audit_rows_meets_time_and_write_lock_bounds(
        self,
        db_pair: tuple[Path, AsyncEngine, async_sessionmaker[AsyncSession]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """200,000 rows pruned to 100,000 prove deterministic batching, pauses, and interleaving."""
        db_path, engine, writers = db_pair
        total_rows = 200_000
        expected_deleted = total_rows - AUDIT_LOG_MAX_ROWS
        expected_batches = expected_deleted // EXPECTED_PRUNE_BATCH_SIZE
        base_us = to_epoch_us(NOW - timedelta(days=10))

        # Seed 200,000 non-refusal audit rows directly in SQLite (monotonic occurred_at + id).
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

        # Spy on inter-batch asyncio.sleep calls without bypassing the real pause.
        pause_calls: list[float] = []
        real_sleep = asyncio.sleep

        async def _spy_sleep(delay: float) -> None:
            pause_calls.append(delay)
            await real_sleep(delay)

        monkeypatch.setattr(auth_retention.asyncio, "sleep", _spy_sleep)

        # Instrument EVERY write transaction on engine: rows deleted per tx + hold/gap durations.
        write_tx_holds_ms: list[float] = []
        inter_batch_gaps_ms: list[float] = []
        tx_deleted_rows: list[int] = []
        tx_start: dict[int, float] = {}
        tx_deletes: dict[int, int] = {}
        last_tx_end: float | None = None
        batches_completed = 0

        def on_begin(conn: Any) -> None:
            if not conn.get_execution_options().get(READ_SNAPSHOT):
                now_t = time.perf_counter()
                tx_start[id(conn)] = now_t
                tx_deletes[id(conn)] = 0
                if last_tx_end is not None:
                    inter_batch_gaps_ms.append((now_t - last_tx_end) * 1000.0)

        def on_after_execute(
            conn: Any,
            cursor: Any,
            statement: str,
            _params: Any,
            _ctx: Any,
            _execmany: bool,
        ) -> None:
            if id(conn) in tx_deletes and statement.lstrip().upper().startswith("DELETE"):
                tx_deletes[id(conn)] += max(0, int(cursor.rowcount or 0))

        def on_end(conn: Any) -> None:
            nonlocal last_tx_end, batches_completed
            started = tx_start.pop(id(conn), None)
            deleted_in_tx = tx_deletes.pop(id(conn), 0)
            if started is not None:
                now_t = time.perf_counter()
                write_tx_holds_ms.append((now_t - started) * 1000.0)
                if deleted_in_tx > 0:
                    tx_deleted_rows.append(deleted_in_tx)
                    batches_completed += 1
                last_tx_end = now_t

        event.listen(engine.sync_engine, "begin", on_begin)
        event.listen(engine.sync_engine, "after_cursor_execute", on_after_execute)
        event.listen(engine.sync_engine, "commit", on_end)
        event.listen(engine.sync_engine, "rollback", on_end)

        # Simulate a concurrent station writer (like the Indexer) interleaving writes during prune.
        indexer_engine = create_station_engine(db_path)
        indexer_writers = async_sessionmaker(indexer_engine, expire_on_commit=False)
        indexer_wait_ms: list[float] = []
        indexer_interleave_batches: list[int] = []

        async def simulate_indexer(stop: asyncio.Event) -> None:
            while not stop.is_set():
                t_req = time.perf_counter()
                async with write(indexer_writers) as db:
                    await db.execute(
                        select(User).limit(1)  # takes BEGIN IMMEDIATE and releases immediately
                    )
                indexer_wait_ms.append((time.perf_counter() - t_req) * 1000.0)
                indexer_interleave_batches.append(batches_completed)
                await real_sleep(0.01)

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
            event.remove(engine.sync_engine, "after_cursor_execute", on_after_execute)
            event.remove(engine.sync_engine, "commit", on_end)
            event.remove(engine.sync_engine, "rollback", on_end)
            await indexer_engine.dispose()

        assert age_del == 0
        assert cap_del == expected_deleted
        assert elapsed_s < MAX_PRUNE_100K_TOTAL_S, (
            f"Pruning {expected_deleted} rows took {elapsed_s:.2f} s "
            f"(bound {MAX_PRUNE_100K_TOTAL_S:.1f} s)"
        )

        # Deterministic batch-size & transaction-count proof (kills single-tx and 10x-batch).
        assert DEFAULT_PRUNE_BATCH_SIZE <= EXPECTED_PRUNE_BATCH_SIZE
        assert len(tx_deleted_rows) >= expected_batches, (
            f"Expected at least {expected_batches} batch transactions, got {len(tx_deleted_rows)}"
        )
        assert max(tx_deleted_rows) <= EXPECTED_PRUNE_BATCH_SIZE, (
            f"Single write transaction deleted {max(tx_deleted_rows)} rows "
            f"(cap {EXPECTED_PRUNE_BATCH_SIZE})"
        )
        assert sum(tx_deleted_rows) == expected_deleted

        # Deterministic inter-batch pause proof (kills zero-pause mutant).
        assert DEFAULT_PRUNE_BATCH_PAUSE_S >= 0.020
        assert len(pause_calls) >= len(tx_deleted_rows) - 1, (
            f"Expected pause between consecutive batches (>= {len(tx_deleted_rows) - 1}), "
            f"got {len(pause_calls)}"
        )
        assert all(p >= 0.020 for p in pause_calls), (
            f"Pause below 20 ms observed: {pause_calls[:5]}"
        )
        assert inter_batch_gaps_ms
        median_gap_ms = statistics.median(inter_batch_gaps_ms)
        assert median_gap_ms >= 15.0, (
            f"Inter-batch unlocked gap median was only {median_gap_ms:.2f} ms"
        )

        # Deterministic interleaving proof: competing writer gets in between batches repeatedly.
        mid_batches = sorted(
            {b for b in indexer_interleave_batches if 0 < b < len(tx_deleted_rows)}
        )
        assert len(mid_batches) >= max(5, len(tx_deleted_rows) // 5), (
            f"Competing writer only interleaved at {len(mid_batches)} batch boundaries "
            f"out of {len(tx_deleted_rows)}"
        )
        # No long starvation stretch across consecutive batches (at least 1 commit per 10 batches).
        boundaries = [0, *mid_batches, len(tx_deleted_rows)]
        max_batch_gap = max(b - a for a, b in itertools.pairwise(boundaries))
        assert max_batch_gap <= 10, (
            f"Competing writer was locked out across {max_batch_gap} consecutive batches"
        )

        # Generous wall-clock ceiling catches hangs without flaking under heavy CPU contention.
        assert max(write_tx_holds_ms) < MAX_PRUNE_100K_CEILING_WAIT_MS
        assert max(indexer_wait_ms) < MAX_PRUNE_100K_CEILING_WAIT_MS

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
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A separate OS process interleaves commits across a 100k prune (Addendum #11)."""
        db_path, _, writers = db_pair
        total_rows = 200_000
        expected_deleted = total_rows - AUDIT_LOG_MAX_ROWS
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

        pause_calls: list[float] = []
        real_sleep = asyncio.sleep

        async def _spy_sleep(delay: float) -> None:
            pause_calls.append(delay)
            await real_sleep(delay)

        monkeypatch.setattr(auth_retention.asyncio, "sleep", _spy_sleep)

        ready_file = tmp_path / "writer.ready"
        stop_file = tmp_path / "writer.stop"
        helper_code = (
            "import json, pathlib, sqlite3, sys, time\n"
            "db_path, ready_p, stop_p = sys.argv[1], pathlib.Path(sys.argv[2]), "
            "pathlib.Path(sys.argv[3])\n"
            "con = sqlite3.connect(db_path, isolation_level=None, timeout=5.0)\n"
            "con.execute('PRAGMA busy_timeout = 5000')\n"
            "samples = []\n"
            "ready_p.write_text('ok')\n"
            "while not stop_p.exists():\n"
            "    t0 = time.perf_counter()\n"
            "    con.execute('BEGIN IMMEDIATE')\n"
            "    row = con.execute("
            "        'SELECT id FROM audit_log ORDER BY occurred_at ASC, id ASC LIMIT 1'"
            "    ).fetchone()\n"
            "    con.execute('COMMIT')\n"
            "    wait_ms = (time.perf_counter() - t0) * 1000.0\n"
            "    samples.append((wait_ms, int(row[0], 16) if row else -1))\n"
            "    time.sleep(0.005)\n"
            "con.close()\n"
            "print(json.dumps(samples))\n"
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
                await real_sleep(0.01)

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
        assert cap_del == expected_deleted
        assert elapsed_s < MAX_PRUNE_100K_TOTAL_S
        assert len(pause_calls) >= (expected_deleted // EXPECTED_PRUNE_BATCH_SIZE) - 1
        assert all(p >= 0.020 for p in pause_calls)

        samples: list[list[float | int]] = json.loads(stdout)
        waits_ms = [float(s[0]) for s in samples]
        positions = [int(s[1]) for s in samples]
        assert len(waits_ms) >= 10

        # Deterministic interleaving proof: the external OS writer committed in between
        # at least 10 distinct intermediate batches (0 < oldest_id < 100,000), proving
        # neither a single-tx delete nor a 10x batch size occurred.
        mid_positions = sorted({pos for pos in positions if 0 < pos < expected_deleted})
        assert len(mid_positions) >= 10, (
            f"External OS writer observed only {len(mid_positions)} intermediate batch states: "
            f"{mid_positions[:10]}"
        )
        # Generous ceiling catches hangs while deterministic interleaving proves non-starvation.
        assert max(waits_ms) < MAX_PRUNE_100K_CEILING_WAIT_MS, (
            f"External OS writer max wait {max(waits_ms):.1f} ms "
            f"(bound {MAX_PRUNE_100K_CEILING_WAIT_MS:.1f} ms)"
        )
