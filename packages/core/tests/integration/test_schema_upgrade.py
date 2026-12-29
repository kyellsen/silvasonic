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
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from silvasonic.core.database import migrate as step
from silvasonic.core.database import schema, session
from silvasonic.core.database.models.base import Base
from silvasonic.core.database.schema import (
    SCHEMA_VERSION,
    Migration,
    MigrationError,
    migrate,
    migrations,
)
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas.settings import SETTINGS_SECTIONS
from silvasonic.core.schemas.species import CHIROPTERA_GENERA, genus_of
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
    to 4 (the fixture of 0001 holds 2, so it changes no row of it).  0003
    raises the old factory defaults of the bats trigger (16 dB -> 23 dB,
    9 kHz -> 15 kHz) independently where stored (the fixtures hold custom
    values 18 dB and 12 kHz, so it changes none of them).  0004 adds auth
    columns and tables and removes legacy ``users`` rows whose password hash
    is not Argon2id (clearing ``detections.reviewed_by`` where it referenced
    a removed row so foreign keys stay intact).  0005 adds ``trusted_devices``,
    refines ``auth_throttle`` scopes and repeats the non-Argon2id cleanup.
    0006 replaces the empty ``weather_observations`` table with the four
    ``environment_*`` tables (refusing to run when ``weather_observations``
    holds a row).  0008 turns a stored ``birdnet.model`` of ``birdnet-2.4``
    into ``auto`` and leaves every other value untouched (the fixtures hold
    ``birdnet-plus-3.0-10k-bnl``, so it changes none of them).  0009 moves
    ``species`` rows of category ``mammal`` whose genus is in
    :data:`CHIROPTERA_GENERA` to ``bat`` and ``human`` rows of record type
    ``species`` to ``sound_class`` (the fixtures hold birds and ``engine``,
    so it changes none of them).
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
        for row in rows["settings"]:
            if row["section"] != "bats":
                continue
            value = json.loads(row["value"])
            if not isinstance(value, dict):
                continue
            threshold = value.get("trigger_threshold_db")
            min_freq = value.get("trigger_min_frequency_hz")
            update_threshold = (
                isinstance(threshold, int | float)
                and not isinstance(threshold, bool)
                and threshold == 16.0
            )
            update_min_freq = (
                isinstance(min_freq, int | float)
                and not isinstance(min_freq, bool)
                and min_freq == 9000.0
            )
            if update_threshold or update_min_freq:
                updated = dict(value)
                if update_threshold:
                    updated["trigger_threshold_db"] = 23.0
                if update_min_freq:
                    updated["trigger_min_frequency_hz"] = 15000.0
                # SQLite's json_set writes the object compact, keys in place
                row["value"] = json.dumps(updated, separators=(",", ":"))
                row["revision"] += 1  # one UPDATE, so the trigger bumps revision once
    if version < 4:
        removed_user_ids = {
            row["id"]
            for row in rows["users"]
            if not str(row["password_hash"]).startswith("$argon2id$")
        }
        rows["users"] = [
            {
                **row,
                "role": row.get("role", "viewer"),
                "display_name": row.get("display_name", None),
                "language": row.get("language", None),
                "totp_enabled": row.get("totp_enabled", 0),
                "last_login_at": row.get("last_login_at", None),
            }
            for row in rows["users"]
            if row["id"] not in removed_user_ids
        ]
        for detection in rows["detections"]:
            if detection["reviewed_by"] in removed_user_ids:
                detection["reviewed_by"] = None
        for table in ("sessions", "api_tokens", "auth_throttle", "audit_log", "spent_setup_codes"):
            rows.setdefault(table, [])
    if version < 5:
        removed_user_ids = {
            row["id"]
            for row in rows["users"]
            if not str(row["password_hash"]).startswith("$argon2id$")
        }
        if removed_user_ids:
            rows["users"] = [row for row in rows["users"] if row["id"] not in removed_user_ids]
            for detection in rows["detections"]:
                if detection["reviewed_by"] in removed_user_ids:
                    detection["reviewed_by"] = None
            rows["sessions"] = [
                row for row in rows["sessions"] if row["user_id"] not in removed_user_ids
            ]
            rows["api_tokens"] = [
                row for row in rows["api_tokens"] if row["user_id"] not in removed_user_ids
            ]
        rows["auth_throttle"] = [
            row for row in rows["auth_throttle"] if row["scope"] != "account_device"
        ]
        rows.setdefault("trusted_devices", [])
    if version < 6:
        rows.pop("weather_observations", None)
        for table in (
            "environment_sources",
            "environment_series",
            "environment_fetches",
            "environment_observations",
        ):
            rows.setdefault(table, [])
    if version < 7:
        canonical_re = re.compile(
            r"(?:^|/)\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z_\d+s_"
            r"(?P<run_id>[0-9a-f]{8})_(?P<seq>\d{8})(?:_unsynced)?\.(?:flac|wav)$"
        )
        migrated_recordings = []
        for row in rows["recordings"]:
            match = canonical_re.search(str(row["raw_path"]))
            migrated_recordings.append(
                {
                    **row,
                    "original_started_at": None,
                    "time_quality": "synced" if row["clock_synced"] else "unsynced",
                    "run_id": match.group("run_id") if match else None,
                    "sequence": int(match.group("seq")) if match else None,
                }
            )
        rows["recordings"] = migrated_recordings
    if version < 8:
        for row in rows["settings"]:
            if row["section"] != "birdnet":
                continue
            value = json.loads(row["value"])
            if isinstance(value, dict) and value.get("model") == "birdnet-2.4":
                row["value"] = json.dumps({**value, "model": "auto"}, separators=(",", ":"))
                row["revision"] += 1
    if version < 9:
        for row in rows["species"]:
            if (
                row["category"] == "mammal"
                and genus_of(str(row["scientific_name"])) in CHIROPTERA_GENERA
            ):
                row["category"] = "bat"
            if row["category"] == "human" and row["record_type"] == "species":
                row["record_type"] = "sound_class"
    return rows


