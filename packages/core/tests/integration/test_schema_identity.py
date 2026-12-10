"""A database not built from the baseline is refused (ADR-0039).

``user_version`` alone cannot tell the baseline from the schemas before it:
the first SQLite schema of November and every earlier state of
``0001_baseline.sql`` are at version 1 as well.  Building version 1 sets
``PRAGMA application_id``; the migration step and every service refuse a
file that holds a schema without it.

``tests/fixtures/database/foreign/`` holds the three kinds of file a station
may still have, copied verbatim from the history.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from silvasonic.core.database import migrate as step
from silvasonic.core.database import session
from silvasonic.core.database.schema import (
    SCHEMA_VERSION,
    STATION_APPLICATION_ID,
    ForeignDatabaseError,
    SchemaVersionError,
    load_migrations,
    migrate,
)
from silvasonic.core.database.session import SCHEMA_HEALTH_COMPONENT, create_station_engine
from silvasonic.core.health import HealthMonitor, report_condition
from silvasonic.test_utils.schema import connect, schema_objects, schema_version

FOREIGN = Path(__file__).parent.parent / "fixtures" / "database" / "foreign"

#: Each foreign file, with the ``user_version`` the code of its time wrote.
FOREIGN_FILES = [
    pytest.param("november_v1.sql", 1, id="november-v1"),
    pytest.param("dev_v3.sql", 3, id="pre-baseline-v3"),
    pytest.param("baseline_ed282d7.sql", 1, id="earlier-baseline"),
]


def _build(path: Path, name: str, version: int) -> dict[str, str]:
    """A database as the code of that time built it; its schema objects."""
    connection = connect(path)
    try:
        connection.executescript((FOREIGN / name).read_text(encoding="utf-8"))
        connection.execute(f"PRAGMA user_version = {version}")
        return schema_objects(connection)
    finally:
        connection.close()


def _application_id(path: Path) -> int:
    connection = connect(path)
    try:
        return int(connection.execute("PRAGMA application_id").fetchone()[0])
    finally:
        connection.close()


@pytest.fixture(autouse=True)
def _clear_schema_condition() -> Iterator[None]:
    """A refusal reported by one test must not show in the health of the next."""
    yield
    report_condition(SCHEMA_HEALTH_COMPONENT, None)


@pytest.mark.integration
class TestForeignFiles:
    """The three files that are not the baseline, whatever their version says."""

    @pytest.mark.parametrize(("name", "version"), FOREIGN_FILES)
    def test_migration_step_exits_6_and_changes_nothing(
        self, tmp_path: Path, name: str, version: int, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Not "nothing pending", not "newer": a refusal of its own, no backup, no change."""
        path = tmp_path / "silvasonic.db"
        before = _build(path, name, version)

        assert step.main(["--database", str(path), "--lock-timeout", "5"]) == step.EXIT_FOREIGN

        connection = connect(path)
        try:
            assert schema_objects(connection) == before
        finally:
            connection.close()
        assert schema_version(path) == version
        assert _application_id(path) == 0
        assert list(tmp_path.glob(f"{path.name}.pre-migration-*")) == []
        line = capsys.readouterr().out
        assert '"event": "migrate.database_foreign"' in line
        assert "not built from the v0.9.0 baseline" in line

    @pytest.mark.parametrize(("name", "version"), FOREIGN_FILES)
    def test_a_service_refuses_it_at_connect(self, tmp_path: Path, name: str, version: int) -> None:
        """Every service: refused before the first transaction, reported in health."""
        path = tmp_path / "silvasonic.db"
        _build(path, name, version)
        connection = sqlite3.connect(path)
        try:
            with pytest.raises(ForeignDatabaseError, match="application_id 0x0") as raised:
                session._configure_connection(connection, None)
        finally:
            connection.close()
        assert (raised.value.found, raised.value.application_id) == (version, 0)
        status = HealthMonitor().get_status()
        assert status["components"][SCHEMA_HEALTH_COMPONENT]["healthy"] is False

    @pytest.mark.parametrize(("name", "version"), FOREIGN_FILES)
    def test_a_refusal_is_a_schema_version_error(
        self, tmp_path: Path, name: str, version: int
    ) -> None:
        """Every handler of a refused version handles it: no service needs to learn a new one."""
        path = tmp_path / "silvasonic.db"
        _build(path, name, version)
        connection = connect(path)
        try:
            with pytest.raises(SchemaVersionError):
                migrate(connection)
        finally:
            connection.close()


@pytest.mark.integration
class TestTheBaselinesOwnFiles:
    """What the files build carries the identity, and keeps it."""

    def test_the_step_marks_a_new_file(self, tmp_path: Path) -> None:
        """A file the step creates is the baseline, and the next run finds nothing pending."""
        path = tmp_path / "silvasonic.db"
        assert step.main(["--database", str(path)]) == step.EXIT_OK
        assert _application_id(path) == STATION_APPLICATION_ID
        assert step.main(["--database", str(path)]) == step.EXIT_OK

    async def test_a_service_marks_a_new_file(self, tmp_path: Path) -> None:
        """The first service to open a new file builds and marks it in one transaction."""
        path = tmp_path / "silvasonic.db"
        engine = create_station_engine(path)
        try:
            async with engine.begin() as conn:
                await conn.exec_driver_sql("SELECT count(*) FROM modules")
        finally:
            await engine.dispose()
        assert _application_id(path) == STATION_APPLICATION_ID
        assert schema_version(path) == SCHEMA_VERSION

    async def test_an_open_connection_is_refused_once_the_identity_is_gone(
        self, tmp_path: Path
    ) -> None:
        """Checked at every BEGIN, like the version: a file swapped under a service is refused."""
        path = tmp_path / "silvasonic.db"
        engine = create_station_engine(path)
        try:
            async with engine.begin() as conn:
                await conn.exec_driver_sql("SELECT count(*) FROM modules")
            raw = connect(path)
            try:
                raw.execute("PRAGMA application_id = 0")
            finally:
                raw.close()
            with pytest.raises(ForeignDatabaseError):
                async with engine.begin() as conn:
                    await conn.exec_driver_sql("SELECT count(*) FROM modules")
        finally:
            await engine.dispose()

    def test_another_programs_empty_file_is_not_taken_over(self, tmp_path: Path) -> None:
        """Version 0 with an application_id of its own is not new: it belongs to someone else."""
        path = tmp_path / "silvasonic.db"
        raw = connect(path)
        try:
            raw.execute("PRAGMA application_id = 305419896")  # 0x12345678
        finally:
            raw.close()
        assert step.main(["--database", str(path)]) == step.EXIT_FOREIGN
        connection = connect(path)
        try:
            assert schema_objects(connection) == {}
        finally:
            connection.close()

    def test_another_database_brings_its_own_identity(self, tmp_path: Path) -> None:
        """A database built with one identity is refused by files that bring another."""
        files = tmp_path / "files"
        files.mkdir()
        (files / "0001_start.sql").write_text("CREATE TABLE fleet (id INTEGER PRIMARY KEY);\n")
        available = load_migrations(files)
        path = tmp_path / "fleet.db"

        step.run(path, lock_timeout_s=5, available=available, identity=0x464C4554)
        assert _application_id(path) == 0x464C4554

        with pytest.raises(ForeignDatabaseError, match="application_id 0x464c4554"):
            step.run(path, lock_timeout_s=5, available=available)
