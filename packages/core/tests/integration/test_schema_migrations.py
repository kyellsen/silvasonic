"""Integration tests for the schema migrations (ADR-0039).

The runner, the baseline it starts from, the migration step with its backup
and exit codes, and what a service does with a version it refuses.  The
shipped files end at the newest version, so the tests that need something to
apply use the files of a later release from ``silvasonic.test_utils.schema``.

Reading the files is tested in ``tests/unit/test_schema_migrations.py``, the
way from each released version to the newest in ``test_schema_upgrade.py``.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
import threading
import time
import types
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.database import migrate as step
from silvasonic.core.database import schema, session
from silvasonic.core.database.schema import (
    MIGRATE_COMMAND,
    SCHEMA_VERSION,
    Migration,
    MigrationError,
    SchemaVersionError,
    load_migrations,
    migrate,
    refusal_message,
)
from silvasonic.core.database.session import SCHEMA_HEALTH_COMPONENT, create_station_engine
from silvasonic.core.database.snapshot import SNAPSHOT_PATH, WRITE_COMMAND, render_snapshot
from silvasonic.core.health import HealthMonitor, report_condition
from silvasonic.test_utils.schema import (
    FAILING,
    INDEX_MODULES,
    REBUILD_MODULES,
    connect,
    next_release,
    schema_objects,
    schema_version,
    table_names,
    table_rows,
)
from sqlalchemy import event
from structlog.testing import CapturingLogger

V = SCHEMA_VERSION


def _station(path: Path, *, wal: bool = True) -> sqlite3.Connection:
    """A database at the shipped version with rows a migration has to carry."""
    connection = connect(path)
    if wal:
        connection.execute("PRAGMA journal_mode = WAL").fetchall()
    migrate(connection)
    connection.execute(
        "INSERT INTO modules (id, enabled, updated_at) "
        "VALUES ('birdnet', 0, 11), ('cloud_sync', 1, 22)"
    )
    connection.execute(
        "INSERT INTO settings (section, value) VALUES ('birdnet', '{\"min_confidence\": 0.5}')"
    )
    return connection


def _columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")]


def _filenames(release: tuple[Migration, ...]) -> list[str]:
    return [migration.filename for migration in release[V:]]


@pytest.fixture(autouse=True)
def _clear_schema_condition() -> Iterator[None]:
    """A refusal reported by one test must not show in the health of the next."""
    yield
    report_condition(SCHEMA_HEALTH_COMPONENT, None)


@pytest.mark.integration
class TestRunner:
    """``migrate()``: every pending file in one transaction, or none."""

    def test_new_database_gets_every_file(self, tmp_path: Path) -> None:
        """Version 0 is the empty file: it is built from 0001 on."""
        path = tmp_path / "new.db"
        connection = connect(path)
        try:
            assert migrate(connection) == (0, V)
            assert {"recordings", "detections", "settings"} <= set(table_names(connection))
        finally:
            connection.close()
        assert schema_version(path) == V

    def test_second_run_finds_nothing_pending(self, tmp_path: Path) -> None:
        """A database at the newest version is left as it is."""
        connection = _station(tmp_path / "station.db")
        try:
            before = schema_objects(connection), table_rows(connection)
            assert migrate(connection) == (V, V)
            assert (schema_objects(connection), table_rows(connection)) == before
        finally:
            connection.close()

    def test_pending_file_is_applied_and_rows_are_carried(self, tmp_path: Path) -> None:
        """A rebuild keeps the rows, and a literal with ``--`` in it arrives whole."""
        connection = _station(tmp_path / "station.db")
        try:
            assert migrate(connection, next_release(REBUILD_MODULES)) == (V, V + 1)
            modules = connection.execute(
                "SELECT id, enabled, note, updated_at FROM modules ORDER BY id"
            ).fetchall()
            settings = connection.execute(
                "SELECT value FROM settings WHERE section = 'birdnet'"
            ).fetchone()
            tables = table_names(connection)
        finally:
            connection.close()

        assert modules == [("birdnet", 0, "none -- yet", 11), ("cloud_sync", 1, "none -- yet", 22)]
        assert json.loads(settings[0]) == {"min_confidence": 0.5, "volume": 7}
        assert "new_modules" not in tables

    def test_a_failing_file_takes_the_files_before_it_back(self, tmp_path: Path) -> None:
        """Two files pending, the second fails: the database is as it was, not half-way."""
        path = tmp_path / "station.db"
        connection = _station(path)
        try:
            before = schema_objects(connection), table_rows(connection)
            release = next_release(REBUILD_MODULES, FAILING)
            with pytest.raises(MigrationError, match=r"synthetic_2\.sql.*no_such_table"):
                migrate(connection, release)
            assert not connection.in_transaction
            assert (schema_objects(connection), table_rows(connection)) == before
        finally:
            connection.close()
        assert schema_version(path) == V

    def test_file_that_breaks_a_reference_is_refused(self, tmp_path: Path) -> None:
        """Foreign keys are off while a file runs, so each file is checked afterwards."""
        path = tmp_path / "station.db"
        connection = _station(path)
        try:
            connection.execute(
                "INSERT INTO microphones (id, hardware_id, name, serial_number, model, hardware) "
                "VALUES ('m1', 'hw', 'Garden', 'sn', 'model', '{}')"
            )
            connection.execute(
                "INSERT INTO recordings (id, started_at, microphone_id, raw_path, duration_s, "
                "sample_rate_hz, raw_size_bytes) VALUES ('r1', 0, 'm1', 'a.wav', 1.0, 48000, 1)"
            )
            with pytest.raises(MigrationError, match="broken reference in recordings"):
                migrate(connection, next_release("DELETE FROM microphones;\n"))
            microphones = connection.execute("SELECT count(*) FROM microphones").fetchone()[0]
        finally:
            connection.close()
        assert microphones == 1
        assert schema_version(path) == V

    def test_newer_database_is_refused(self, tmp_path: Path) -> None:
        """A file written by a later release is not this code's to touch."""
        connection = _station(tmp_path / "station.db")
        try:
            connection.execute(f"PRAGMA user_version = {V + 1}")
            with pytest.raises(SchemaVersionError) as raised:
                migrate(connection)
            assert not connection.in_transaction
        finally:
            connection.close()
        assert (raised.value.found, raised.value.expected) == (V + 1, V)

    def test_connection_with_foreign_keys_on_is_refused(self, tmp_path: Path) -> None:
        """The pragma cannot be switched inside the transaction, so it must be off before."""
        path = tmp_path / "new.db"
        connection = connect(path)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            with pytest.raises(MigrationError, match="foreign keys off"):
                migrate(connection)
        finally:
            connection.close()
        assert schema_version(path) == 0

    def test_backup_hook_runs_under_the_lock_before_the_first_statement(
        self, tmp_path: Path
    ) -> None:
        """What the hook copies is the database before the migration, and nobody can write."""
        path = tmp_path / "station.db"
        connection = _station(path)
        release = next_release(REBUILD_MODULES, INDEX_MODULES)
        seen: list[Any] = []

        def hook(version: int, pending: Any) -> None:
            other = sqlite3.connect(path, isolation_level=None, timeout=0)
            try:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    other.execute("BEGIN IMMEDIATE")
                seen.append((version, [m.filename for m in pending], _columns(other, "modules")))
            finally:
                other.close()

        try:
            migrate(connection, release, before_apply=hook)
        finally:
            connection.close()

        assert seen == [(V, _filenames(release), ["id", "enabled", "updated_at"])]

    def test_backup_hook_is_skipped_when_there_is_nothing_to_back_up(self, tmp_path: Path) -> None:
        """A new database holds nothing, and one at the newest version is not changed."""
        calls: list[Any] = []
        connection = connect(tmp_path / "new.db")
        try:
            migrate(connection, before_apply=lambda *args: calls.append(args))
            migrate(connection, before_apply=lambda *args: calls.append(args))
        finally:
            connection.close()
        assert calls == []

    def test_error_in_the_backup_hook_ends_the_run_unchanged(self, tmp_path: Path) -> None:
        """No backup, no migration."""
        path = tmp_path / "station.db"
        connection = _station(path)

        def hook(_version: int, _pending: Any) -> None:
            raise RuntimeError("no room")

        try:
            with pytest.raises(RuntimeError, match="no room"):
                migrate(connection, next_release(REBUILD_MODULES), before_apply=hook)
            assert not connection.in_transaction
            columns = _columns(connection, "modules")
        finally:
            connection.close()
        assert "note" not in columns
        assert schema_version(path) == V

    def test_only_new_leaves_a_database_with_a_schema_alone(self, tmp_path: Path) -> None:
        """What a service's first connection may do: build, never migrate."""
        path = tmp_path / "station.db"
        connection = _station(path)
        try:
            assert migrate(connection, next_release(REBUILD_MODULES), only_new=True) == (V, V)
            columns = _columns(connection, "modules")
        finally:
            connection.close()
        assert "note" not in columns

    def test_connections_that_start_together_build_the_schema_once(self, tmp_path: Path) -> None:
        """The version is read again under the lock: one builds, the others find it built."""
        path = tmp_path / "race.db"
        results: list[tuple[int, int]] = []
        errors: list[BaseException] = []

        def build() -> None:
            connection = sqlite3.connect(path, isolation_level=None, timeout=10)
            try:
                results.append(migrate(connection))
            except BaseException as exc:
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=build) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        assert sorted(results) == [(0, V)] + [(V, V)] * 5


