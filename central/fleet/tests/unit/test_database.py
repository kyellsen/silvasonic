"""The fleet's numbered SQL files, applied by the runner of ADR-0039.

How files are read and split is the core runner's and tested there; these
tests hold what the fleet server relies on.
"""

import contextlib
import re
import signal
import sqlite3
import subprocess
import sys
import textwrap
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.database import schema as station
from silvasonic.core.database.schema import (
    STATION_APPLICATION_ID,
    ForeignDatabaseError,
    Migration,
    MigrationError,
    SchemaVersionError,
)
from silvasonic.fleet import models
from silvasonic.fleet.database import (
    FLEET_APPLICATION_ID,
    create_fleet_engine,
    ensure_schema,
    migrations,
)
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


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
            "daily_category_counts",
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
        connection.execute(
            "INSERT INTO daily_counts (station_id, day_start, detection_count, species_count) "
            "VALUES ('a', 1, 2, 3)"
        )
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


def _normalize_index_sql(sql: str) -> str:
    """Normalize an index DDL string for comparing migrations against SQLAlchemy DDL."""
    text = sql.replace('"', "")
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\(\s+", "(", text)
    text = re.sub(r"\s+\)", ")", text)
    return text.lower()


def _schema_signature(
    connection: sqlite3.Connection,
) -> tuple[dict[str, list[tuple[str, int, int]]], dict[str, tuple[str, int, str]]]:
    """Extract tables (column name, notnull, pk in order) and explicit indexes."""
    tables: dict[str, list[tuple[str, int, int]]] = {}
    for (table,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name"
    ):
        cols = [
            (str(row[1]), int(row[3]), int(row[5]))
            for row in connection.execute(f"PRAGMA table_info({table})")
        ]
        tables[str(table)] = cols

    unique_flags: dict[str, int] = {}
    for table in tables:
        for row in connection.execute(f"PRAGMA index_list({table})"):
            if str(row[3]) == "c":
                unique_flags[str(row[1])] = int(row[2])

    indexes: dict[str, tuple[str, int, str]] = {}
    for name, tbl_name, sql in connection.execute(
        "SELECT name, tbl_name, sql FROM sqlite_master "
        "WHERE type = 'index' AND sql IS NOT NULL ORDER BY name"
    ):
        indexes[str(name)] = (
            str(tbl_name),
            unique_flags[str(name)],
            _normalize_index_sql(str(sql)),
        )
    return tables, indexes


def _seed_v1_rows(connection: sqlite3.Connection) -> tuple[uuid.UUID, uuid.UUID]:
    """Insert one row into every v1 table; return ``(station_id, alert_id)``."""
    station_id = uuid.UUID("0193a000-0000-7000-8000-000000000001")
    token_id = uuid.UUID("0193a000-0000-7000-8000-000000000002")
    sample_id = uuid.UUID("0193a000-0000-7000-8000-000000000003")
    alert_id = uuid.UUID("0193a000-0000-7000-8000-000000000004")
    t0_us = 1_798_785_002_000_000

    connection.execute(
        "INSERT INTO stations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (station_id.hex, "Garten Nord", t0_us, t0_us, t0_us, 0.25, "ok", '{"station":{}}'),
    )
    connection.execute(
        "INSERT INTO station_tokens VALUES (?, ?, ?, ?, ?, ?, ?)",
        (token_id.hex, "Garten Nord", "a" * 64, "sft_abcd", station_id.hex, t0_us, t0_us),
    )
    connection.execute(
        "INSERT INTO report_samples VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            station_id.hex,
            sample_id.hex,
            t0_us,
            t0_us,
            "ok",
            0.25,
            0,
            2,
            2,
            1,
            3600,
            31.0,
            9.0,
            "idle",
            4,
            "0.10.0",
        ),
    )
    connection.execute(
        "INSERT INTO daily_counts VALUES (?, ?, ?, ?)",
        (station_id.hex, t0_us, 42, 7),
    )
    connection.execute(
        "INSERT INTO alerts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            alert_id.hex,
            station_id.hex,
            "station.silent",
            "critical",
            None,
            None,
            '{"last_report_at":"2027-01-01T06:30:02Z"}',
            t0_us,
            None,
            t0_us,
            None,
        ),
    )
    return station_id, alert_id


