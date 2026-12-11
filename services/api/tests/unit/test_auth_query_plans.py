"""Query plan tests for every index introduced by migration 0004 (R1, S-7).

Runs real ``EXPLAIN QUERY PLAN`` checks against the empty station schema at head
(no ``ANALYZE`` statistics, matching a real station) to verify every auth lookup
and retention query seeks its intended index without a full scan or ``TEMP B-TREE``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from silvasonic.api import recover_admin
from silvasonic.api.auth import audit as auth_audit
from silvasonic.api.auth.retention import (
    prune_auth_age_cutoffs,
    prune_auth_row_caps,
)
from silvasonic.api.auth.tokens import revoke_user_tokens
from silvasonic.core.database.models.auth import AuditLog
from silvasonic.core.database.schema import migrate
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.ids import uuid7
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


@pytest.fixture
def auth_db(tmp_path: Path) -> Path:
    """Empty station SQLite file migrated to head, without ANALYZE stats."""
    path = tmp_path / "plans.db"
    con = sqlite3.connect(path, isolation_level=None)
    try:
        migrate(con)
    finally:
        con.close()
    return path


def _plan(path: Path, sql: str, params: Sequence[object] = ()) -> str:
    with closing(sqlite3.connect(path)) as con:
        return "\n".join(row[3] for row in con.execute("EXPLAIN QUERY PLAN " + sql, params))


@pytest.mark.unit
class TestAuthQueryPlans:
    """Every index in 0004_auth.sql serves a real query with no TEMP B-TREE."""

    @pytest.mark.parametrize(
        ("sql", "expected_index"),
        [
            (
                "SELECT id FROM sessions WHERE token_hash = 'a'",
                "sqlite_autoindex_sessions_2",
            ),
            (
                "SELECT id FROM sessions WHERE user_id = 'u'",
                "ix_sessions_user_id",
            ),
            (
                "SELECT id FROM sessions WHERE expires_at <= 100 "
                "ORDER BY expires_at ASC LIMIT 2000",
                "ix_sessions_expires_at",
            ),
            (
                "SELECT id FROM sessions WHERE last_used_at <= 100 "
                "ORDER BY last_used_at ASC LIMIT 2000",
                "ix_sessions_last_used_at",
            ),
            (
                "SELECT id FROM api_tokens WHERE token_hash = 'a'",
                "sqlite_autoindex_api_tokens_2",
            ),
            (
                "SELECT id FROM api_tokens WHERE user_id = 'u'",
                "ix_api_tokens_user_id",
            ),
            (
                "SELECT id FROM api_tokens WHERE owner_type = 'station'",
                "ix_api_tokens_owner_type",
            ),
            (
                "SELECT key_hash FROM auth_throttle WHERE updated_at < 100 "
                "ORDER BY updated_at ASC LIMIT 2000",
                "ix_auth_throttle_updated_at",
            ),
            (
                "SELECT id FROM audit_log ORDER BY occurred_at DESC, id DESC LIMIT 50",
                "ix_audit_log_occurred_at",
            ),
            (
                "SELECT id FROM audit_log WHERE occurred_at < 100 "
                "ORDER BY occurred_at ASC, id ASC LIMIT 2000",
                "ix_audit_log_occurred_at",
            ),
            (
                "SELECT id FROM audit_log ORDER BY occurred_at ASC, id ASC LIMIT 2000",
                "ix_audit_log_occurred_at",
            ),
            (
                "SELECT id FROM audit_log WHERE actor_id = 'u' "
                "ORDER BY occurred_at DESC, id DESC LIMIT 50",
                "ix_audit_log_actor_id",
            ),
            (
                "SELECT id FROM audit_log WHERE action = 'auth.login' "
                "ORDER BY occurred_at DESC, id DESC LIMIT 50",
                "ix_audit_log_action",
            ),
            (
                "SELECT spent_at FROM spent_setup_codes WHERE code_hash = 'a'",
                "sqlite_autoindex_spent_setup_codes_1",
            ),
            (
                "SELECT token_hash FROM trusted_devices WHERE user_id = 'u'",
                "ix_trusted_devices_user_id",
            ),
            (
                "SELECT token_hash FROM trusted_devices WHERE user_id = 'u' "
                "ORDER BY created_at ASC LIMIT 32",
                "ix_trusted_devices_user_id",
            ),
            (
                "SELECT token_hash FROM trusted_devices WHERE expires_at <= 100 "
                "ORDER BY expires_at ASC LIMIT 2000",
                "ix_trusted_devices_expires_at",
            ),
            (
                "SELECT token_hash FROM trusted_devices ORDER BY created_at ASC LIMIT 2000",
                "ix_trusted_devices_created_at",
            ),
            (
                "SELECT updated_at, rowid FROM auth_throttle "
                "ORDER BY updated_at DESC, rowid DESC LIMIT 1 OFFSET 5000",
                "ix_auth_throttle_updated_at",
            ),
            (
                "SELECT created_at, rowid FROM trusted_devices "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1 OFFSET 5000",
                "ix_trusted_devices_created_at",
            ),
            (
                "DELETE FROM auth_throttle WHERE scope = 'setup'",
                "ix_auth_throttle_scope",
            ),
            (
                "SELECT COUNT(*) FROM auth_throttle WHERE scope = 'account' "
                "AND updated_at > 100 AND updated_at <= 200 AND key_hash != 'a'",
                "ix_auth_throttle_scope",
            ),
        ],
    )
    def test_auth_query_uses_expected_index_without_temp_btree(
        self, auth_db: Path, sql: str, expected_index: str
    ) -> None:
        """Each auth and retention query uses its dedicated index with zero sorting overhead."""
        plan = _plan(auth_db, sql)
        assert expected_index in plan, f"Expected {expected_index} in plan:\n{plan}"
        assert "TEMP B-TREE" not in plan, f"Unexpected TEMP B-TREE in plan:\n{plan}"

    async def test_revoke_user_tokens_query_plan_uses_user_id_index(self, auth_db: Path) -> None:
        """revoke_user_tokens() emits an UPDATE whose SQLite plan seeks ix_api_tokens_user_id."""
        engine = create_async_engine(f"sqlite+aiosqlite:///{auth_db}")
        captured: list[tuple[str, Sequence[object]]] = []

        def _record_sql(
            _conn: object,
            _cursor: object,
            statement: str,
            parameters: object,
            _context: object,
            _executemany: bool,
        ) -> None:
            if statement.lstrip().upper().startswith("UPDATE API_TOKENS"):
                params = list(parameters) if isinstance(parameters, (list, tuple)) else []
                captured.append((statement, params))

        event.listen(engine.sync_engine, "before_cursor_execute", _record_sql)
        try:
            maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
            async with maker() as db:
                await revoke_user_tokens(db, uuid7())
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _record_sql)
            await engine.dispose()

        assert len(captured) == 1
        sql, params = captured[0]
        plan = _plan(auth_db, sql, params)
        assert "ix_api_tokens_user_id" in plan, f"Expected ix_api_tokens_user_id in plan:\n{plan}"
        assert "ix_api_tokens_owner_type" not in plan, (
            f"Redundant owner_type predicate misled SQLite planner:\n{plan}"
        )
        assert "TEMP B-TREE" not in plan, f"Unexpected TEMP B-TREE in plan:\n{plan}"

    def test_recover_admin_token_revocation_query_plan_uses_user_id_index(
        self, auth_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """recover_reset_admin_password() revokes personal tokens via ix_api_tokens_user_id."""
        admin_id = uuid7().hex
        with closing(sqlite3.connect(auth_db)) as con:
            con.execute(
                "INSERT INTO users (id, username, password_hash, role, active) "
                "VALUES (?, 'admin', '$argon2id$v=19$m=65536,t=3,p=4$salt$hash', 'admin', 1)",
                (admin_id,),
            )
            con.commit()

        traced: list[str] = []
        real_open = recover_admin._open_for_recovery

        def _tracing_open(database: Path, *, lock_timeout_s: float) -> sqlite3.Connection:
            conn = real_open(database, lock_timeout_s=lock_timeout_s)
            conn.set_trace_callback(traced.append)
            return conn

        monkeypatch.setattr(recover_admin, "_open_for_recovery", _tracing_open)
        recover_admin.recover_reset_admin_password(auth_db, "admin", "new-admin-passphrase-2026")

        token_updates = [
            stmt for stmt in traced if stmt.lstrip().upper().startswith("UPDATE API_TOKENS")
        ]
        assert len(token_updates) == 1
        plan = _plan(auth_db, token_updates[0])
        assert "ix_api_tokens_user_id" in plan, f"Expected ix_api_tokens_user_id in plan:\n{plan}"
        assert "ix_api_tokens_owner_type" not in plan, (
            f"Redundant owner_type predicate misled SQLite planner:\n{plan}"
        )
        assert "TEMP B-TREE" not in plan, f"Unexpected TEMP B-TREE in plan:\n{plan}"

    async def test_retention_orm_batch_deletes_use_target_indexes(self, auth_db: Path) -> None:
        """All ORM batch DELETEs in retention.py seek their index with no TEMP B-TREE."""
        now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
        # Seed rows so cap DELETEs execute alongside age-cutoff DELETEs.
        admin_id = uuid7().hex
        with closing(sqlite3.connect(auth_db)) as con:
            con.execute(
                "INSERT INTO users (id, username, password_hash, role, active) "
                "VALUES (?, 'plan-admin', '$argon2id$v=19$m=65536,t=3,p=4$salt$hash', 'admin', 1)",
                (admin_id,),
            )
            con.execute(
                "INSERT INTO audit_log (id, occurred_at, actor_type, action, outcome) "
                "VALUES (?, ?, 'system', 'auth.seed', 'success')",
                (uuid7().hex, to_epoch_us(now)),
            )
            con.execute(
                "INSERT INTO audit_log (id, occurred_at, actor_type, action, outcome) "
                "VALUES (?, ?, 'system', 'auth.login_failed', 'failed')",
                (uuid7().hex, to_epoch_us(now)),
            )
            con.execute(
                "INSERT INTO auth_throttle (key_hash, scope, updated_at) VALUES (?, 'account', ?)",
                ("a" * 64, to_epoch_us(now)),
            )
            con.execute(
                "INSERT INTO trusted_devices "
                "(token_hash, user_id, failed_attempts, created_at, expires_at) "
                "VALUES (?, ?, 0, ?, ?)",
                ("b" * 64, admin_id, to_epoch_us(now), to_epoch_us(now) + 3_600_000_000),
            )
            con.commit()

        engine = create_station_engine(auth_db)
        captured: list[tuple[str, Sequence[object]]] = []

        def _record_delete(
            _conn: object,
            _cursor: object,
            statement: str,
            parameters: object,
            _context: object,
            _executemany: bool,
        ) -> None:
            if statement.lstrip().upper().startswith("DELETE FROM"):
                params = list(parameters) if isinstance(parameters, (list, tuple)) else []
                captured.append((statement, params))

        event.listen(engine.sync_engine, "before_cursor_execute", _record_delete)
        try:
            writers = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
            await prune_auth_age_cutoffs(writers, now=now, batch_size=2_000, batch_pause_s=0.0)
            await prune_auth_row_caps(
                writers,
                audit_max_rows=0,
                audit_refusal_max_rows=0,
                throttle_max_rows=0,
                trusted_devices_max_rows=0,
                batch_size=2_000,
                batch_pause_s=0.0,
            )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _record_delete)
            await engine.dispose()

        expected_indexes = [
            "ix_sessions_expires_at",
            "ix_sessions_last_used_at",
            "ix_auth_throttle_updated_at",
            "ix_audit_log_occurred_at",
            "ix_trusted_devices_expires_at",
            "ix_audit_log_occurred_at",
            "ix_audit_log_occurred_at",
            "ix_auth_throttle_updated_at",
            "ix_trusted_devices_created_at",
        ]
        assert len(captured) == len(expected_indexes)
        for (sql, params), expected_index in zip(captured, expected_indexes, strict=True):
            assert "RETURNING" not in sql.upper()
            plan = _plan(auth_db, sql, params)
            assert expected_index in plan, f"Expected {expected_index} in plan for {sql}:\n{plan}"
            assert "TEMP B-TREE" not in plan, f"Unexpected TEMP B-TREE for {sql}:\n{plan}"


@pytest.mark.unit
class TestAuditRefusalPredicate:
    """Python and SQL refusal predicates share one vocabulary (Addendum #5 / L-4)."""

    async def test_python_and_sql_refusal_predicates_share_single_suffix_vocabulary(
        self, auth_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """is_refusal_audit_action() and audit_refusal_clause() agree and track suffixes."""
        actions = [
            "denied",
            "auth.login_failed",
            "setup.failed",
            "auth.denied",
            "user.created",
            "auth.login",
            "denied.extra",
            "failed",
            "token.rejected",
        ]
        now_us = to_epoch_us(datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC))
        with closing(sqlite3.connect(auth_db)) as con:
            con.executemany(
                "INSERT INTO audit_log (id, occurred_at, actor_type, action, outcome) "
                "VALUES (?, ?, 'system', ?, 'failed')",
                ((uuid7().hex, now_us + idx, action) for idx, action in enumerate(actions)),
            )
            con.commit()

        engine = create_async_engine(f"sqlite+aiosqlite:///{auth_db}")
        try:
            maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
            async with maker() as db:
                sql_default = set(
                    (
                        await db.execute(
                            select(AuditLog.action).where(auth_audit.audit_refusal_clause())
                        )
                    ).scalars()
                )
            py_default = {a for a in actions if auth_audit.is_refusal_audit_action(a)}
            assert sql_default == {"denied", "auth.login_failed", "setup.failed", "auth.denied"}
            assert py_default == sql_default

            # Adding a suffix in AUDIT_REFUSAL_SUFFIXES MUST update both Python and SQL.
            monkeypatch.setattr(
                auth_audit,
                "AUDIT_REFUSAL_SUFFIXES",
                (*auth_audit.AUDIT_REFUSAL_SUFFIXES, ".rejected"),
            )
            async with maker() as db:
                sql_extended = set(
                    (
                        await db.execute(
                            select(AuditLog.action).where(auth_audit.audit_refusal_clause())
                        )
                    ).scalars()
                )
            py_extended = {a for a in actions if auth_audit.is_refusal_audit_action(a)}
            assert "token.rejected" in py_extended
            assert sql_extended == py_extended
        finally:
            await engine.dispose()