@pytest.mark.integration
class TestBaseline:
    """The schema the shipped files build."""

    @pytest.fixture
    def connection(self) -> Iterator[sqlite3.Connection]:
        """An in-memory database at the newest version."""
        connection = connect(":memory:")
        migrate(connection)
        yield connection
        connection.close()

    def test_every_check_constraint_is_named(self, connection: sqlite3.Connection) -> None:
        """``<table>_<column>_<rule>``: a violation reports it, a later file can refer to it."""
        names: list[str] = []
        for table in table_names(connection):
            sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE name = ?", (table,)
            ).fetchone()[0]
            code = re.sub(r"--[^\n]*", "", sql)
            checks = re.findall(r"\bCHECK\s*\(", code)
            named = re.findall(r"\bCONSTRAINT\s+(\w+)\s+CHECK\s*\(", code)
            assert len(named) == len(checks), f"{table} has a CHECK without a name"
            for name in named:
                assert name.startswith(f"{table}_"), f"{name} is not named after {table}"
            names += named
        assert names, "the baseline has CHECK constraints"
        assert len(names) == len(set(names))

    @pytest.mark.parametrize(
        ("statement", "constraint"),
        [
            (
                "INSERT INTO modules (id, enabled, updated_at) VALUES ('x', 2, 0)",
                "modules_enabled_bool",
            ),
            (
                "INSERT INTO settings (section, value) VALUES ('x', 'not json')",
                "settings_value_json",
            ),
            (
                "INSERT INTO detection_rollups VALUES (1, 'm', 's', 'model', 1, 9, 1)",
                "detection_rollups_hour_started_at_full_hour",
            ),
            (
                "INSERT INTO detection_rollups VALUES (3600000000, 'm', 's', 'model', 1, 9, 0)",
                "detection_rollups_detection_count_positive",
            ),
            (
                "INSERT INTO detection_rollups VALUES (3600000000, 'm', 's', 'model', 2, 9, 1)",
                "detection_rollups_clock_synced_bool",
            ),
            (
                "INSERT INTO detection_rollups VALUES (3600000000, 'm', 's', 'model', 1, 10, 1)",
                "detection_rollups_confidence_band_tenth",
            ),
            (
                "INSERT INTO detection_rollups VALUES (3600000000, 'm', 's', 'model', 1, -1, 1)",
                "detection_rollups_confidence_band_tenth",
            ),
            (
                "INSERT INTO switches (subject, subject_id, enabled) VALUES ('recorder', 'x', 1)",
                "switches_subject_known",
            ),
            (
                "INSERT INTO species (id, analyzer, label_set, label, scientific_name, "
                "common_names, descriptions, record_type) "
                "VALUES ('x', 'a', 'l', 'x', 'X', '{}', '{}', 'taxon')",
                "species_record_type_known",
            ),
            (
                "INSERT INTO analysis_models (id, analyzer, name, version, weights_sha256, "
                "license, label_set) VALUES ('x', 'a', 'n', '1', 'ABC', 'CC0-1.0', 'l')",
                "analysis_models_weights_sha256_hex",
            ),
            (
                "INSERT INTO environment_sources (kind, provider, provider_id, name) "
                "VALUES ('satellite', 'fx', 'FX-1', 'Bad Kind')",
                "environment_sources_kind_known",
            ),
            (
                "INSERT INTO environment_sources (kind, provider, provider_id, name, latitude) "
                "VALUES ('sensor', 'local', 's1', 'Half Pos', 0.0)",
                "environment_sources_position_pair",
            ),
            (
                "INSERT INTO environment_series "
                "(source_id, quantity, unit, aggregation, interval_s) "
                "VALUES ('s1', 'air_temperature', 'Cel', 'instant', 600)",
                "environment_series_aggregation_interval",
            ),
            (
                "INSERT INTO environment_series "
                "(source_id, quantity, unit, aggregation, interval_s) "
                "VALUES ('s1', 'wind_speed', 'm/s', 'mean', NULL)",
                "environment_series_aggregation_interval",
            ),
            (
                "INSERT INTO environment_fetches (source_id, window_from_at, window_to_at, "
                "adapter, adapter_version, library, library_version, row_count, outcome) "
                "VALUES ('s1', 200, 100, 'a', '1', 'l', '1', 0, 'success')",
                "environment_fetches_window_order",
            ),
            (
                "INSERT INTO environment_fetches (source_id, window_from_at, window_to_at, "
                "adapter, adapter_version, library, library_version, row_count, outcome) "
                "VALUES ('s1', 100, 200, 'a', '1', 'l', '1', 0, 'unknown')",
                "environment_fetches_outcome_known",
            ),
            (
                "INSERT INTO environment_observations (series_id, observed_at, value, quality) "
                "VALUES ('ser1', 100, 10.0, 'good')",
                "environment_observations_quality_known",
            ),
            (
                "INSERT INTO environment_observations (series_id, observed_at, value, quality) "
                "VALUES ('ser1', 100, 1e999, 'unchecked')",
                "environment_observations_value_finite",
            ),
        ],
    )
    def test_violated_check_reports_its_name(
        self, connection: sqlite3.Connection, statement: str, constraint: str
    ) -> None:
        """The error names the constraint, not its expression."""
        expected = rf"CHECK constraint failed: {constraint}$"
        with pytest.raises(sqlite3.IntegrityError, match=expected):
            connection.execute(statement)

    def test_environment_series_uniqueness_handles_null_interval_and_height(
        self, connection: sqlite3.Connection
    ) -> None:
        """Two instant or heightless series for the same source and quantity are refused."""
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            "INSERT INTO environment_sources (id, kind, provider, provider_id, name) "
            "VALUES ('src1', 'sensor', 'local', 'i2c-1', 'Local Sensor')"
        )
        connection.execute(
            "INSERT INTO environment_series "
            "(id, source_id, quantity, unit, aggregation, interval_s, height_m) "
            "VALUES ('ser1', 'src1', 'air_temperature', 'Cel', 'instant', NULL, NULL)"
        )
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
            connection.execute(
                "INSERT INTO environment_series "
                "(id, source_id, quantity, unit, aggregation, interval_s, height_m) "
                "VALUES ('ser2', 'src1', 'air_temperature', 'Cel', 'instant', NULL, NULL)"
            )
        # Distinct height_m is allowed, then duplicating that row is refused too.
        connection.execute(
            "INSERT INTO environment_series "
            "(id, source_id, quantity, unit, aggregation, interval_s, height_m) "
            "VALUES ('ser3', 'src1', 'air_temperature', 'Cel', 'instant', NULL, 2.0)"
        )
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
            connection.execute("UPDATE environment_series SET height_m = NULL WHERE id = 'ser3'")

    def test_environment_observation_reads_use_indexes(
        self, connection: sqlite3.Connection
    ) -> None:
        """Both §2.4 read shapes seek directly on the WITHOUT ROWID primary key B-tree."""
        from silvasonic.core.database.models.base import Base
        from silvasonic.core.database.models.environment import EnvironmentObservation

        assert EnvironmentObservation.__tablename__ == "environment_observations"
        ddl = connection.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'environment_observations'"
        ).fetchone()[0]
        assert "STRICT, WITHOUT ROWID" in ddl
        table = Base.metadata.tables["environment_observations"]
        assert table.dialect_options["sqlite"]["with_rowid"] is False

        unused = connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'index' AND name = 'ix_environment_sources_kind'"
        ).fetchone()
        assert unused is None

        latest_plan = " ".join(
            row[3]
            for row in connection.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT observed_at, value, quality FROM environment_observations "
                "WHERE series_id = 'ser1' ORDER BY observed_at DESC LIMIT 1"
            )
        )
        assert "SEARCH environment_observations USING PRIMARY KEY" in latest_plan
        assert "TEMP B-TREE" not in latest_plan

        range_plan = " ".join(
            row[3]
            for row in connection.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT observed_at, value, quality FROM environment_observations "
                "WHERE series_id = 'ser1' AND observed_at >= 100 AND observed_at < 200 "
                "ORDER BY observed_at ASC"
            )
        )
        assert "SEARCH environment_observations USING PRIMARY KEY" in range_plan
        assert "TEMP B-TREE" not in range_plan

        latest_fetch_plan = " ".join(
            row[3]
            for row in connection.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT id FROM environment_fetches "
                "WHERE source_id = 'src1' ORDER BY id DESC LIMIT 1"
            )
        )
        assert "ix_environment_fetches_source_id" in latest_fetch_plan
        assert "TEMP B-TREE" not in latest_fetch_plan

        superseding_plan = " ".join(
            row[3]
            for row in connection.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT id FROM environment_fetches "
                "WHERE source_id = 'src1' AND id > 'a' "
                "AND window_from_at < 200 AND window_to_at > 100 LIMIT 1"
            )
        )
        assert "ix_environment_fetches_source_id" in superseding_plan

        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            "INSERT INTO environment_sources (id, kind, provider, provider_id, name) "
            "VALUES ('src-sup', 'provider_station', 'fx', 'FX-SUP', 'Superseded Source')"
        )
        connection.execute(
            "INSERT INTO environment_fetches "
            "(id, source_id, window_from_at, window_to_at, adapter, adapter_version, "
            "library, library_version, row_count, outcome) "
            "VALUES ('f-sup', 'src-sup', 100, 200, 'a', '1', 'l', '1', 0, 'superseded')"
        )

    def test_every_table_is_strict(self, connection: sqlite3.Connection) -> None:
        """SQLite rejects a value of the wrong type in every table."""
        strict = {
            name: bool(is_strict)
            for _, name, kind, _, _, is_strict in connection.execute("PRAGMA table_list")
            if kind == "table" and not name.startswith("sqlite_")
        }
        assert set(strict) == set(table_names(connection))
        assert all(strict.values()), f"not STRICT: {[t for t, s in strict.items() if not s]}"

    def test_schema_sql_is_the_current_snapshot(self) -> None:
        """``schema.sql`` shows what the files build; nothing else writes it."""
        assert SNAPSHOT_PATH.read_text(encoding="utf-8") == render_snapshot(), (
            f"schema.sql is not what the migration files build: run `{WRITE_COMMAND}`"
        )

    def test_snapshot_holds_every_object(self, connection: sqlite3.Connection) -> None:
        """Every table, index and trigger of the database is in the snapshot, once."""
        snapshot = render_snapshot()
        objects = connection.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        for (sql,) in objects:
            assert f"{sql};" in snapshot
        assert len(re.findall(r"^CREATE ", snapshot, flags=re.MULTILINE)) == len(objects)

    def test_snapshot_shows_what_a_rebuild_leaves(self) -> None:
        """As SQLite stores it: the renamed table, its new column, its index after it."""
        snapshot = render_snapshot(next_release(REBUILD_MODULES, INDEX_MODULES))
        table = snapshot.index('CREATE TABLE "modules"')
        index = snapshot.index("CREATE INDEX ix_modules_updated_at ON modules (updated_at);")
        # By name, where SQLite lists the rebuilt table last.
        assert snapshot.index("CREATE TABLE microphones") < table
        assert table < index < snapshot.index("CREATE TABLE recordings")
        assert "note TEXT NOT NULL DEFAULT 'none -- yet'" in snapshot
        assert "new_modules" not in snapshot
        assert f"at version {V + 2} " in snapshot

    def test_snapshot_holds_a_view_with_its_trigger(self) -> None:
        """The schema has neither yet; the first one must not be missing where it is read."""
        view = "CREATE VIEW enabled_modules AS SELECT id FROM modules WHERE enabled = 1;\n"
        trigger = (
            "CREATE TRIGGER enabled_modules_delete INSTEAD OF DELETE ON enabled_modules\n"
            "BEGIN\n"
            "    UPDATE modules SET enabled = 0 WHERE id = old.id;\n"
            "END;\n"
        )
        snapshot = render_snapshot(next_release(view, trigger))
        assert view in snapshot
        assert snapshot.index(view) < snapshot.index(trigger.strip())