@pytest.mark.unit
class TestMigrationsAndOrm:
    async def test_upgrade_from_v1_with_data_matches_orm_tables_and_indexes(
        self, tmp_path: Path
    ) -> None:
        """Apply 0001 to a real file, insert rows, upgrade through 0002+ and match the ORM."""
        path = tmp_path / "fleet.db"
        shipped = migrations()

        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
            ensure_schema(conn, shipped[:1])
            assert _version(conn) == 1
            station_id, alert_id = _seed_v1_rows(conn)

            ensure_schema(conn, shipped[:2])
            assert _version(conn) == 2
            source_id = conn.execute(
                "SELECT source_alert_id FROM alerts WHERE id = ?", (alert_id.hex,)
            ).fetchone()[0]
            assert source_id is None

            if len(shipped) > 2:
                ensure_schema(conn, shipped)
                assert _version(conn) == len(shipped)
                absent_since, push_held = conn.execute(
                    "SELECT absent_since, push_held FROM alerts WHERE id = ?", (alert_id.hex,)
                ).fetchone()
                assert (absent_since, push_held) == (None, 0)

            migrated_tables, migrated_indexes = _schema_signature(conn)

        orm_engine = create_engine("sqlite:///:memory:")
        try:
            models.Base.metadata.create_all(orm_engine)
            with orm_engine.connect() as sa_conn:
                raw_conn = sa_conn.connection.dbapi_connection
                assert isinstance(raw_conn, sqlite3.Connection)
                orm_tables, orm_indexes = _schema_signature(raw_conn)
        finally:
            orm_engine.dispose()

        assert migrated_tables == orm_tables
        # ``alerts_active`` is a partial unique expression index enforced by SQLite and
        # intentionally omitted from the ORM model (see ``NOT_IN_THE_MODELS`` in
        # ``tests/unit/test_gate_orm_ddl.py``).
        assert migrated_indexes.get("alerts_active") == (
            "alerts",
            1,
            "create unique index alerts_active on alerts "
            "(station_id, code, coalesce(subject_id, '')) where resolved_at is null",
        )
        assert "alerts_active" not in orm_indexes
        assert {
            name: spec for name, spec in migrated_indexes.items() if name != "alerts_active"
        } == orm_indexes

        async_engine = create_fleet_engine(path)
        try:
            sessions = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
            async with sessions() as session:
                stations = (await session.execute(select(models.Station))).scalars().all()
                tokens = (await session.execute(select(models.Token))).scalars().all()
                samples = (await session.execute(select(models.Sample))).scalars().all()
                counts = (await session.execute(select(models.DailyCount))).scalars().all()
                alerts = (await session.execute(select(models.Alert))).scalars().all()
        finally:
            await async_engine.dispose()

        assert [row.id for row in stations] == [station_id]
        assert len(tokens) == 1
        assert len(samples) == 1
        assert [(row.detection_count, row.species_count) for row in counts] == [(42, 7)]
        assert [(row.id, row.source_alert_id) for row in alerts] == [(alert_id, None)]


def _fleet_backups(path: Path) -> list[Path]:
    """Completed dated pre-migration backups beside *path*, sorted by name."""
    return sorted(
        candidate
        for candidate in path.parent.glob(f"{path.name}.pre-migration-*")
        if not candidate.name.endswith(".partial")
    )


@pytest.mark.unit
class TestPreMigrationBackup:
    def test_migrating_existing_database_writes_dated_backups_beside_it(
        self, tmp_path: Path
    ) -> None:
        """Upgrading an existing fleet database writes a dated pre-migration backup beside it."""
        path = tmp_path / "fleet.db"
        shipped = migrations()

        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
            ensure_schema(conn, shipped[:1])
            assert _fleet_backups(path) == [], "a new database has nothing to back up"
            station_id, alert_id = _seed_v1_rows(conn)

            ensure_schema(conn, shipped[:2])
            assert _version(conn) == 2

            first_backups = _fleet_backups(path)
            assert len(first_backups) == 1
            backup = first_backups[0]

            if len(shipped) > 2:
                ensure_schema(conn, shipped)
                assert _version(conn) == len(shipped)
                second_backups = _fleet_backups(path)
                assert len(second_backups) == 2
                assert second_backups[0] == backup

        with contextlib.closing(sqlite3.connect(backup, isolation_level=None)) as saved:
            assert _version(saved) == 1
            assert saved.execute("PRAGMA application_id").fetchone()[0] == FLEET_APPLICATION_ID
            columns = [row[1] for row in saved.execute("PRAGMA table_info(alerts)")]
            assert "source_alert_id" not in columns
            assert saved.execute("SELECT id FROM stations").fetchall() == [(station_id.hex,)]
            assert saved.execute("SELECT id FROM alerts").fetchall() == [(alert_id.hex,)]

    async def test_create_fleet_engine_writes_backup_before_migrating(self, tmp_path: Path) -> None:
        """Opening an older database through the fleet engine writes a dated backup first."""
        path = tmp_path / "fleet.db"
        shipped = migrations()

        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
            conn.execute("PRAGMA journal_mode = WAL").fetchall()
            ensure_schema(conn, shipped[:1])
            station_id, _ = _seed_v1_rows(conn)

        assert _fleet_backups(path) == []
        engine = create_fleet_engine(path)
        try:
            sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
            async with sessions() as session:
                rows = (await session.execute(select(models.Station))).scalars().all()
        finally:
            await engine.dispose()

        assert [row.id for row in rows] == [station_id]
        [backup] = _fleet_backups(path)
        with contextlib.closing(sqlite3.connect(backup, isolation_level=None)) as saved:
            assert _version(saved) == 1
            assert saved.execute("SELECT id FROM stations").fetchall() == [(station_id.hex,)]

    def test_current_database_writes_no_backup(self, tmp_path: Path) -> None:
        path = tmp_path / "fleet.db"
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
            ensure_schema(conn)
            ensure_schema(conn)
        assert _fleet_backups(path) == []


