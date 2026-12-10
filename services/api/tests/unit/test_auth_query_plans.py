"""Query plan tests for every index introduced by migration 0004 (R1, S-7).

Runs real ``EXPLAIN QUERY PLAN`` checks against the empty station schema at head
(no ``ANALYZE`` statistics, matching a real station) to verify every auth lookup
and retention query seeks its intended index without a full scan or ``TEMP B-TREE``.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from silvasonic.core.database.schema import migrate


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


def _plan(path: Path, sql: str) -> str:
    with closing(sqlite3.connect(path)) as con:
        return "\n".join(row[3] for row in con.execute("EXPLAIN QUERY PLAN " + sql))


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
        ],
    )
    def test_auth_query_uses_expected_index_without_temp_btree(
        self, auth_db: Path, sql: str, expected_index: str
    ) -> None:
        """Each auth and retention query uses its dedicated index with zero sorting overhead."""
        plan = _plan(auth_db, sql)
        assert expected_index in plan, f"Expected {expected_index} in plan:\n{plan}"
        assert "TEMP B-TREE" not in plan, f"Unexpected TEMP B-TREE in plan:\n{plan}"