def _step(path: Path, *arguments: str, release: tuple[Migration, ...] | None = None) -> int:
    return step.main(["--database", str(path), *arguments], available=release)


_DATED_BACKUP_RE = re.compile(r"\.pre-migration-\d{8}T\d{6}Z(?:-\d+)?$")


def _backups(path: Path) -> list[Path]:
    """All completed dated pre-migration backups beside *path*, sorted by name."""
    return sorted(
        candidate
        for candidate in path.parent.glob(f"{path.name}.pre-migration-*")
        if not candidate.name.endswith(".partial")
    )


@pytest.mark.integration
class TestMigrationStep:
    """``python -m silvasonic.core.database.migrate``: backup, exit codes, nothing half-way."""

    def test_missing_file_is_created_at_the_newest_version(self, tmp_path: Path) -> None:
        """Nothing to back up: the file is built as a service would build it."""
        path = tmp_path / "silvasonic.db"
        assert _step(path) == step.EXIT_OK
        connection = connect(path)
        try:
            journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            connection.close()
        assert schema_version(path) == V
        assert journal == "wal"
        assert _backups(path) == []

    def test_nothing_pending_writes_no_backup(self, tmp_path: Path) -> None:
        """Started before the database clients at every start, mostly with nothing to do."""
        path = tmp_path / "silvasonic.db"
        _station(path).close()
        assert _step(path) == step.EXIT_OK
        assert schema_version(path) == V
        assert _backups(path) == []

    def test_no_function_predicts_a_backup_name(self) -> None:
        """Callers use the path write_backup() returns or a glob, never a predicted name."""
        assert not hasattr(step, "backup_path")

    def test_pending_file_is_applied_after_a_backup_of_the_state_before(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The backup is the database as it was: old version, old schema, every row."""
        path = tmp_path / "silvasonic.db"
        _station(path).close()
        capsys.readouterr()

        assert _step(path, release=next_release(REBUILD_MODULES)) == step.EXIT_OK

        [backup_file] = _backups(path)
        assert _DATED_BACKUP_RE.search(backup_file.name), backup_file.name
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        backup_events = [e for e in events if e["event"] == "migrate.backup_written"]
        assert len(backup_events) == 1
        assert backup_events[0]["backup"] == str(backup_file)

        assert schema_version(path) == V + 1
        assert schema_version(backup_file) == V
        backup = connect(backup_file)
        migrated = connect(path)
        try:
            assert backup.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert _columns(backup, "modules") == ["id", "enabled", "updated_at"]
            assert backup.execute("SELECT id, enabled FROM modules ORDER BY id").fetchall() == [
                ("birdnet", 0),
                ("cloud_sync", 1),
            ]
            assert "note" in _columns(migrated, "modules")
        finally:
            backup.close()
            migrated.close()
        assert sorted(p.name for p in tmp_path.iterdir() if "partial" in p.name) == []

    def test_sequential_migrations_keep_distinct_dated_backups(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A second migration writes its own dated backup and never overwrites the first."""
        path = tmp_path / "silvasonic.db"
        _station(path).close()
        capsys.readouterr()

        assert _step(path, release=next_release(REBUILD_MODULES)) == step.EXIT_OK
        assert _step(path, release=next_release(REBUILD_MODULES, INDEX_MODULES)) == step.EXIT_OK

        assert schema_version(path) == V + 2
        backups = _backups(path)
        assert len(backups) == 2
        assert backups[0] != backups[1]
        assert all(_DATED_BACKUP_RE.search(b.name) for b in backups)
        assert [schema_version(b) for b in backups] == [V, V + 1]

        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        reported = [line["backup"] for line in lines if line["event"] == "migrate.backup_written"]
        assert reported == [str(backups[0]), str(backups[1])]

    def test_same_second_collision_appends_counter_suffix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two migrations in the same UTC second keep distinct files via counter suffix."""
        from datetime import UTC, datetime

        frozen = datetime(2026, 12, 10, 18, 30, 0, tzinfo=UTC)
        seen_tzs: list[Any] = []

        class _FrozenClock:
            @staticmethod
            def now(tz: Any = None) -> datetime:
                seen_tzs.append(tz)
                return frozen

        monkeypatch.setattr(step, "datetime", _FrozenClock)
        path = tmp_path / "silvasonic.db"
        _station(path).close()

        first = step.run(path, lock_timeout_s=5, available=next_release(REBUILD_MODULES))
        second = step.run(
            path, lock_timeout_s=5, available=next_release(REBUILD_MODULES, INDEX_MODULES)
        )

        assert seen_tzs
        assert all(tz is UTC for tz in seen_tzs)
        assert first.backup == tmp_path / "silvasonic.db.pre-migration-20261210T183000Z"
        assert second.backup == tmp_path / "silvasonic.db.pre-migration-20261210T183000Z-1"
        assert _backups(path) == [first.backup, second.backup]
        assert schema_version(first.backup) == V
        assert schema_version(second.backup) == V + 1

    def test_log_is_folded_into_the_file_after_a_migration(self, tmp_path: Path) -> None:
        """A rebuild writes its rows to the log; they do not stay there."""
        path = tmp_path / "silvasonic.db"
        _station(path).close()
        # A second connection, as of a Recorder-less service that was not
        # stopped: SQLite removes the log only when the last one closes.
        idle = connect(path)
        try:
            idle.execute("SELECT count(*) FROM modules").fetchall()
            assert _step(path, release=next_release(REBUILD_MODULES)) == step.EXIT_OK
            assert path.with_name("silvasonic.db-wal").stat().st_size == 0
        finally:
            idle.close()

    def test_failed_file_exits_1_and_changes_nothing(self, tmp_path: Path) -> None:
        """The previous images still fit the database."""
        path = tmp_path / "silvasonic.db"
        connection = _station(path)
        before = schema_objects(connection), table_rows(connection)
        connection.close()

        assert _step(path, release=next_release(REBUILD_MODULES, FAILING)) == step.EXIT_FAILED

        connection = connect(path)
        try:
            assert (schema_objects(connection), table_rows(connection)) == before
        finally:
            connection.close()
        assert schema_version(path) == V

    def test_newer_database_exits_4(self, tmp_path: Path) -> None:
        """Not a failure of the migration: the images are older than the database."""
        path = tmp_path / "silvasonic.db"
        connection = _station(path)
        connection.execute(f"PRAGMA user_version = {V + 1}")
        connection.close()
        assert _step(path) == step.EXIT_NEWER
        assert schema_version(path) == V + 1
        assert _backups(path) == []

    @pytest.mark.parametrize("wal", [True, False])
    def test_locked_database_exits_3(self, tmp_path: Path, wal: bool) -> None:
        """Another step holds the write lock: say so, do not call it a failed migration."""
        path = tmp_path / "silvasonic.db"
        holder = _station(path, wal=wal)
        try:
            holder.execute("BEGIN IMMEDIATE")
            code = _step(path, "--lock-timeout", "0.2", release=next_release(REBUILD_MODULES))
            holder.execute("ROLLBACK")
        finally:
            holder.close()
        assert code == step.EXIT_LOCKED
        assert schema_version(path) == V
        assert _backups(path) == []

    def test_lock_timeout_comes_from_the_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The one-shot container sets it without a command line of its own."""
        path = tmp_path / "silvasonic.db"
        holder = _station(path)
        monkeypatch.setenv(step.LOCK_TIMEOUT_ENV, "0.2")
        # A step that ignored the variable would wait this long, not ten minutes.
        monkeypatch.setattr(step, "DEFAULT_LOCK_TIMEOUT_S", 3.0)
        try:
            holder.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            code = _step(path, release=next_release(REBUILD_MODULES))
            waited = time.monotonic() - started
            holder.execute("ROLLBACK")
        finally:
            holder.close()
        assert code == step.EXIT_LOCKED
        assert 0.2 <= waited < 2

    def test_only_a_lock_another_connection_holds_counts_as_locked(self, tmp_path: Path) -> None:
        """SQLite says "busy" for more than that; "run it again" is the answer to a lock only."""
        path = tmp_path / "silvasonic.db"
        holder = _station(path)
        waiting = sqlite3.connect(path, isolation_level=None, timeout=0)
        try:
            holder.execute("BEGIN IMMEDIATE")
            with pytest.raises(sqlite3.OperationalError) as locked:
                waiting.execute("BEGIN IMMEDIATE")
            # Busy as well, and nobody else is involved: a statement of its own is unfinished.
            cursor = holder.execute(
                "INSERT INTO modules (id, updated_at) VALUES ('a', 1), ('b', 2) RETURNING id"
            )
            cursor.fetchone()
            with pytest.raises(sqlite3.OperationalError) as unfinished:
                holder.execute("COMMIT")
            cursor.fetchall()
            holder.execute("ROLLBACK")
        finally:
            waiting.close()
            holder.close()
        assert step._is_lock_error(locked.value)
        assert unfinished.value.sqlite_errorname == "SQLITE_BUSY"
        assert not step._is_lock_error(unfinished.value)

    def test_error_that_is_no_lock_exits_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A disk that fails is a failed migration, not a reason to run it again."""
        path = tmp_path / "silvasonic.db"
        _station(path).close()

        def fail(*args: object, **kwargs: object) -> tuple[int, int]:
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(step, "migrate", fail)
        assert _step(path, release=next_release(REBUILD_MODULES)) == step.EXIT_FAILED

    def test_wrong_lock_timeout_exits_2(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A typo must not become a wait of ten minutes or none."""
        monkeypatch.setenv(step.LOCK_TIMEOUT_ENV, "soon")
        with pytest.raises(SystemExit) as raised:
            _step(tmp_path / "silvasonic.db")
        assert raised.value.code == step.EXIT_USAGE
        with pytest.raises(SystemExit) as raised:
            _step(tmp_path / "silvasonic.db", "--lock-timeout", "0")
        assert raised.value.code == step.EXIT_USAGE
        assert not (tmp_path / "silvasonic.db").exists()

    def test_not_enough_space_exits_5_before_any_change(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Neither the backup nor a rebuild may take room the recordings need."""
        path = tmp_path / "silvasonic.db"
        _station(path).close()
        monkeypatch.setattr(step.shutil, "disk_usage", lambda _path: types.SimpleNamespace(free=1))

        code = _step(path, release=next_release(REBUILD_MODULES))

        assert code == step.EXIT_NO_SPACE
        assert schema_version(path) == V
        assert _backups(path) == []

    def test_free_space_covers_backup_and_rebuild_of_file_and_log(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Three times the database with its log: one copy, and a rebuild twice over."""
        path = tmp_path / "silvasonic.db"
        connection = _station(path)  # kept open, so its rows are still in the log
        try:
            log = path.with_name("silvasonic.db-wal").stat().st_size
            size = path.stat().st_size + log
            assert log > 0
            assert step.database_size(path) == size
            assert step.required_space(path) == 3 * size

            def free(amount: int) -> None:
                monkeypatch.setattr(
                    step.shutil, "disk_usage", lambda _path: types.SimpleNamespace(free=amount)
                )

            free(3 * size - 1)
            with pytest.raises(step.NotEnoughSpaceError, match=str(3 * size)):
                step.check_free_space(path)
            free(3 * size)
            step.check_free_space(path)
        finally:
            connection.close()

    def test_backup_that_cannot_be_written_exits_1_before_any_change(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No backup, no migration."""
        path = tmp_path / "silvasonic.db"
        _station(path).close()

        def fail_replace(_src: object, _dst: object) -> None:
            raise OSError("disk read-only")

        monkeypatch.setattr(step.os, "replace", fail_replace)

        code = _step(path, release=next_release(REBUILD_MODULES))

        assert code == step.EXIT_FAILED
        assert schema_version(path) == V
        assert _backups(path) == []
        assert sorted(p.name for p in tmp_path.iterdir() if "partial" in p.name) == []

    def test_partial_backup_of_an_interrupted_run_is_replaced(self, tmp_path: Path) -> None:
        """A run that lost power while it copied must not block every run after it."""
        path = tmp_path / "silvasonic.db"
        _station(path).close()
        leftover = tmp_path / "silvasonic.db.pre-migration-20260101T000000Z.partial"
        leftover.write_bytes(b"half a copy")

        code = _step(path, release=next_release(REBUILD_MODULES))

        assert code == step.EXIT_OK
        assert schema_version(path) == V + 1
        [backup] = _backups(path)
        assert schema_version(backup) == V
        assert not leftover.exists()
        assert sorted(p.name for p in tmp_path.iterdir() if "partial" in p.name) == []

    def test_missing_directory_exits_1(self, tmp_path: Path) -> None:
        """The step does not create a workspace that is not there."""
        assert _step(tmp_path / "no-such-directory" / "silvasonic.db") == step.EXIT_FAILED

    def test_step_starts_without_the_services_libraries(self) -> None:
        """It runs before every database client at every start: sqlite3 is all it needs."""
        code = (
            "import sys, silvasonic.core.database.migrate\n"
            "heavy = ('sqlalchemy', 'aiosqlite', 'pydantic', 'pydantic_settings', 'structlog')\n"
            "print(sorted(name for name in heavy if name in sys.modules))"
        )
        loaded = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True
        )
        assert loaded.stdout.strip() == "[]"

    def test_result_is_one_json_line_with_the_keys_of_a_service_log(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Whoever reads the journal finds the step beside the services."""
        path = tmp_path / "silvasonic.db"
        _station(path).close()
        capsys.readouterr()

        assert _step(path, release=next_release(REBUILD_MODULES)) == step.EXIT_OK
        assert _step(path) == step.EXIT_NEWER  # the shipped files end one version earlier

        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert [line["event"] for line in lines] == [
            "migrate.backup_written",
            "migrate.migrated",
            "migrate.database_newer",
        ]
        for line in lines:
            assert line["service"] == "database-migrate"
            assert line["timestamp"].endswith("Z")
        assert [line["level"] for line in lines] == ["info", "info", "error"]
        [backup_file] = _backups(path)
        assert lines[0]["version"] == V
        assert lines[0]["backup"] == str(backup_file)
        assert (lines[1]["before"], lines[1]["version"], lines[1]["expected"]) == (V, V + 1, V + 1)
        assert lines[1]["backup"] == str(backup_file)
        assert lines[1]["database"] == str(path)
        assert lines[2]["exit_code"] == step.EXIT_NEWER
        assert lines[2]["found"] == V + 1

    def test_result_line_says_created_or_nothing_pending(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A start that changed nothing must not read like a migration in the journal."""
        path = tmp_path / "silvasonic.db"

        assert _step(path) == step.EXIT_OK
        assert _step(path) == step.EXIT_OK

        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert [(line["event"], line["version"]) for line in lines] == [
            ("migrate.created", V),
            ("migrate.nothing_pending", V),
        ]

    def test_module_entry_point_returns_the_exit_code(self, tmp_path: Path) -> None:
        """What the one-shot container runs: the process ends with the step's code."""
        path = tmp_path / "silvasonic.db"
        module = "silvasonic.core.database.migrate"
        command = [sys.executable, "-m", module, "--database", str(path)]

        created = subprocess.run(command, capture_output=True, text=True, check=False)
        assert created.returncode == step.EXIT_OK, created.stdout + created.stderr
        assert schema_version(path) == V

        connection = connect(path)
        connection.execute(f"PRAGMA user_version = {V + 1}")
        connection.close()
        refused = subprocess.run(command, capture_output=True, text=True, check=False)
        assert refused.returncode == step.EXIT_NEWER, refused.stdout + refused.stderr


async def _begin_and_insert(engine: Any, module: str) -> None:
    async with engine.begin() as conn:
        await conn.exec_driver_sql("INSERT INTO modules (id, updated_at) VALUES (?, 1)", (module,))


FLEET_FILES = {
    "0001_stations.sql": "CREATE TABLE stations (id TEXT PRIMARY KEY, token TEXT NOT NULL) STRICT;",
    "0002_station_names.sql": "ALTER TABLE stations ADD COLUMN name TEXT;\n",
}


def _fleet_files(directory: Path) -> tuple[Migration, ...]:
    """The files of a database that is not the station's, read from a directory."""
    directory.mkdir()
    for name, sql in FLEET_FILES.items():
        (directory / name).write_text(sql, encoding="utf-8")
    return load_migrations(directory)


def _fleet_refusal(found: int, expected: int) -> str:
    return f"fleet database {found} is newer than this server's {expected}"


@pytest.mark.integration
class TestAnotherDatabase:
    """The fleet server's database: other files, no station tables, its own words."""

    def test_files_of_another_directory_build_and_migrate_its_database(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Nothing of the station's schema arrives, and the run writes no line of the step."""
        files = _fleet_files(tmp_path / "migrations")
        path = tmp_path / "fleet.db"

        created = step.run(path, lock_timeout_s=5, available=files[:1])
        connection = connect(path)
        try:
            connection.execute("INSERT INTO stations (id, token) VALUES ('s1', 't')")
        finally:
            connection.close()
        migrated = step.run(path, lock_timeout_s=5, available=files)

        [backup_file] = _backups(path)
        assert (created.before, created.after, created.backup) == (0, 1, None)
        assert (migrated.before, migrated.after) == (1, 2)
        assert migrated.backup == backup_file
        connection = connect(path)
        try:
            assert table_names(connection) == ["stations"]
            assert _columns(connection, "stations") == ["id", "token", "name"]
            rows = connection.execute("SELECT id, token, name FROM stations").fetchall()
        finally:
            connection.close()
        assert rows == [("s1", "t", None)]
        assert capsys.readouterr().out == ""

    def test_backup_is_handed_to_the_caller_before_the_commit(self, tmp_path: Path) -> None:
        """The owner of the database logs it in its own words, while nothing is changed yet."""
        files = _fleet_files(tmp_path / "migrations")
        path = tmp_path / "fleet.db"
        step.run(path, lock_timeout_s=5, available=files[:1])
        seen: list[tuple[Path, int, int, int, list[str]]] = []

        def on_backup(backup: Path, version: int, pending: Sequence[Migration]) -> None:
            names = [migration.filename for migration in pending]
            seen.append((backup, schema_version(backup), schema_version(path), version, names))

        result = step.run(path, lock_timeout_s=5, available=files, on_backup=on_backup)

        [backup_file] = _backups(path)
        assert seen == [(backup_file, 1, 1, 1, ["0002_station_names.sql"])]
        assert result.backup == backup_file
        assert result.after == 2

    def test_newer_database_is_refused_in_the_words_of_its_owner(self, tmp_path: Path) -> None:
        """A fleet server's operator is not sent to the station's README."""
        files = _fleet_files(tmp_path / "migrations")
        path = tmp_path / "fleet.db"
        step.run(path, lock_timeout_s=5, available=files)

        with pytest.raises(SchemaVersionError) as by_run:
            step.run(path, lock_timeout_s=5, available=files[:1], refusal=_fleet_refusal)
        connection = connect(path)
        try:
            with pytest.raises(SchemaVersionError) as by_migrate:
                migrate(connection, files[:1], refusal=_fleet_refusal)
            with pytest.raises(SchemaVersionError) as by_default:
                migrate(connection, files[:1])
        finally:
            connection.close()

        for raised in (by_run, by_migrate):
            assert str(raised.value) == "fleet database 2 is newer than this server's 1"
            assert (raised.value.found, raised.value.expected) == (2, 1)
        assert str(by_default.value) == refusal_message(2, 1)
        assert schema_version(path) == 2


@pytest.mark.integration
class TestServiceRefusesAnotherVersion:
    """A service checks the version when it connects and at every ``BEGIN``."""

    async def test_open_connection_is_refused_after_a_migration(self, tmp_path: Path) -> None:
        """A service that kept running through the step must not write the old form."""
        path = tmp_path / "silvasonic.db"
        engine = create_station_engine(path)
        connects: list[object] = []
        event.listen(engine.sync_engine, "connect", lambda *args: connects.append(args))
        try:
            await _begin_and_insert(engine, "before")
            result = step.run(path, lock_timeout_s=5, available=next_release(REBUILD_MODULES))
            assert (result.before, result.after) == (V, V + 1)

            with pytest.raises(SchemaVersionError) as raised:
                await _begin_and_insert(engine, "after")

            # The refused transaction holds no lock and wrote nothing.
            other = sqlite3.connect(path, isolation_level=None, timeout=0)
            try:
                other.execute("BEGIN IMMEDIATE")
                modules = other.execute("SELECT id FROM modules").fetchall()
                other.execute("ROLLBACK")
            finally:
                other.close()
        finally:
            await engine.dispose()

        assert (raised.value.found, raised.value.expected) == (V + 1, V)
        assert modules == [("before",)]
        assert len(connects) == 1, "the refusal came from the connection opened before the step"

    @pytest.mark.parametrize("found", [V + 1, V - 1], ids=["newer", "older"])
    async def test_refused_transaction_frees_the_write_lock_at_once(
        self, tmp_path: Path, found: int
    ) -> None:
        """A service that keeps its connection after the refusal must not keep the lock with it.

        Newer: a migration ran under the service.  Older: a backup was put
        back under it.
        """
        path = tmp_path / "silvasonic.db"
        engine = create_station_engine(path)
        raw = connect(path)
        try:
            await _begin_and_insert(engine, "before")
            raw.execute(f"PRAGMA user_version = {found}")
            async with engine.connect() as conn:
                with pytest.raises(SchemaVersionError) as raised:
                    await conn.exec_driver_sql(
                        "INSERT INTO modules (id, updated_at) VALUES ('refused', 1)"
                    )
                assert (raised.value.found, raised.value.expected) == (found, V)
                # The connection is still checked out: nothing has reset it yet.
                other = sqlite3.connect(path, isolation_level=None, timeout=0)
                try:
                    other.execute("BEGIN IMMEDIATE")
                    other.execute("ROLLBACK")
                finally:
                    other.close()
        finally:
            raw.close()
            await engine.dispose()

    async def test_refusal_is_logged_once_and_its_end_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every transaction is refused; the log says so when it begins and when it is over."""
        path = tmp_path / "silvasonic.db"
        engine = create_station_engine(path)
        raw = connect(path)
        # The module's own logger, not capture_logs(): a logger keeps the
        # processors of the configuration at its first use, and a test in the
        # same process that configures logging again leaves it on those,
        # where capture_logs() does not reach.
        recorded = CapturingLogger()
        try:
            await _begin_and_insert(engine, "before")
            monkeypatch.setattr(session, "logger", recorded)
            raw.execute(f"PRAGMA user_version = {V + 1}")
            for module in ("first", "second"):
                with pytest.raises(SchemaVersionError):
                    await _begin_and_insert(engine, module)
            raw.execute(f"PRAGMA user_version = {V}")
            for module in ("third", "fourth"):
                await _begin_and_insert(engine, module)
        finally:
            raw.close()
            await engine.dispose()
        events = [
            (call.args[0], call.method_name)
            for call in recorded.calls
            if str(call.args[0]).startswith("database.schema_version")
        ]
        assert events == [
            ("database.schema_version_refused", "error"),
            ("database.schema_version_accepted", "info"),
        ]

    def test_connecting_to_an_older_database_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Before any transaction: a check that only connects sees the version too."""
        path = tmp_path / "silvasonic.db"
        _station(path).close()
        monkeypatch.setattr(schema, "SCHEMA_VERSION", V + 1)
        monkeypatch.setattr(session, "SCHEMA_VERSION", V + 1)
        connection = sqlite3.connect(path)
        try:
            with pytest.raises(SchemaVersionError, match="older") as raised:
                session._configure_connection(connection, None)
        finally:
            connection.close()
        assert (raised.value.found, raised.value.expected) == (V, V + 1)
        status = HealthMonitor().get_status()
        assert status["components"][SCHEMA_HEALTH_COMPONENT]["healthy"] is False

    async def test_read_only_connection_is_refused_as_well(self, tmp_path: Path) -> None:
        """The API reads without the lock; its queries know the old schema just the same."""
        path = tmp_path / "silvasonic.db"
        reader = create_station_engine(path, read_only=True)
        try:
            async with reader.connect() as conn:
                await conn.exec_driver_sql("SELECT count(*) FROM modules")
            step.run(path, lock_timeout_s=5, available=next_release(REBUILD_MODULES))
            with pytest.raises(SchemaVersionError):
                async with reader.connect() as conn:
                    await conn.exec_driver_sql("SELECT count(*) FROM modules")
        finally:
            await reader.dispose()

    async def test_refusal_shows_in_health_until_the_version_fits_again(
        self, tmp_path: Path
    ) -> None:
        """Not a locked database: the service stays up and says which version it found."""
        path = tmp_path / "silvasonic.db"
        monitor = HealthMonitor()
        monitor.update_status("main", True, "running")
        engine = create_station_engine(path)
        raw = connect(path)
        try:
            await _begin_and_insert(engine, "before")
            assert monitor.get_status()["status"] == "ok"

            raw.execute(f"PRAGMA user_version = {V + 1}")
            with pytest.raises(SchemaVersionError):
                await _begin_and_insert(engine, "refused")
            refused = monitor.get_status()

            raw.execute(f"PRAGMA user_version = {V}")
            await _begin_and_insert(engine, "accepted")
            accepted = monitor.get_status()
        finally:
            raw.close()
            await engine.dispose()

        component = refused["components"][SCHEMA_HEALTH_COMPONENT]
        assert refused["status"] == "error"
        assert component["healthy"] is False
        assert component["required"] is True
        assert f"version {V + 1} is newer" in component["details"]
        assert accepted["status"] == "ok"
        assert SCHEMA_HEALTH_COMPONENT not in accepted["components"]

    async def test_refusal_at_connect_shows_in_health(self, tmp_path: Path) -> None:
        """A service that starts on a database of another version reports it at once."""
        path = tmp_path / "silvasonic.db"
        connection = _station(path)
        connection.execute(f"PRAGMA user_version = {V + 1}")
        connection.close()
        engine = create_station_engine(path)
        try:
            with pytest.raises(SchemaVersionError):
                async with engine.connect() as conn:
                    await conn.exec_driver_sql("SELECT 1")
        finally:
            await engine.dispose()
        status = HealthMonitor().get_status()
        assert status["status"] == "error"
        assert status["components"][SCHEMA_HEALTH_COMPONENT]["healthy"] is False

    async def test_service_builds_a_new_database_but_never_migrates_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Under the code of a later release: the old file is refused, a new one is built."""
        old = tmp_path / "old.db"
        connection = _station(old)
        before = schema_objects(connection)
        connection.close()

        release = next_release(REBUILD_MODULES)
        monkeypatch.setattr(schema, "migrations", lambda: release)
        monkeypatch.setattr(schema, "SCHEMA_VERSION", len(release))
        monkeypatch.setattr(session, "SCHEMA_VERSION", len(release))

        engine = create_station_engine(old)
        try:
            with pytest.raises(SchemaVersionError, match="older") as raised:
                async with engine.connect() as conn:
                    await conn.exec_driver_sql("SELECT 1")
        finally:
            await engine.dispose()
        assert MIGRATE_COMMAND in str(raised.value)
        assert schema_version(old) == V
        connection = connect(old)
        try:
            assert schema_objects(connection) == before
        finally:
            connection.close()

        new = tmp_path / "new.db"
        engine = create_station_engine(new)
        try:
            async with engine.connect() as conn:
                foreign_keys = (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar_one()
                info = await conn.exec_driver_sql("PRAGMA table_info(modules)")
                columns = [row["name"] for row in info.mappings()]
        finally:
            await engine.dispose()
        assert schema_version(new) == len(release)
        assert "note" in columns
        assert foreign_keys == 1