def _seed_v3_database(path: Path) -> dict[str, Any]:
    """Create a filled v3 fleet DB on disk with distinct timestamps and full row data."""
    shipped = migrations()
    assert len(shipped) >= 3
    station_id = uuid.UUID("0193a000-0000-7000-8000-000000000001")
    token_id = uuid.UUID("0193a000-0000-7000-8000-000000000002")
    unbound_id = uuid.UUID("0193a000-0000-7000-8000-000000000009")
    sample_id = uuid.UUID("0193a000-0000-7000-8000-000000000003")
    alert_id = uuid.UUID("0193a000-0000-7000-8000-000000000004")
    first_us = 1_798_785_002_000_000
    last_us = first_us + 120_000_000
    sent_us = last_us - 250_000
    report_json = '{"station":{"id":"0193a000-0000-7000-8000-000000000001"},"dropped_count":3}'
    station_row = (
        station_id.hex,
        "Garten Nord",
        first_us,
        last_us,
        sent_us,
        0.25,
        "degraded",
        report_json,
    )
    bound_token_row = (
        token_id.hex,
        "Garten Nord",
        "a" * 64,
        "sft_abcd",
        station_id.hex,
        first_us,
        last_us,
    )
    unbound_token_row = (
        unbound_id.hex,
        "Unbound",
        "b" * 64,
        "sft_efgh",
        None,
        first_us,
        None,
    )
    sample_row = (
        station_id.hex,
        sample_id.hex,
        last_us,
        sent_us,
        "degraded",
        0.25,
        3,
        2,
        2,
        1,
        3600,
        31.0,
        9.0,
        "idle",
        4,
        "0.10.0",
    )
    daily_row = (station_id.hex, first_us, 42, 7)
    alert_row = (
        alert_id.hex,
        station_id.hex,
        "station.silent",
        "critical",
        None,
        None,
        '{"last_report_at":"2027-01-01T06:32:02Z"}',
        last_us,
        None,
        last_us,
        None,
        None,
        None,
        0,
    )

    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode = WAL").fetchall()
        ensure_schema(conn, shipped[:3])
        assert _version(conn) == 3
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("INSERT INTO stations VALUES (?, ?, ?, ?, ?, ?, ?, ?)", station_row)
        conn.execute("INSERT INTO station_tokens VALUES (?, ?, ?, ?, ?, ?, ?)", bound_token_row)
        conn.execute("INSERT INTO station_tokens VALUES (?, ?, ?, ?, ?, ?, ?)", unbound_token_row)
        conn.execute(
            "INSERT INTO report_samples VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            sample_row,
        )
        conn.execute("INSERT INTO daily_counts VALUES (?, ?, ?, ?)", daily_row)
        conn.execute(
            "INSERT INTO alerts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            alert_row,
        )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    return {
        "station_id": station_id,
        "token_id": token_id,
        "unbound_id": unbound_id,
        "alert_id": alert_id,
        "station_row": station_row,
        "token_rows": [bound_token_row, unbound_token_row],
        "sample_row": sample_row,
        "daily_row": daily_row,
        "alert_row": alert_row,
    }


