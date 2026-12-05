"""The numbered SQL files and the loop that applies them (ADR-0039 format)."""

import sqlite3
from pathlib import Path

import pytest
from silvasonic.fleet.database import (
    MigrationError,
    SchemaVersionError,
    ensure_schema,
    load_migrations,
    migrations,
    split_statements,
)


def _connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.isolation_level = None
    return connection


def _version(connection: sqlite3.Connection) -> int:
    return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _tables(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {row[0] for row in rows}


@pytest.mark.unit
class TestSplitStatements:
    def test_statements_are_split_where_sqlite_ends_them(self) -> None:
        sql = "CREATE TABLE a (x TEXT);\n-- a comment\nINSERT INTO a VALUES ('1;2 -- no');\n"
        assert split_statements(sql) == (
            "CREATE TABLE a (x TEXT);",
            "-- a comment\nINSERT INTO a VALUES ('1;2 -- no');",
        )

    def test_a_trailing_comment_is_no_statement(self) -> None:
        assert split_statements("CREATE TABLE a (x TEXT);\n-- the end\n") == (
            "CREATE TABLE a (x TEXT);",
        )

    def test_text_that_ends_inside_a_statement_is_refused(self) -> None:
        with pytest.raises(MigrationError, match="ends inside a statement"):
            split_statements("CREATE TABLE a (x TEXT", source="0002_broken.sql")


@pytest.mark.unit
class TestLoadMigrations:
    def test_the_shipped_files_are_numbered_without_a_gap(self) -> None:
        shipped = migrations()
        assert len(shipped) >= 1
        assert all(statements for statements in shipped)

    def test_a_gap_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "0001_first.sql").write_text("CREATE TABLE a (x TEXT);\n")
        (tmp_path / "0003_third.sql").write_text("CREATE TABLE c (x TEXT);\n")
        with pytest.raises(MigrationError, match="numbered 1 to 2"):
            load_migrations(tmp_path)

    @pytest.mark.parametrize(
        "name", ["first.sql", "1_first.sql", "0001_First.sql", "0001-first.sql"]
    )
    def test_a_file_named_otherwise_is_refused(self, tmp_path: Path, name: str) -> None:
        (tmp_path / name).write_text("CREATE TABLE a (x TEXT);\n")
        with pytest.raises(MigrationError, match=r"NNNN_<name>\.sql"):
            load_migrations(tmp_path)

    def test_other_files_are_ignored(self, tmp_path: Path) -> None:
        (tmp_path / "0001_first.sql").write_text("CREATE TABLE a (x TEXT);\n")
        (tmp_path / "README.md").write_text("notes")
        assert load_migrations(tmp_path) == (("CREATE TABLE a (x TEXT);",),)


@pytest.mark.unit
class TestEnsureSchema:
    def test_a_new_database_gets_every_table(self) -> None:
        connection = _connection()
        ensure_schema(connection)
        assert _version(connection) == len(migrations())
        assert _tables(connection) == {
            "stations",
            "station_tokens",
            "report_samples",
            "daily_counts",
            "alerts",
        }

    def test_every_table_is_strict(self) -> None:
        connection = _connection()
        ensure_schema(connection)
        rows = connection.execute(
            "SELECT name, strict FROM pragma_table_list WHERE schema = 'main'"
        )
        assert all(strict for name, strict in rows if not name.startswith("sqlite_"))

    def test_a_current_database_is_left_alone(self) -> None:
        connection = _connection()
        ensure_schema(connection)
        connection.execute("INSERT INTO daily_counts VALUES ('a', 1, 2, 3)")
        ensure_schema(connection)
        assert connection.execute("SELECT count(*) FROM daily_counts").fetchone()[0] == 1

    def test_only_the_pending_files_are_applied(self) -> None:
        connection = _connection()
        first = ("CREATE TABLE a (x TEXT);",)
        second = ("CREATE TABLE b (x TEXT);", "INSERT INTO a VALUES ('kept');")
        ensure_schema(connection, (first,))
        ensure_schema(connection, (first, second))
        assert _version(connection) == 2
        assert connection.execute("SELECT x FROM a").fetchall() == [("kept",)]

    def test_a_failing_file_leaves_version_and_schema_untouched(self) -> None:
        connection = _connection()
        first = ("CREATE TABLE a (x TEXT);",)
        ensure_schema(connection, (first,))
        broken = ("CREATE TABLE b (x TEXT);", "INSERT INTO missing VALUES (1);")
        third = ("CREATE TABLE c (x TEXT);",)
        with pytest.raises(sqlite3.OperationalError):
            ensure_schema(connection, (first, broken, third))
        assert _version(connection) == 1
        assert _tables(connection) == {"a"}

    def test_a_database_of_a_newer_server_is_refused(self) -> None:
        connection = _connection()
        connection.execute(f"PRAGMA user_version = {len(migrations()) + 1}")
        with pytest.raises(SchemaVersionError, match="newer than this server"):
            ensure_schema(connection)
