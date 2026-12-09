"""Unit tests for the read-only SQL query validator."""

from __future__ import annotations

import pytest
from silvasonic.db_viewer.sql_guard import ReadOnlyQueryError, validate_read_only_sql


@pytest.mark.unit
class TestValidateReadOnlySqlAllowed:
    """Valid read-only SQLite statements are accepted."""

    @pytest.mark.parametrize(
        "query",
        [
            pytest.param("SELECT * FROM recordings", id="simple-select"),
            pytest.param(
                "select id, filename from recordings limit 10;", id="lowercase-trailing-semi"
            ),
            pytest.param(
                "SELECT * FROM settings WHERE section = 'DELETE'",
                id="mutating-keyword-in-string-literal",
            ),
            pytest.param(
                'SELECT "update", "delete" FROM settings',
                id="mutating-keyword-in-quoted-ident",
            ),
            pytest.param(
                "SELECT replace(section, '_', '-') FROM settings",
                id="scalar-replace-function",
            ),
            pytest.param(
                "WITH recent AS (SELECT * FROM recordings LIMIT 5) SELECT * FROM recent",
                id="cte-select",
            ),
            pytest.param("VALUES (1, 'a'), (2, 'b')", id="values"),
            pytest.param("EXPLAIN SELECT * FROM recordings", id="explain-select"),
            pytest.param(
                "EXPLAIN QUERY PLAN SELECT * FROM recordings WHERE id = 1",
                id="explain-query-plan",
            ),
            pytest.param("PRAGMA table_info(recordings)", id="pragma-table-info"),
            pytest.param("PRAGMA table_info('recordings')", id="pragma-table-info-quoted"),
            pytest.param("PRAGMA main.table_info(recordings)", id="pragma-schema-qualified"),
            pytest.param("PRAGMA journal_mode", id="pragma-journal-mode-read"),
            pytest.param("PRAGMA query_only", id="pragma-query-only-read"),
            pytest.param("PRAGMA database_list", id="pragma-database-list"),
            pytest.param("-- leading comment\nSELECT 1", id="leading-line-comment"),
            pytest.param("/* block comment */ SELECT 1", id="leading-block-comment"),
        ],
    )
    def test_read_only_query_allowed(self, query: str) -> None:
        assert validate_read_only_sql(query) == query.strip()


@pytest.mark.unit
class TestValidateReadOnlySqlRejected:
    """Mutating, multi-statement, and write-PRAGMA queries are rejected."""

    @pytest.mark.parametrize(
        "query",
        [
            pytest.param("", id="empty"),
            pytest.param("   \n\t  ", id="whitespace"),
            pytest.param("-- only a comment", id="comment-only"),
            pytest.param(";", id="lone-semicolon"),
            pytest.param(
                "INSERT INTO settings (section, value) VALUES ('x', '{}')",
                id="insert",
            ),
            pytest.param("UPDATE settings SET value = '{}'", id="update"),
            pytest.param("DELETE FROM settings", id="delete"),
            pytest.param("DROP TABLE settings", id="drop-table"),
            pytest.param("ALTER TABLE settings ADD COLUMN evil TEXT", id="alter-table"),
            pytest.param("CREATE TABLE evil (id INTEGER)", id="create-table"),
            pytest.param(
                "REPLACE INTO settings (section, value) VALUES ('x', '{}')",
                id="replace-into",
            ),
            pytest.param("VACUUM", id="vacuum"),
            pytest.param("ATTACH DATABASE '/tmp/evil.db' AS evil", id="attach"),
            pytest.param("DETACH DATABASE main", id="detach"),
            pytest.param("REINDEX", id="reindex"),
            pytest.param("BEGIN IMMEDIATE", id="begin"),
            pytest.param("COMMIT", id="commit"),
            pytest.param("ROLLBACK", id="rollback"),
            pytest.param("PRAGMA query_only = OFF", id="pragma-query-only-off"),
            pytest.param("PRAGMA query_only = 0", id="pragma-query-only-zero"),
            pytest.param("PRAGMA query_only(0)", id="pragma-query-only-call"),
            pytest.param("PRAGMA journal_mode = DELETE", id="pragma-journal-mode-write"),
            pytest.param("PRAGMA user_version = 999", id="pragma-user-version-write"),
            pytest.param("PRAGMA wal_checkpoint(TRUNCATE)", id="pragma-wal-checkpoint"),
            pytest.param("PRAGMA writable_schema = ON", id="pragma-writable-schema"),
            pytest.param("SELECT 1; DELETE FROM settings;", id="multi-statement"),
            pytest.param("/* SELECT 1 */ DELETE FROM settings", id="block-comment-smuggle"),
            pytest.param("-- SELECT 1\nDROP TABLE settings", id="line-comment-smuggle"),
            pytest.param(
                "WITH x AS (SELECT 1) INSERT INTO settings (section, value) VALUES ('a', '{}')",
                id="cte-insert",
            ),
            pytest.param("EXPLAIN DELETE FROM settings", id="explain-delete"),
            pytest.param("/* unterminated comment SELECT 1", id="unterminated-comment"),
            pytest.param("SELECT 'unterminated", id="unterminated-string"),
        ],
    )
    def test_mutating_or_invalid_query_rejected(self, query: str) -> None:
        with pytest.raises(ReadOnlyQueryError):
            validate_read_only_sql(query)
