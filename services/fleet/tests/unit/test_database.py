"""The fleet's numbered SQL files, applied by the runner of ADR-0039.

How files are read and split is the core runner's and tested there; these
tests hold what the fleet server relies on.
"""

import contextlib
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from silvasonic.core.database import schema as station
from silvasonic.core.database.schema import (
    STATION_APPLICATION_ID,
    ForeignDatabaseError,
    Migration,
    MigrationError,
    SchemaVersionError,
)
from silvasonic.fleet.database import FLEET_APPLICATION_ID, ensure_schema, migrations


@pytest.fixture
def connection() -> Iterator[sqlite3.Connection]:
    """An empty database in memory, closed after the test."""
    with contextlib.closing(sqlite3.connect(":memory:", isolation_level=None)) as connection:
        yield connection


def _version(connection: sqlite3.Connection) -> int:
    return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _tables(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {row[0] for row in rows}


def _file(number: int, sql: str) -> Migration:
    return Migration(number=number, name=f"step{number}", sql=sql)


@pytest.mark.unit
class TestShippedFiles:
    def test_the_shipped_files_are_numbered_without_a_gap(self) -> None:
        shipped = migrations()
        assert [migration.number for migration in shipped] == list(range(1, len(shipped) + 1))
        assert all(migration.statements for migration in shipped)


@pytest.mark.unit
class TestEnsureSchema:
    def test_a_new_database_gets_every_table(self, connection: sqlite3.Connection) -> None:
        ensure_schema(connection)
        assert _version(connection) == len(migrations())
        assert _tables(connection) == {
            "stations",
            "station_tokens",
            "report_samples",
            "daily_counts",
            "alerts",
        }

    def test_every_table_is_strict(self, connection: sqlite3.Connection) -> None:
        ensure_schema(connection)
        rows = connection.execute(
            "SELECT name, strict FROM pragma_table_list WHERE schema = 'main'"
        )
        assert all(strict for name, strict in rows if not name.startswith("sqlite_"))

    def test_a_current_database_is_left_alone(self, connection: sqlite3.Connection) -> None:
        ensure_schema(connection)
        connection.execute("INSERT INTO daily_counts VALUES ('a', 1, 2, 3)")
        ensure_schema(connection)
        assert connection.execute("SELECT count(*) FROM daily_counts").fetchone()[0] == 1

    def test_only_the_pending_files_are_applied(self, connection: sqlite3.Connection) -> None:
        first = _file(1, "CREATE TABLE a (x TEXT);\n")
        second = _file(2, "CREATE TABLE b (x TEXT);\nINSERT INTO a VALUES ('kept');\n")
        ensure_schema(connection, (first,))
        ensure_schema(connection, (first, second))
        assert _version(connection) == 2
        assert connection.execute("SELECT x FROM a").fetchall() == [("kept",)]

    def test_a_failing_file_leaves_version_and_schema_untouched(
        self, connection: sqlite3.Connection
    ) -> None:
        first = _file(1, "CREATE TABLE a (x TEXT);\n")
        ensure_schema(connection, (first,))
        broken = _file(2, "CREATE TABLE b (x TEXT);\nINSERT INTO missing VALUES (1);\n")
        third = _file(3, "CREATE TABLE c (x TEXT);\n")
        with pytest.raises(MigrationError, match=r"0002_step2\.sql"):
            ensure_schema(connection, (first, broken, third))
        assert _version(connection) == 1
        assert _tables(connection) == {"a"}

    def test_a_database_of_a_newer_server_is_refused(self, connection: sqlite3.Connection) -> None:
        connection.execute(f"PRAGMA user_version = {len(migrations()) + 1}")
        connection.execute(f"PRAGMA application_id = {FLEET_APPLICATION_ID}")
        with pytest.raises(SchemaVersionError, match="newer than this server") as refused:
            ensure_schema(connection)
        assert refused.value.found == len(migrations()) + 1

    def test_a_current_database_takes_no_lock(self, tmp_path: Path) -> None:
        path = tmp_path / "fleet.db"
        writer = sqlite3.connect(path, isolation_level=None)
        ensure_schema(writer)
        writer.execute("BEGIN IMMEDIATE")
        reader = sqlite3.connect(path, isolation_level=None, timeout=0)
        try:
            ensure_schema(reader)  # would raise "database is locked" if it took the lock
        finally:
            writer.execute("ROLLBACK")
            reader.close()
            writer.close()


@pytest.mark.unit
class TestIdentity:
    def test_a_new_database_is_marked_as_the_fleets(self, connection: sqlite3.Connection) -> None:
        ensure_schema(connection)
        assert connection.execute("PRAGMA application_id").fetchone()[0] == FLEET_APPLICATION_ID
        assert FLEET_APPLICATION_ID != STATION_APPLICATION_ID

    @pytest.mark.parametrize("found", [0, STATION_APPLICATION_ID])
    def test_a_current_file_of_another_kind_is_refused(
        self, found: int, connection: sqlite3.Connection
    ) -> None:
        ensure_schema(connection)
        connection.execute(f"PRAGMA application_id = {found}")
        with pytest.raises(ForeignDatabaseError):
            ensure_schema(connection)

    def test_an_older_file_of_another_kind_is_not_migrated(
        self, connection: sqlite3.Connection
    ) -> None:
        first = _file(1, "CREATE TABLE a (x TEXT);\n")
        ensure_schema(connection, (first,))
        connection.execute(f"PRAGMA application_id = {STATION_APPLICATION_ID}")
        with pytest.raises(ForeignDatabaseError):
            ensure_schema(connection, (first, _file(2, "CREATE TABLE b (x TEXT);\n")))
        assert _version(connection) == 1

    def test_a_station_database_is_refused_by_the_fleet_server(
        self, connection: sqlite3.Connection
    ) -> None:
        station.ensure_schema(connection)
        with pytest.raises(ForeignDatabaseError):
            ensure_schema(connection)

    def test_a_fleet_database_is_refused_by_a_station(self, connection: sqlite3.Connection) -> None:
        ensure_schema(connection)
        with pytest.raises(ForeignDatabaseError):
            station.ensure_schema(connection)
        with pytest.raises(ForeignDatabaseError):
            station.migrate(connection)