def clear_weather_observations(path: Path) -> Rows:
    """Empty ``weather_observations`` on a pre-v6 fixture database; return the rows.

    Frozen fixtures v0001..v0005 put one row into every table so each table
    is exercised at its own version, whereas every real station in the field
    holds zero rows in ``weather_observations`` (no service ever wrote it).
    Migration 0006 refuses to drop a non-empty table, so upgrade tests that
    exercise the normal field upgrade path empty it first; the refusal on a
    non-empty table is tested explicitly.
    """
    connection = connect(path)
    try:
        connection.execute("DELETE FROM weather_observations")
        connection.commit()
        return table_rows(connection)
    finally:
        connection.close()


def set_bats_settings(path: Path, value: dict[str, Any] | None) -> Rows:
    """Replace or remove the ``bats`` settings row in ``path``; return the rows."""
    connection = connect(path)
    try:
        if value is None:
            connection.execute("DELETE FROM settings WHERE section = 'bats'")
        else:
            connection.execute(
                "UPDATE settings SET value = ? WHERE section = 'bats'",
                (json.dumps(value),),
            )
        connection.commit()
        return table_rows(connection)
    finally:
        connection.close()


def bats_settings_row(path: Path) -> tuple[dict[str, Any], int]:
    """Return ``(parsed_value, revision)`` for the ``bats`` settings row."""
    connection = connect(path)
    try:
        raw, revision = connection.execute(
            "SELECT value, revision FROM settings WHERE section = 'bats'"
        ).fetchone()
        return json.loads(raw), int(revision)
    finally:
        connection.close()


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
        if version < 6:
            before = clear_weather_observations(path)

        result = step.run(path, lock_timeout_s=5)

        assert (result.before, result.after) == (version, SCHEMA_VERSION)
        assert await problems_at_head(path, expected_at_head(before, version)) == []

    async def test_a_thread_count_above_the_maximum_is_bounded_on_the_way_from_0001(
        self, tmp_path: Path
    ) -> None:
        """8 and 12.0 become 4, each row's revision counts the change; the rest stays."""
        path = tmp_path / "silvasonic.db"
        build(path, 1)
        clear_weather_observations(path)
        before = set_thread_counts(path, {"birdnet": 8, "bats": 12.0})

        step.run(path, lock_timeout_s=5)

        assert thread_counts(path) == {"birdnet": 4, "bats": 4}
        assert await problems_at_head(path, expected_at_head(before, 1)) == []

    async def test_a_thread_count_within_the_maximum_or_not_a_number_is_left_alone(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "silvasonic.db"
        build(path, 1)
        clear_weather_observations(path)
        before = set_thread_counts(path, {"birdnet": 4, "bats": "8"})

        step.run(path, lock_timeout_s=5)

        assert thread_counts(path) == {"birdnet": 4, "bats": "8"}
        connection = connect(path)
        try:
            assert table_rows(connection)["settings"] == before["settings"]
        finally:
            connection.close()

    @pytest.mark.parametrize(
        ("stored_threshold", "stored_min_freq", "expected_threshold", "expected_min_freq"),
        [
            pytest.param(16.0, 9000.0, 23.0, 15000.0, id="both-old-defaults-float"),
            pytest.param(16, 9000, 23.0, 15000.0, id="both-old-defaults-int"),
            pytest.param(16.0, 12000.0, 23.0, 12000.0, id="old-threshold-custom-min-freq"),
            pytest.param(20.0, 9000.0, 20.0, 15000.0, id="custom-threshold-old-min-freq"),
        ],
    )
    async def test_bats_old_trigger_defaults_are_migrated_independently(
        self,
        tmp_path: Path,
        stored_threshold: float,
        stored_min_freq: float,
        expected_threshold: float,
        expected_min_freq: float,
    ) -> None:
        """0003 updates each old default on its own and bumps revision exactly once."""
        path = tmp_path / "silvasonic.db"
        build(path, 2)
        clear_weather_observations(path)
        base_value, _ = bats_settings_row(path)
        before = set_bats_settings(
            path,
            {
                **base_value,
                "trigger_threshold_db": stored_threshold,
                "trigger_min_frequency_hz": stored_min_freq,
            },
        )
        _, revision_before = bats_settings_row(path)

        result = step.run(path, lock_timeout_s=5)
        after_value, revision_after = bats_settings_row(path)

        assert result.after >= 3
        assert (result.before, result.after) == (2, SCHEMA_VERSION)
        assert after_value["trigger_threshold_db"] == expected_threshold
        assert after_value["trigger_min_frequency_hz"] == expected_min_freq
        assert revision_after == revision_before + 1
        assert await problems_at_head(path, expected_at_head(before, 2)) == []

    @pytest.mark.parametrize(
        ("stored_threshold", "stored_min_freq"),
        [
            pytest.param(18.0, 12000.0, id="custom-values"),
            pytest.param(23.0, 15000.0, id="already-new-defaults"),
            pytest.param("16.0", "9000.0", id="non-numeric-strings"),
        ],
    )
    async def test_bats_custom_trigger_values_are_untouched(
        self,
        tmp_path: Path,
        stored_threshold: Any,
        stored_min_freq: Any,
    ) -> None:
        """0003 leaves operator values alone and does not bump revision."""
        path = tmp_path / "silvasonic.db"
        build(path, 2)
        clear_weather_observations(path)
        base_value, _ = bats_settings_row(path)
        before = set_bats_settings(
            path,
            {
                **base_value,
                "trigger_threshold_db": stored_threshold,
                "trigger_min_frequency_hz": stored_min_freq,
            },
        )
        _, revision_before = bats_settings_row(path)

        result = step.run(path, lock_timeout_s=5)
        after_value, revision_after = bats_settings_row(path)

        assert result.after >= 3
        assert after_value["trigger_threshold_db"] == stored_threshold
        assert after_value["trigger_min_frequency_hz"] == stored_min_freq
        assert revision_after == revision_before
        connection = connect(path)
        try:
            assert table_rows(connection)["settings"] == before["settings"]
        finally:
            connection.close()

    async def test_bats_migration_does_not_insert_missing_key(self, tmp_path: Path) -> None:
        """A partial bats row with only one old default keeps the other key absent."""
        path = tmp_path / "silvasonic.db"
        build(path, 2)
        clear_weather_observations(path)
        set_bats_settings(path, {"min_confidence": 0.6, "trigger_threshold_db": 16.0})
        _, revision_before = bats_settings_row(path)

        result = step.run(path, lock_timeout_s=5)
        after_value, revision_after = bats_settings_row(path)

        assert result.after >= 3
        assert after_value == {"min_confidence": 0.6, "trigger_threshold_db": 23.0}
        assert revision_after == revision_before + 1

    async def test_bats_migration_is_idempotent_on_second_run(self, tmp_path: Path) -> None:
        """Running the step again, or re-applying 0003 SQL, changes neither values nor revision."""
        path = tmp_path / "silvasonic.db"
        build(path, 2)
        clear_weather_observations(path)
        base_value, _ = bats_settings_row(path)
        set_bats_settings(
            path,
            {
                **base_value,
                "trigger_threshold_db": 16.0,
                "trigger_min_frequency_hz": 9000.0,
            },
        )

        first = step.run(path, lock_timeout_s=5)
        value_after_first, revision_after_first = bats_settings_row(path)

        assert first.after >= 3
        assert (first.before, first.after) == (2, SCHEMA_VERSION)
        assert value_after_first["trigger_threshold_db"] == 23.0
        assert value_after_first["trigger_min_frequency_hz"] == 15000.0

        second = step.run(path, lock_timeout_s=5)
        value_after_second, revision_after_second = bats_settings_row(path)
        assert (second.before, second.after, second.backup) == (
            SCHEMA_VERSION,
            SCHEMA_VERSION,
            None,
        )
        assert value_after_second == value_after_first
        assert revision_after_second == revision_after_first

        # Even if the 0003 SQL statements run again directly, the WHERE guard leaves the row alone.
        migration_0003 = migrations()[2]
        connection = connect(path)
        try:
            for statement in migration_0003.statements:
                connection.execute(statement)
            connection.commit()
        finally:
            connection.close()
        value_after_reapply, revision_after_reapply = bats_settings_row(path)
        assert value_after_reapply == value_after_first
        assert revision_after_reapply == revision_after_first

    async def test_bats_migration_succeeds_without_a_bats_settings_row(
        self, tmp_path: Path
    ) -> None:
        """A station whose settings table has no ``bats`` row migrates without error."""
        path = tmp_path / "silvasonic.db"
        build(path, 2)
        clear_weather_observations(path)
        before = set_bats_settings(path, None)

        result = step.run(path, lock_timeout_s=5)

        assert result.after >= 3
        assert (result.before, result.after) == (2, SCHEMA_VERSION)
        assert await problems_at_head(path, expected_at_head(before, 2)) == []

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

        result = step.run(path, lock_timeout_s=5, available=release)
        problems = await problems_at_head(path, expected)

        assert problems == ["settings.birdnet: keys the model does not know: ['volume']"]
        assert result.backup is not None
        assert schema_version(result.backup) == SCHEMA_VERSION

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

    async def test_v092_bcrypt_admin_is_removed_and_station_data_preserved(
        self, tmp_path: Path
    ) -> None:
        """Upgrading a v0.9.2 database removes its legacy bcrypt admin and keeps recordings (B1-F2).

        A real v0.9.2 station (schema version 2) holds a seeded ``admin`` row with a
        bcrypt hash from ``AuthSeeder`` and recordings/detections with ``reviewed_by``
        unset.  Migration 0004 must remove non-Argon2id rows so the station enters setup
        mode instead of locking out its owner permanently, while leaving every other
        table untouched.
        """
        path = tmp_path / "v092_station.db"
        build(path, 2)
        connection = connect(path)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            # Simulate a real v0.9.2 station: detections have no reviewer yet,
            # weather_observations is empty, and users holds the AuthSeeder bcrypt admin row.
            connection.execute("DELETE FROM weather_observations")
            connection.execute("UPDATE detections SET reviewed_by = NULL")
            connection.execute("DELETE FROM users")
            connection.execute(
                "INSERT INTO users (id, username, password_hash, active, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, 1764547200000008, 1764547200000009)",
                (
                    "019ad5c0000070008000000000000099",
                    "admin",
                    "$2b$12$fakelegacybcrypthashvalue0000000000000000000000000000",
                ),
            )
            connection.commit()
            before = table_rows(connection)
        finally:
            connection.close()

        assert len(before["recordings"]) >= 2
        assert len(before["users"]) == 1

        result = step.run(path, lock_timeout_s=5)
        assert (result.before, result.after) == (2, SCHEMA_VERSION)

        connection = connect(path)
        try:
            after = table_rows(connection)
        finally:
            connection.close()

        # Legacy bcrypt admin is removed so setup_required becomes True; no locked-out user remains.
        assert after["users"] == []
        # Every table untouched by migrations 0003..0007 stays identical byte-for-byte.
        for table in (
            "microphone_profiles",
            "microphones",
            "modules",
            "analysis_models",
            "species",
            "detections",
            "detection_rollups",
            "uploads",
            "switches",
        ):
            assert after[table] == before[table], f"{table} changed during upgrade"
        # Recordings keeps every v2 column byte-for-byte and gains migration 0007's columns.
        assert [
            {col: row[col] for col in old}
            for row, old in zip(after["recordings"], before["recordings"], strict=True)
        ] == before["recordings"]
        assert "weather_observations" not in after
        for table in (
            "environment_sources",
            "environment_series",
            "environment_fetches",
            "environment_observations",
        ):
            assert after[table] == []
        assert await problems_at_head(path, expected_at_head(before, 2)) == []

    async def test_0004_preserves_argon2id_users_while_removing_legacy_hashes(
        self, tmp_path: Path
    ) -> None:
        """0004 deletes non-Argon2id users (bcrypt/plain) and preserves Argon2id rows."""
        path = tmp_path / "mixed_users.db"
        build(path, 3)
        clear_weather_observations(path)
        argon2_hash = (
            "$argon2id$v=19$m=65536,t=3,p=4$Zml4dHVyZS1zYWx0LW5vdC1yZWFs"
            "$Zml4dHVyZS1oYXNoLW5vdC1hLXBhc3N3b3Jk"
        )
        connection = connect(path)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                "INSERT INTO users (id, username, password_hash, active, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, 1764547200000010, 1764547200000011)",
                ("019ad5c00000700080000000000000aa", "kept-user", argon2_hash),
            )
            connection.execute(
                "INSERT INTO users (id, username, password_hash, active, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, 1764547200000012, 1764547200000013)",
                (
                    "019ad5c00000700080000000000000bb",
                    "legacy-bcrypt",
                    "$2b$12$fakelegacybcrypthashvalue0000000000000000000000000000",
                ),
            )
            connection.commit()
            before = table_rows(connection)
        finally:
            connection.close()

        result = step.run(path, lock_timeout_s=5)
        assert (result.before, result.after) == (3, SCHEMA_VERSION)

        connection = connect(path)
        try:
            after_users = table_rows(connection)["users"]
        finally:
            connection.close()

        assert [row["username"] for row in after_users] == ["kept-user"]
        assert after_users[0]["password_hash"] == argon2_hash
        assert await problems_at_head(path, expected_at_head(before, 3)) == []

    async def test_0005_removes_schema4_reseeded_legacy_admin_and_nulls_reviewed_by(
        self, tmp_path: Path
    ) -> None:
        """Upgrading schema 4 -> 5 removes re-seeded non-Argon2id rows and nulls reviewed_by."""
        path = tmp_path / "schema4_reseeded.db"
        build(path, 4)
        clear_weather_observations(path)
        legacy_admin_id = "019ad5c00000700080000000000000cc"
        legacy_argon2i_id = "019ad5c00000700080000000000000cd"
        connection = connect(path)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                "INSERT INTO users "
                "(id, username, password_hash, active, role, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, 'admin', 1764547200000020, 1764547200000021)",
                (
                    legacy_admin_id,
                    "admin",
                    "$2b$12$fakelegacybcrypthashvalue0000000000000000000000000000",
                ),
            )
            connection.execute(
                "INSERT INTO users "
                "(id, username, password_hash, active, role, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, 'admin', 1764547200000022, 1764547200000023)",
                (
                    legacy_argon2i_id,
                    "legacy-argon2i",
                    "$argon2i$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA",
                ),
            )
            connection.execute(
                "INSERT INTO sessions "
                "(id, token_hash, user_id, auth_method, created_at, last_used_at, expires_at) "
                "VALUES (?, ?, ?, 'password', 1764547200000024, 1764547200000025, "
                "1767139200000024)",
                (
                    "019ad5c00000700080000000000000c1",
                    "1" * 64,
                    legacy_admin_id,
                ),
            )
            connection.execute(
                "INSERT INTO api_tokens "
                "(id, name, token_hash, token_prefix, owner_type, user_id, role, scopes, "
                "created_at) "
                "VALUES (?, 'Legacy Admin Token', ?, 'sst_0001', 'user', ?, 'admin', '[\"read\"]', "
                "1764547200000026)",
                (
                    "019ad5c00000700080000000000000c2",
                    "2" * 64,
                    legacy_admin_id,
                ),
            )
            connection.execute(
                "UPDATE detections SET reviewed_by = ?",
                (legacy_admin_id,),
            )
            connection.commit()
            before = table_rows(connection)
        finally:
            connection.close()

        result = step.run(path, lock_timeout_s=5)
        assert (result.before, result.after) == (4, SCHEMA_VERSION)
        assert SCHEMA_VERSION >= 5
        assert list(tmp_path.glob("*.pre-migration*"))

        connection = connect(path)
        try:
            after = table_rows(connection)
        finally:
            connection.close()

        assert [row["username"] for row in after["users"]] == ["fixture-admin"]
        assert all(row["user_id"] != legacy_admin_id for row in after["sessions"])
        assert all(row["user_id"] != legacy_admin_id for row in after["api_tokens"])
        assert len(after["sessions"]) == 1
        assert len(after["api_tokens"]) == 2
        assert all(row["reviewed_by"] is None for row in after["detections"])
        assert after["trusted_devices"] == []
        assert await problems_at_head(path, expected_at_head(before, 4)) == []

    @pytest.mark.parametrize("version", [1, 2, 3, 4, 5])
    def test_0006_refuses_when_weather_observations_holds_a_row(
        self, tmp_path: Path, version: int, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """0006 refuses to drop weather_observations while it still holds data (ADR-0053, R3).

        Every frozen fixture up to v0005 puts one row into ``weather_observations``.
        A station where that table is unexpectedly non-empty must be inspected
        rather than silently emptied, so migration 0006 must abort with a message
        naming ``weather_observations`` and leave the database untouched.
        """
        path = tmp_path / "non_empty_weather.db"
        before = build(path, version)
        assert len(before["weather_observations"]) >= 1

        with pytest.raises(MigrationError, match="weather_observations is not empty"):
            step.run(path, lock_timeout_s=5)

        assert schema_version(path) == version
        connection = connect(path)
        try:
            assert table_rows(connection) == before
        finally:
            connection.close()

        capsys.readouterr()
        assert step.main(["--database", str(path), "--lock-timeout", "5"]) == step.EXIT_FAILED
        output = capsys.readouterr().out
        assert "weather_observations is not empty" in output
        assert schema_version(path) == version

    async def test_0007_migrates_v6_recordings_with_synced_and_unsynced_rows(
        self, tmp_path: Path
    ) -> None:
        """Migration 0007 upgrades v6 recordings and backfills run_id/sequence from raw_path."""
        path = tmp_path / "station_v6.db"
        build(path, 6)
        assert schema_version(path) == 6

        # Add canonical Recorder filenames (synced and unsynced) alongside v0006's legacy rows.
        connection = connect(path)
        try:
            mic_id = connection.execute("SELECT id FROM microphones LIMIT 1").fetchone()[0]
            canonical_unsynced_id = "01940000-0000-7000-8000-00000000c001"
            canonical_synced_id = "01940000-0000-7000-8000-00000000c002"
            connection.execute(
                """
                INSERT INTO recordings (
                    id, microphone_id, raw_path, started_at, duration_s,
                    sample_rate_hz, channels, raw_size_bytes, clock_synced
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    canonical_unsynced_id,
                    mic_id,
                    "mic-1/data/raw/2026-12-17T22-28-47Z_10s_145e560c_00000000_unsynced.flac",
                    1797546527114000,
                    10.0,
                    384000,
                    1,
                    123456,
                    0,
                ),
            )
            connection.execute(
                """
                INSERT INTO recordings (
                    id, microphone_id, raw_path, started_at, duration_s,
                    sample_rate_hz, channels, raw_size_bytes, clock_synced
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    canonical_synced_id,
                    mic_id,
                    "mic-1/data/raw/2026-12-17T22-32-04Z_10s_145e560c_00000003.flac",
                    1797546724990000,
                    10.0,
                    384000,
                    1,
                    123456,
                    1,
                ),
            )
            connection.commit()
            before = table_rows(connection)
        finally:
            connection.close()

        assert {row["clock_synced"] for row in before["recordings"]} == {0, 1}

        result = step.run(path, lock_timeout_s=5)
        assert (result.before, result.after) == (6, SCHEMA_VERSION)
        assert list(tmp_path.glob("*.pre-migration*"))

        connection = connect(path)
        try:
            after = table_rows(connection)
            by_id = {row["id"]: row for row in after["recordings"]}
            for old in before["recordings"]:
                migrated_row = by_id[old["id"]]
                assert migrated_row["started_at"] == old["started_at"]
                assert migrated_row["original_started_at"] is None
                assert migrated_row["time_quality"] == (
                    "synced" if old["clock_synced"] else "unsynced"
                )
            assert by_id[canonical_unsynced_id]["run_id"] == "145e560c"
            assert by_id[canonical_unsynced_id]["sequence"] == 0
            assert by_id[canonical_synced_id]["run_id"] == "145e560c"
            assert by_id[canonical_synced_id]["sequence"] == 3
            for old in before["recordings"]:
                if old["id"] not in {canonical_unsynced_id, canonical_synced_id}:
                    assert by_id[old["id"]]["run_id"] is None
                    assert by_id[old["id"]]["sequence"] is None
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(
                    "UPDATE recordings SET time_quality = 'bogus' WHERE id = ?",
                    (before["recordings"][0]["id"],),
                )
        finally:
            connection.close()

        assert await problems_at_head(path, expected_at_head(before, 6)) == []

    async def test_0008_migrates_birdnet_2_4_to_auto_and_preserves_other_fields(
        self, tmp_path: Path
    ) -> None:
        """0008 moves a stored birdnet-2.4 to auto and keeps every other field byte for byte."""
        path = tmp_path / "station_v7_v24.db"
        build(path, 7)
        assert schema_version(path) == 7

        stored_before = {
            "model": "birdnet-2.4",
            "min_confidence": 0.42,
            "clip_padding_s": 2.5,
            "overlap_s": 0.75,
            "sensitivity": 1.15,
            "thread_count": 3,
            "processing_order": "newest_first",
            "extra_str": "keep -- exact",
            "extra_nested": {"flag": True, "items": [1, 2.5, None]},
        }
        connection = connect(path)
        try:
            connection.execute(
                "UPDATE settings SET value = ? WHERE section = 'birdnet'",
                (json.dumps(stored_before),),
            )
            connection.commit()
            raw_before, rev_before = connection.execute(
                "SELECT value, revision FROM settings WHERE section = 'birdnet'"
            ).fetchone()
            other_sections_before = connection.execute(
                "SELECT section, value, revision FROM settings "
                "WHERE section != 'birdnet' ORDER BY section"
            ).fetchall()
        finally:
            connection.close()

        assert json.loads(raw_before)["model"] == "birdnet-2.4"

        result = step.run(path, lock_timeout_s=5)
        assert (result.before, result.after) == (7, SCHEMA_VERSION)

        connection = connect(path)
        try:
            raw_after, rev_after = connection.execute(
                "SELECT value, revision FROM settings WHERE section = 'birdnet'"
            ).fetchone()
            other_sections_after = connection.execute(
                "SELECT section, value, revision FROM settings "
                "WHERE section != 'birdnet' ORDER BY section"
            ).fetchall()
        finally:
            connection.close()

        parsed_after = json.loads(raw_after)
        assert parsed_after["model"] == "auto"
        assert {k: v for k, v in parsed_after.items() if k != "model"} == {
            k: v for k, v in stored_before.items() if k != "model"
        }
        assert rev_after == rev_before + 1
        assert other_sections_after == other_sections_before

        # Idempotent on a second migration run and on direct statement re-application.
        second = step.run(path, lock_timeout_s=5)
        assert (second.before, second.after, second.backup) == (
            SCHEMA_VERSION,
            SCHEMA_VERSION,
            None,
        )
        migration_0008 = migrations()[7]
        connection = connect(path)
        try:
            for statement in migration_0008.statements:
                connection.execute(statement)
            connection.commit()
            raw_reapply, rev_reapply = connection.execute(
                "SELECT value, revision FROM settings WHERE section = 'birdnet'"
            ).fetchone()
        finally:
            connection.close()
        assert raw_reapply == raw_after
        assert rev_reapply == rev_after

    @pytest.mark.parametrize(
        "stored_model",
        [
            "auto",
            "birdnet-plus-3.0-12k",
            "birdnet-plus-3.0-12k-fp16",
            "birdnet-plus-3.0-10k-bnl",
        ],
    )
    async def test_0008_leaves_auto_and_v3_builds_untouched(
        self, tmp_path: Path, stored_model: str
    ) -> None:
        """0008 leaves auto and every V3.0 build untouched, including revision and raw value."""
        path = tmp_path / f"station_v7_{stored_model}.db"
        build(path, 7)

        connection = connect(path)
        try:
            raw_cur = connection.execute(
                "SELECT value FROM settings WHERE section = 'birdnet'"
            ).fetchone()[0]
            payload = {**json.loads(raw_cur), "model": stored_model}
            connection.execute(
                "UPDATE settings SET value = ? WHERE section = 'birdnet'",
                (json.dumps(payload),),
            )
            connection.commit()
            before = table_rows(connection)
            raw_before, rev_before = connection.execute(
                "SELECT value, revision FROM settings WHERE section = 'birdnet'"
            ).fetchone()
        finally:
            connection.close()

        result = step.run(path, lock_timeout_s=5)
        assert (result.before, result.after) == (7, SCHEMA_VERSION)

        connection = connect(path)
        try:
            raw_after, rev_after = connection.execute(
                "SELECT value, revision FROM settings WHERE section = 'birdnet'"
            ).fetchone()
            assert raw_after == raw_before
            assert rev_after == rev_before
            assert table_rows(connection)["settings"] == before["settings"]
        finally:
            connection.close()

        assert await problems_at_head(path, expected_at_head(before, 7)) == []

    async def test_0008_succeeds_without_a_birdnet_settings_row(self, tmp_path: Path) -> None:
        """0008 migrates a v7 database with no birdnet row without inserting one."""
        path = tmp_path / "station_v7_no_birdnet.db"
        build(path, 7)

        connection = connect(path)
        try:
            connection.execute("DELETE FROM settings WHERE section = 'birdnet'")
            connection.commit()
            before = table_rows(connection)
        finally:
            connection.close()

        result = step.run(path, lock_timeout_s=5)
        assert (result.before, result.after) == (7, SCHEMA_VERSION)

        connection = connect(path)
        try:
            birdnet_rows = connection.execute(
                "SELECT section, value FROM settings WHERE section = 'birdnet'"
            ).fetchall()
            assert birdnet_rows == []
            assert table_rows(connection)["settings"] == before["settings"]
        finally:
            connection.close()

        assert await problems_at_head(path, expected_at_head(before, 7)) == []

    async def test_0009_migrates_birdnet_bats_and_human_preserving_every_other_field(
        self, tmp_path: Path
    ) -> None:
        """0009 moves Chiroptera mammals to bat and human species to sound_class, field by field."""
        assert SCHEMA_VERSION >= 9
        path = tmp_path / "station_v8_species_categories.db"
        build(path, 8)
        assert schema_version(path) == 8

        connection = connect(path)
        try:
            connection.execute(
                """
                INSERT INTO analysis_models (
                    id, analyzer, name, version, weights_sha256, license, label_set,
                    source_url, files, created_at
                ) VALUES (
                    'fixture-bats-1-0-12345678', 'bats', 'Fixture Bats', '1.0',
                    '1234567812345678123456781234567812345678123456781234567812345678',
                    'MIT', 'bsg-bat-1', 'https://example.invalid/bats', '[]', 1764547200000011
                )
                """
            )
            connection.executemany(
                """
                INSERT INTO species (
                    id, analyzer, label_set, label, scientific_name, common_names,
                    descriptions, description_sources, category, record_type, watched,
                    image_path, image_source, image_author, image_license, image_license_url,
                    conservation_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        "myotis-myotis",
                        "birdnet",
                        "birdnet-plus-3-0-global-12k",
                        "Myotis myotis_Greater Mouse-eared Bat",
                        "Myotis myotis",
                        '{"en": "Greater Mouse-eared Bat", "de": "Großes Mausohr"}',
                        '{"en": "A large vesper bat."}',
                        "{}",
                        "mammal",
                        "species",
                        1,
                        "species/myotis-myotis.jpg",
                        "https://example.invalid/myotis",
                        "Author A",
                        "CC BY 4.0",
                        "https://creativecommons.org/licenses/by/4.0/",
                        "LC",
                    ),
                    (
                        "nyctalus-noctula",
                        "birdnet",
                        "birdnet-plus-3-0-global-12k",
                        "Nyctalus noctula_Common Noctule",
                        "Nyctalus noctula",
                        '{"en": "Common Noctule", "de": "Großer Abendsegler"}',
                        "{}",
                        "{}",
                        "mammal",
                        "species",
                        0,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                    ),
                    (
                        "vulpes-vulpes",
                        "birdnet",
                        "birdnet-plus-3-0-global-12k",
                        "Vulpes vulpes_Red Fox",
                        "Vulpes vulpes",
                        '{"en": "Red Fox", "de": "Rotfuchs"}',
                        "{}",
                        "{}",
                        "mammal",
                        "species",
                        1,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                    ),
                    (
                        "vombatus-ursinus",
                        "birdnet",
                        "birdnet-plus-3-0-global-12k",
                        "Vombatus ursinus_Bare-nosed Wombat",
                        "Vombatus ursinus",
                        '{"en": "Bare-nosed Wombat"}',
                        "{}",
                        "{}",
                        "mammal",
                        "species",
                        0,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                    ),
                    (
                        "pipistrellus-pipistrellus",
                        "bats",
                        "bsg-bat-1",
                        "Pipistrellus pipistrellus",
                        "Pipistrellus pipistrellus",
                        '{"en": "Common Pipistrelle", "de": "Zwergfledermaus"}',
                        "{}",
                        "{}",
                        "bat",
                        "species",
                        1,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                    ),
                    (
                        "homo-sapiens",
                        "birdnet",
                        "birdnet-plus-3-0-global-12k",
                        "Homo sapiens_Human",
                        "Homo sapiens",
                        '{"en": "Human", "de": "Mensch"}',
                        "{}",
                        "{}",
                        "human",
                        "species",
                        0,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                    ),
                    (
                        "siren",
                        "birdnet",
                        "birdnet-plus-3-0-global-12k",
                        "Siren_Siren",
                        "Siren",
                        '{"en": "Siren", "de": "Sirene"}',
                        "{}",
                        "{}",
                        "environment",
                        "sound_class",
                        0,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                    ),
                    (
                        "legacy-noise",
                        "birdnet",
                        "fixture-labels-1",
                        "Legacy noise_Legacy noise",
                        "Legacy noise",
                        '{"en": "Legacy noise"}',
                        "{}",
                        "{}",
                        "other",
                        "sound_class",
                        0,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                    ),
                ],
            )
            connection.executemany(
                """
                INSERT INTO detections (
                    id, started_at, ended_at, recording_id, analyzer, model_id, confidence,
                    label, species_id, clip_path, details, review_state,
                    corrected_species_id, review_note, reviewed_at, reviewed_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        "019ad5c0000070008000000000000051",
                        1764590401000000,
                        1764590404000000,
                        "019ad5c0000070008000000000000003",
                        "birdnet",
                        "fixture-model-1-0-89abcdef",
                        0.78,
                        "Myotis myotis_Greater Mouse-eared Bat",
                        "myotis-myotis",
                        "clips/myotis.wav",
                        '{"min_confidence": 0.5}',
                        "confirmed",
                        None,
                        "Audible social call",
                        1764600001000000,
                        "019ad5c0000070008000000000000002",
                    ),
                    (
                        "019ad5c0000070008000000000000052",
                        1764590404000000,
                        1764590405000000,
                        "019ad5c0000070008000000000000003",
                        "bats",
                        "fixture-bats-1-0-12345678",
                        0.91,
                        "Pipistrellus pipistrellus",
                        "pipistrellus-pipistrellus",
                        "clips/pip.wav",
                        '{"min_confidence": 0.5}',
                        "unreviewed",
                        None,
                        None,
                        None,
                        None,
                    ),
                    (
                        "019ad5c0000070008000000000000053",
                        1764590406000000,
                        1764590409000000,
                        "019ad5c0000070008000000000000003",
                        "birdnet",
                        "fixture-model-1-0-89abcdef",
                        0.82,
                        "Homo sapiens_Human",
                        "homo-sapiens",
                        "clips/human.wav",
                        '{"min_confidence": 0.5}',
                        "unreviewed",
                        None,
                        None,
                        None,
                        None,
                    ),
                ],
            )
            connection.commit()
            before = table_rows(connection)
        finally:
            connection.close()

        result = step.run(path, lock_timeout_s=5)
        assert (result.before, result.after) == (8, SCHEMA_VERSION)

        connection = connect(path)
        try:
            after = table_rows(connection)
        finally:
            connection.close()

        # Every non-species table (including detections and reviews) is untouched byte for byte.
        for table in before:
            if table != "species":
                assert after[table] == before[table], table

        before_species = {row["id"]: row for row in before["species"]}
        after_species = {row["id"]: row for row in after["species"]}
        assert set(after_species) == set(before_species)

        for species_id_key, old_row in before_species.items():
            expected_row = dict(old_row)
            if species_id_key in {"myotis-myotis", "nyctalus-noctula"}:
                expected_row["category"] = "bat"
            elif species_id_key == "homo-sapiens":
                expected_row["record_type"] = "sound_class"
            assert after_species[species_id_key] == expected_row, species_id_key

        # Idempotent on second migration run and on direct statement re-application.
        second = step.run(path, lock_timeout_s=5)
        assert (second.before, second.after, second.backup) == (
            SCHEMA_VERSION,
            SCHEMA_VERSION,
            None,
        )
        migration_0009 = migrations()[8]
        connection = connect(path)
        try:
            for statement in migration_0009.statements:
                connection.execute(statement)
            connection.commit()
            assert table_rows(connection) == after
        finally:
            connection.close()

        assert await problems_at_head(path, after) == []

    async def test_0009_runs_on_empty_database(self, tmp_path: Path) -> None:
        """0009 succeeds cleanly on a brand-new database with an empty species table."""
        assert SCHEMA_VERSION >= 9
        path = tmp_path / "station_empty.db"
        result = step.run(path, lock_timeout_s=5)
        assert (result.before, result.after) == (0, SCHEMA_VERSION)
        assert schema_version(path) == SCHEMA_VERSION
        connection = connect(path)
        try:
            assert connection.execute("SELECT COUNT(*) FROM species").fetchone()[0] == 0
            assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        finally:
            connection.close()
