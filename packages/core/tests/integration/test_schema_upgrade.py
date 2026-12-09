"""The way from every released schema version to the newest (ADR-0039).

For each version there is a frozen fixture, ``tests/fixtures/database/
v<NNNN>.sql``: a station database of that version with a row in every table.
The test builds a database from the migration files up to that version,
loads the fixture, runs the migration step and looks at what arrives:

*   the checks of SQLite pass and every table is STRICT,
*   the schema is the one a new database gets,
*   the ORM reads every row,
*   the rows hold what the fixture put in (:func:`expected_at_head`),
*   every settings row holds exactly the fields of its model.

**A release that adds a migration** adds the fixture of its own version, and
describes in :func:`expected_at_head` what its file does to the rows of the
older fixtures.  It never edits an older fixture.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from silvasonic.core.database import migrate as step
from silvasonic.core.database import schema, session
from silvasonic.core.database.models.base import Base
from silvasonic.core.database.schema import SCHEMA_VERSION, Migration, migrate, migrations
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas.settings import SETTINGS_SECTIONS
from silvasonic.test_utils.schema import (
    REBUILD_MODULES,
    connect,
    next_release,
    rebuild,
    schema_objects,
    schema_version,
    table_names,
    table_rows,
)
from sqlalchemy import func, select

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "database"

VERSIONS = list(range(1, SCHEMA_VERSION + 1))

Rows = dict[str, list[dict[str, Any]]]


def fixture_path(version: int) -> Path:
    """The frozen fixture of a schema version."""
    return FIXTURES / f"v{version:04d}.sql"


def expected_at_head(rows: Rows, version: int) -> Rows:
    """What the rows of the fixture of ``version`` look like at the newest version.

    A release that adds a migration states its effect here, for every older
    version.  0002 bounds a stored ``thread_count`` of the analysis workers
    to 4 (the fixture of 0001 holds 2, so it changes no row of it).
    """
    if version < 2:
        for row in rows["settings"]:
            value = json.loads(row["value"])
            count = value.get("thread_count") if isinstance(value, dict) else None
            number = isinstance(count, int | float) and not isinstance(count, bool)
            if row["section"] in ("birdnet", "bats") and number and count > 4:
                # SQLite's json_set writes the object compact, keys in place
                row["value"] = json.dumps({**value, "thread_count": 4}, separators=(",", ":"))
                row["revision"] += 1  # the trigger counts the update
    if version < 3:
        for row in rows["users"]:
            row.setdefault("role", "viewer")
            row.setdefault("display_name", None)
            row.setdefault("language", None)
            row.setdefault("totp_enabled", 0)
            row.setdefault("last_login_at", None)
        for table in ("sessions", "api_tokens", "auth_throttle", "audit_log"):
            rows.setdefault(table, [])
    return rows


def set_thread_counts(path: Path, counts: dict[str, Any]) -> Rows:
    """Store ``thread_count`` per settings section as a station may have; return the rows."""
    connection = connect(path)
    try:
        for section, count in counts.items():
            connection.execute(
                "UPDATE settings SET value = json_set(value, '$.thread_count', json(?)) "
                "WHERE section = ?",
                (json.dumps(count), section),
            )
        connection.commit()
        return table_rows(connection)
    finally:
        connection.close()


def thread_counts(path: Path) -> dict[str, Any]:
    connection = connect(path)
    try:
        return {
            section: json.loads(value).get("thread_count")
            for section, value in connection.execute("SELECT section, value FROM settings")
            if section in ("birdnet", "bats")
        }
    finally:
        connection.close()


def build(path: Path, version: int, release: tuple[Migration, ...] | None = None) -> Rows:
    """Create a database at ``version`` with its fixture and return the rows as stored."""
    files = (release or migrations())[:version]
    connection = connect(path)
    try:
        connection.execute("PRAGMA journal_mode = WAL").fetchall()
        migrate(connection, files)
        # A station fills its tables with foreign keys on.
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(fixture_path(version).read_text(encoding="utf-8"))
        return table_rows(connection)
    finally:
        connection.close()


def settings_problems(section: str, value: Any) -> list[str]:
    """What keeps a settings row from being exactly its model."""
    model: type[BaseModel] | None = SETTINGS_SECTIONS.get(section)
    if model is None:
        return [f"settings: section {section!r} has no model"]
    if not isinstance(value, dict):
        return [f"settings.{section}: not an object"]
    problems = []
    unknown = sorted(set(value) - set(model.model_fields))
    missing = sorted(set(model.model_fields) - set(value))
    if unknown:
        problems.append(f"settings.{section}: keys the model does not know: {unknown}")
    if missing:
        problems.append(f"settings.{section}: fields the row lacks: {missing}")
    if not unknown and not missing:
        dumped = model.model_validate(value).model_dump(mode="json")
        if dumped != value:
            problems.append(f"settings.{section}: the model reads {dumped}, the row holds {value}")
    return problems


async def problems_at_head(path: Path, expected: Rows) -> list[str]:
    """Everything that is wrong with a migrated database; empty if nothing is."""
    problems: list[str] = []
    fresh = connect(":memory:")
    migrated = connect(path)
    try:
        migrate(fresh, schema.migrations())
        if migrated.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            problems.append("integrity_check fails")
        if migrated.execute("PRAGMA foreign_key_check").fetchall():
            problems.append("foreign_key_check finds broken references")
        for _, name, kind, _, _, strict in migrated.execute("PRAGMA table_list"):
            if kind == "table" and not name.startswith("sqlite_") and not strict:
                problems.append(f"{name} is not STRICT")
        if schema_objects(migrated) != schema_objects(fresh):
            differing = sorted(
                name
                for name in schema_objects(migrated).keys() | schema_objects(fresh).keys()
                if schema_objects(migrated).get(name) != schema_objects(fresh).get(name)
            )
            problems.append(f"schema differs from a new database in {differing}")
        rows = table_rows(migrated)
        for table in sorted(expected.keys() | rows.keys()):
            if rows.get(table) != expected.get(table):
                problems.append(f"{table}: rows are not what the fixture put in")
        for row in rows.get("settings", []):
            problems += settings_problems(row["section"], json.loads(row["value"]))
        counts = {table: len(found) for table, found in rows.items()}
    finally:
        fresh.close()
        migrated.close()

    mapped = {str(mapper.class_.__tablename__): mapper.class_ for mapper in Base.registry.mappers}
    if set(mapped) != set(counts):
        problems.append(f"ORM models and tables differ: {sorted(set(mapped) ^ set(counts))}")
    engine = create_station_engine(path)
    try:
        async with engine.connect() as conn:
            for table, model in sorted(mapped.items()):
                objects = (await conn.execute(select(model))).all()
                counted = (await conn.execute(select(func.count()).select_from(model))).scalar_one()
                if not (len(objects) == counted == counts.get(table)):
                    problems.append(f"{table}: the ORM reads {len(objects)} of {counted} rows")
    finally:
        await engine.dispose()
    return problems


@pytest.mark.integration
class TestFixtures:
    """Each released version has its frozen station database."""

    def test_a_fixture_exists_for_every_version(self) -> None:
        """A release that adds a migration adds the fixture of its version."""
        missing = [fixture_path(v).name for v in VERSIONS if not fixture_path(v).is_file()]
        assert missing == []
        assert sorted(p.name for p in FIXTURES.glob("*.sql")) == [
            fixture_path(v).name for v in VERSIONS
        ]

    @pytest.mark.parametrize("version", VERSIONS)
    def test_fixture_fills_every_table(self, tmp_path: Path, version: int) -> None:
        """A table without a row would cross a migration unseen."""
        rows = build(tmp_path / "station.db", version)
        empty = sorted(table for table, found in rows.items() if not found)
        assert empty == []

    @pytest.mark.parametrize("version", VERSIONS)
    def test_fixture_fills_every_column_once(self, tmp_path: Path, version: int) -> None:
        """A column that is NULL in every row would cross a migration unseen."""
        rows = build(tmp_path / "station.db", version)
        never_set = sorted(
            f"{table}.{column}"
            for table, found in rows.items()
            for column in found[0]
            if all(row[column] is None for row in found)
        )
        assert never_set == []

    def test_newest_fixture_sets_every_settings_field_off_its_default(self, tmp_path: Path) -> None:
        """A field at its default cannot tell a kept value from a re-applied default."""
        rows = build(tmp_path / "station.db", SCHEMA_VERSION)
        stored = {row["section"]: json.loads(row["value"]) for row in rows["settings"]}
        assert sorted(stored) == sorted(SETTINGS_SECTIONS)
        at_default = sorted(
            f"{section}.{field}"
            for section, model in SETTINGS_SECTIONS.items()
            for field, default in model().model_dump(mode="json").items()
            if stored[section].get(field, default) == default
        )
        assert at_default == []


@pytest.mark.integration
class TestUpgrade:
    """A database of each released version arrives whole at the newest."""

    @pytest.mark.parametrize("version", VERSIONS)
    async def test_upgrade_reaches_the_newest_version(self, tmp_path: Path, version: int) -> None:
        """The step brings the fixture of every version to this code's schema."""
        path = tmp_path / "silvasonic.db"
        before = build(path, version)

        result = step.run(path, lock_timeout_s=5)

        assert (result.before, result.after) == (version, SCHEMA_VERSION)
        assert await problems_at_head(path, expected_at_head(before, version)) == []

    async def test_a_thread_count_above_the_maximum_is_bounded_on_the_way_from_0001(
        self, tmp_path: Path
    ) -> None:
        """8 and 12.0 become 4, each row's revision counts the change; the rest stays."""
        path = tmp_path / "silvasonic.db"
        build(path, 1)
        before = set_thread_counts(path, {"birdnet": 8, "bats": 12.0})

        step.run(path, lock_timeout_s=5)

        assert thread_counts(path) == {"birdnet": 4, "bats": 4}
        assert await problems_at_head(path, expected_at_head(before, 1)) == []

    async def test_a_thread_count_within_the_maximum_or_not_a_number_is_left_alone(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "silvasonic.db"
        build(path, 1)
        before = set_thread_counts(path, {"birdnet": 4, "bats": "8"})

        step.run(path, lock_timeout_s=5)

        assert thread_counts(path) == {"birdnet": 4, "bats": "8"}
        connection = connect(path)
        try:
            assert table_rows(connection)["settings"] == before["settings"]
        finally:
            connection.close()

    async def test_a_migration_the_rest_did_not_follow_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The checks above are not trivially true: a file nobody else followed fails them.

        The code of a later release, whose migration gives ``modules`` a
        column and the ``birdnet`` settings a field, while neither
        :func:`expected_at_head` nor the settings model were told.
        """
        path = tmp_path / "silvasonic.db"
        before = build(path, SCHEMA_VERSION)
        release = next_release(REBUILD_MODULES)
        monkeypatch.setattr(schema, "migrations", lambda: release)
        monkeypatch.setattr(schema, "SCHEMA_VERSION", len(release))
        monkeypatch.setattr(session, "SCHEMA_VERSION", len(release))

        result = step.run(path, lock_timeout_s=5, available=release)
        problems = await problems_at_head(path, expected_at_head(before, SCHEMA_VERSION))

        assert (result.before, result.after) == (SCHEMA_VERSION, SCHEMA_VERSION + 1)
        assert problems == [
            "modules: rows are not what the fixture put in",
            "settings: rows are not what the fixture put in",
            "settings.birdnet: keys the model does not know: ['volume']",
        ]

    async def test_rows_carried_through_a_rebuild_are_the_fixture_rows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With the effect of the file stated, the same database passes: only that changed."""
        path = tmp_path / "silvasonic.db"
        before = build(path, SCHEMA_VERSION)
        release = next_release(REBUILD_MODULES)
        monkeypatch.setattr(schema, "migrations", lambda: release)
        monkeypatch.setattr(schema, "SCHEMA_VERSION", len(release))
        monkeypatch.setattr(session, "SCHEMA_VERSION", len(release))
        expected = expected_at_head(before, SCHEMA_VERSION)
        for row in expected["modules"]:
            row["note"] = "none -- yet"
        for row in expected["settings"]:
            if row["section"] == "birdnet":
                value = json.loads(row["value"])
                row["value"] = json.dumps({**value, "volume": 7}, separators=(",", ":"))
                row["revision"] += 1  # the trigger counts the update

        step.run(path, lock_timeout_s=5, available=release)
        problems = await problems_at_head(path, expected)

        assert problems == ["settings.birdnet: keys the model does not know: ['volume']"]
        assert schema_version(step.backup_path(path)) == SCHEMA_VERSION

    async def test_switch_history_survives_rebuilds_and_keeps_growing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A rebuild of ``switches`` and of ``microphones`` keeps every switch and every trigger.

        The triggers of ``microphones`` and ``modules`` and the two views name
        ``switches``, so its rebuild drops and creates them again (ADR-0039 §2).
        """
        path = tmp_path / "silvasonic.db"
        before = build(path, SCHEMA_VERSION)
        release = next_release(rebuild("switches"), rebuild("microphones"))
        monkeypatch.setattr(schema, "migrations", lambda: release)
        monkeypatch.setattr(schema, "SCHEMA_VERSION", len(release))
        monkeypatch.setattr(session, "SCHEMA_VERSION", len(release))

        step.run(path, lock_timeout_s=5, available=release)

        assert await problems_at_head(path, expected_at_head(before, SCHEMA_VERSION)) == []
        connection = connect(path)
        try:
            connection.execute("UPDATE microphones SET enabled = 1 - enabled")
            connection.execute("UPDATE modules SET enabled = 1 - enabled WHERE id = 'birdnet'")
            written = connection.execute("SELECT count(*) FROM switches").fetchone()[0]
            with pytest.raises(sqlite3.IntegrityError, match="switches only grows"):
                connection.execute("DELETE FROM switches")
        finally:
            connection.close()
        assert written == len(before["switches"]) + 2

    def test_fixture_database_refuses_a_broken_reference(self, tmp_path: Path) -> None:
        """The fixture is loaded with foreign keys on, as a station writes."""
        path = tmp_path / "station.db"
        build(path, SCHEMA_VERSION)
        connection = connect(path)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                connection.execute("DELETE FROM microphones")
            assert "microphones" in table_names(connection)
        finally:
            connection.close()