def _assert_v4_preserved_v3_rows(conn: sqlite3.Connection, seeded: dict[str, Any]) -> None:
    """Assert every column of every seeded v3 row survived the v4 table rebuild."""
    stations = conn.execute(
        "SELECT id, name, first_report_at, last_report_at, last_sent_at, "
        "clock_offset_s, report_state, report, lifecycle, group_name, prepared_at, "
        "registered_name, board_serial, previous_board_serial, board_serial_changed_at, "
        "duplicate_seen_at FROM stations"
    ).fetchall()
    assert stations == [
        (*seeded["station_row"], "reporting", None, None, None, None, None, None, None)
    ]

    tokens = conn.execute(
        "SELECT id, name, token_hash, token_prefix, station_id, created_at, last_used_at "
        "FROM station_tokens ORDER BY name"
    ).fetchall()
    assert tokens == seeded["token_rows"]

    samples = conn.execute("SELECT * FROM report_samples").fetchall()
    assert samples == [seeded["sample_row"]]

    daily = conn.execute(
        "SELECT station_id, day_start, detection_count, species_count FROM daily_counts"
    ).fetchall()
    assert daily == [seeded["daily_row"]]

    alerts = conn.execute("SELECT * FROM alerts").fetchall()
    assert alerts == [(*seeded["alert_row"], 0)]


@pytest.mark.unit
class TestStationLifecycleMigration:
    """Migration 0004 rebuilds ``stations`` for lifecycle and duplicate tracking (R6)."""

    def test_upgrade_from_v3_rebuilds_stations_without_losing_rows_or_token_references(
        self, tmp_path: Path
    ) -> None:
        """Filled v3 DB upgrades to v4 with 8 new columns, nullable report cols, intact FKs."""
        path = tmp_path / "fleet.db"
        seeded = _seed_v3_database(path)

        shipped = migrations()
        assert len(shipped) >= 4

        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            ensure_schema(conn, shipped)
            assert _version(conn) == len(shipped)
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

            table_info = {
                str(row[1]): (str(row[2]).upper(), bool(row[3]))
                for row in conn.execute("PRAGMA table_info(stations)")
            }
            for col in (
                "first_report_at",
                "last_report_at",
                "last_sent_at",
                "clock_offset_s",
                "report_state",
                "report",
            ):
                assert table_info[col][1] is False, f"{col} must allow NULL"

            expected_new = {
                "lifecycle": ("TEXT", True),
                "group_name": ("TEXT", False),
                "prepared_at": ("INTEGER", False),
                "registered_name": ("TEXT", False),
                "board_serial": ("TEXT", False),
                "previous_board_serial": ("TEXT", False),
                "board_serial_changed_at": ("INTEGER", False),
                "duplicate_seen_at": ("INTEGER", False),
            }
            for col, spec in expected_new.items():
                assert table_info.get(col) == spec, f"column {col}: {table_info.get(col)} != {spec}"

            _assert_v4_preserved_v3_rows(conn, seeded)

            # A prepared station without report columns can now be inserted under FK checks.
            conn.execute("PRAGMA foreign_keys = ON")
            prepared_id = uuid.UUID("0193a000-0000-7000-8000-000000000099")
            conn.execute(
                "INSERT INTO stations "
                "(id, name, lifecycle, group_name, prepared_at, registered_name) "
                "VALUES (?, ?, 'prepared', 'north', 1798785002000000, ?)",
                (prepared_id.hex, "Bench One", "Bench One"),
            )
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    def test_corrupted_rebuild_dropping_report_columns_is_caught(self, tmp_path: Path) -> None:
        """Seeded-fault proof: a 0004 rebuild that zeroes report columns fails verification."""
        path = tmp_path / "fleet.db"
        seeded = _seed_v3_database(path)
        shipped = migrations()
        broken_sql = shipped[3].sql.replace(
            "    first_report_at,\n"
            "    last_report_at,\n"
            "    last_sent_at,\n"
            "    clock_offset_s,\n"
            "    report_state,\n"
            "    report,\n"
            "    'reporting'",
            "    0, 0, 0, 0.0, 'error', '{}', 'reporting'",
        )
        assert broken_sql != shipped[3].sql
        broken = (*shipped[:3], Migration(number=4, name="broken", sql=broken_sql))

        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
            ensure_schema(conn, broken)
            with pytest.raises(AssertionError):
                _assert_v4_preserved_v3_rows(conn, seeded)

    def test_kill_in_the_middle_of_migration_leaves_old_database_usable(
        self, tmp_path: Path
    ) -> None:
        """SIGKILL midway through ``ensure_schema`` rebuilding ``stations`` rolls back to v3."""
        path = tmp_path / "fleet.db"
        seeded = _seed_v3_database(path)
        station_id = seeded["station_id"]
        token_id = seeded["token_id"]
        unbound_id = seeded["unbound_id"]
        alert_id = seeded["alert_id"]

        shipped = migrations()
        assert len(shipped) >= 4

        # Child drives the server's own ensure_schema() path and kills itself with
        # SIGKILL right after DROP TABLE stations (when the RENAME statement starts).
        script = textwrap.dedent(
            """
            import os, signal, sqlite3, sys
            from silvasonic.fleet.database import ensure_schema, migrations

            db_path = sys.argv[1]
            conn = sqlite3.connect(db_path, isolation_level=None)
            seen_drop = False

            def on_sql(sql: str) -> None:
                global seen_drop
                if "DROP TABLE stations" in sql:
                    seen_drop = True
                elif seen_drop and "ALTER TABLE stations_new RENAME TO stations" in sql:
                    os.kill(os.getpid(), signal.SIGKILL)

            conn.set_trace_callback(on_sql)
            ensure_schema(conn, migrations())
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(path)],
            check=False,
        )
        assert result.returncode == -signal.SIGKILL

        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
            assert _version(conn) == 3
            assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert conn.execute("SELECT id, name FROM stations").fetchall() == [
                (station_id.hex, "Garten Nord")
            ]
            assert conn.execute(
                "SELECT id, station_id FROM station_tokens ORDER BY name"
            ).fetchall() == [(token_id.hex, station_id.hex), (unbound_id.hex, None)]
            assert conn.execute("SELECT id FROM alerts").fetchall() == [(alert_id.hex,)]

            # A subsequent migration completes cleanly and preserves every v3 row.
            ensure_schema(conn, shipped)
            assert _version(conn) == len(shipped)
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            _assert_v4_preserved_v3_rows(conn, seeded)


@pytest.mark.unit
class TestDailyCategoryCountsMigration:
    """Migration 0006 adds daily_counts.has_categories and daily_category_counts (R4, D4)."""

    def test_upgrade_from_v5_with_rows_preserves_data_and_adds_category_table(
        self, tmp_path: Path
    ) -> None:
        """A v5 database with existing daily_counts upgrades cleanly to v6."""
        path = tmp_path / "fleet.db"
        shipped = migrations()
        assert len(shipped) >= 6

        station_id = uuid.UUID("0193a000-0000-7000-8000-000000000001")
        t0_us = 1_798_785_002_000_000

        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
            ensure_schema(conn, shipped[:5])
            assert _version(conn) == 5
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(
                "INSERT INTO stations "
                "(id, name, first_report_at, last_report_at, last_sent_at, "
                "clock_offset_s, report_state, report, lifecycle) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    station_id.hex,
                    "Meadow North",
                    t0_us,
                    t0_us,
                    t0_us,
                    0.1,
                    "ok",
                    '{"station":{}}',
                    "reporting",
                ),
            )
            conn.execute(
                "INSERT INTO daily_counts VALUES (?, ?, ?, ?)",
                (station_id.hex, t0_us, 42, 7),
            )

        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
            ensure_schema(conn, shipped)
            assert _version(conn) == len(shipped)
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert "daily_category_counts" in _tables(conn)

            row = conn.execute(
                "SELECT station_id, day_start, detection_count, species_count, has_categories "
                "FROM daily_counts"
            ).fetchone()
            assert row == (station_id.hex, t0_us, 42, 7, 0)

            # Insert a category row and confirm station deletion cascades through daily_counts.
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(
                "INSERT INTO daily_category_counts VALUES (?, ?, ?, ?, ?, ?)",
                (station_id.hex, t0_us, "bird", "species", 42, 7),
            )
            conn.execute("DELETE FROM stations WHERE id = ?", (station_id.hex,))
            assert conn.execute("SELECT count(*) FROM daily_counts").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM daily_category_counts").fetchone()[0] == 0

    def test_empty_database_builds_v6_strict_with_category_table(self, tmp_path: Path) -> None:
        """An empty database built through the real runner gets v6 and strict tables."""
        path = tmp_path / "fleet-empty.db"
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
            ensure_schema(conn)
            assert _version(conn) >= 6
            assert "daily_category_counts" in _tables(conn)
            strict_rows = dict(
                conn.execute(
                    "SELECT name, strict FROM pragma_table_list WHERE schema = 'main'"
                ).fetchall()
            )
            assert strict_rows["daily_category_counts"] == 1
