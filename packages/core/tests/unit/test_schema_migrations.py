"""Unit tests for reading the migration files (ADR-0039).

What a file may hold and how it is cut into statements.  Applying files to a
database is tested in ``tests/integration/test_schema_migrations.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from silvasonic.core.database.schema import (
    MIGRATE_COMMAND,
    SCHEMA_VERSION,
    MigrationError,
    SchemaVersionError,
    check_statement,
    load_migrations,
    migrations,
    split_statements,
)
from silvasonic.core.schemas.species import CHIROPTERA_GENERA

# SHA-256 of every migration file that was released.  A released file is
# never edited: a change is a new file with the next number, and a new line
# here (services/database/README.md, Schema Management).  0001 is frozen
# since 0002 was added.
RELEASED_SHA256 = {
    1: "9ac07054fcbb3b81ce510efc40473c13438512456c1d21409cd15c59fcb49f77",
    2: "cf1c0ffc828f9a34b025a7bf827eafd355d26e7e1ac205eec728ec08222a442d",
    3: "c69b0d28b70e06dc0c93627c60a90c94f87a5c12db4729fd868d1a7a11f4a097",
    4: "ca36366287cb53a65ff543d75ea30d5a49947e0c8f8aece2cbebdc0fba7d62ee",
    5: "6e8aee2040352a1d95a1b9af01aa9d2ec90ad6cd24fe832545b376526a28bbf7",
    6: "e9efb5407dd2b3807d087c2b0a8dab174cd84bd8a61b9d75d9b3bd5e9754ee01",
    7: "971386a7d3506e541ba87604315983ddaf022d02423a5919a46117434e923671",
    8: "552b7759834e4ce4c8f5b253f2cd3e6999304fb96dba05f2d503af74899f8cef",
    9: "c79d5fd242d97ec9685c14c336ba448dadffa653110612bf4acd8ece932b9cbe",
}


def _write(directory: Path, name: str, sql: str = "CREATE TABLE t (x INTEGER) STRICT;\n") -> None:
    (directory / name).write_text(sql, encoding="utf-8")


@pytest.mark.unit
class TestSplitStatements:
    """A file is cut where SQLite says a statement ends, nowhere else."""

    def test_one_statement_per_semicolon(self) -> None:
        """Statements come back in order, each whole."""
        sql = "CREATE TABLE a (x INTEGER);\nCREATE INDEX ix_a ON a (x);\n"
        assert split_statements(sql) == (
            "CREATE TABLE a (x INTEGER);",
            "CREATE INDEX ix_a ON a (x);",
        )

    def test_double_dash_in_a_string_literal_is_data(self) -> None:
        """``--`` inside quotes does not start a comment: the row keeps its text."""
        sql = "UPDATE settings SET value = 'a -- b' WHERE section = 'x';\n"
        assert split_statements(sql) == (sql.strip(),)

    def test_semicolon_in_a_string_literal_does_not_end_the_statement(self) -> None:
        """A ``;`` inside quotes belongs to the value."""
        sql = "INSERT INTO t (x) VALUES ('first; second');\nDELETE FROM t;\n"
        assert split_statements(sql) == (
            "INSERT INTO t (x) VALUES ('first; second');",
            "DELETE FROM t;",
        )

    def test_trigger_body_stays_whole(self) -> None:
        """The statements between BEGIN and END are part of the trigger."""
        trigger = (
            "CREATE TRIGGER bump AFTER UPDATE ON t\n"
            "BEGIN\n"
            "    UPDATE t SET x = x + 1;\n"
            "    DELETE FROM u;\n"
            "END;"
        )
        assert split_statements(trigger + "\nDROP TABLE u;\n") == (trigger, "DROP TABLE u;")

    def test_comments_between_statements_are_kept_with_the_next(self) -> None:
        """A comment in front of a statement travels with it; SQLite ignores it."""
        sql = "-- why\nCREATE TABLE a (x INTEGER);\n/* and\n   why */\nDROP TABLE a;\n"
        first, second = split_statements(sql)
        assert first == "-- why\nCREATE TABLE a (x INTEGER);"
        assert second.endswith("DROP TABLE a;")

    def test_trailing_comment_is_no_statement(self) -> None:
        """Comments after the last statement do not count as an unfinished one."""
        sql = "DROP TABLE a;\n-- the end\n/* really */\n"
        assert split_statements(sql) == ("DROP TABLE a;",)

    def test_empty_file_has_no_statements(self) -> None:
        """Whitespace and comments alone are an empty file."""
        assert split_statements("\n-- nothing yet\n") == ()

    def test_text_that_ends_inside_a_statement_is_refused(self) -> None:
        """A missing ``;`` must not drop the statement silently."""
        with pytest.raises(MigrationError, match="ends inside a statement"):
            split_statements("DROP TABLE a;\nCREATE TABLE b (x INTEGER)\n", source="0002_x.sql")

    def test_unterminated_block_comment_is_refused(self) -> None:
        """An open ``/*`` swallows the rest of the file: that is an error, not a comment."""
        with pytest.raises(MigrationError, match="ends inside a statement"):
            split_statements("DROP TABLE a;\n/* forgot to close\nDROP TABLE b;\n")


@pytest.mark.unit
class TestCheckStatement:
    """A migration file holds schema and data statements, nothing else."""

    @pytest.mark.parametrize(
        "statement",
        [
            "CREATE TABLE t (x INTEGER) STRICT;",
            "create index ix_t on t (x);",
            "DROP TABLE t;",
            "INSERT INTO t (x) SELECT x FROM u;",
            "UPDATE t SET x = 1;",
            "DELETE FROM t;",
            "REPLACE INTO t (x) VALUES (1);",
            "WITH old AS (SELECT x FROM t) INSERT INTO u SELECT x FROM old;",
            "-- a comment first\n/* and another */\nDROP TABLE t;",
            "INSERT/* no space */INTO t (x) VALUES (1);",
            "ALTER TABLE new_settings RENAME TO settings;",
            "ALTER TABLE t RENAME COLUMN a TO b;",
            "ALTER TABLE t ADD COLUMN c TEXT;",
            "alter table t\n    drop column c;",
        ],
    )
    def test_accepted(self, statement: str) -> None:
        """Statements that define or change the schema and its rows pass."""
        check_statement(statement)

    @pytest.mark.parametrize(
        "statement",
        [
            "COMMIT;",
            "BEGIN IMMEDIATE;",
            "END;",
            "ROLLBACK;",
            "SAVEPOINT s;",
            "RELEASE s;",
            "PRAGMA foreign_keys = ON;",
            "PRAGMA user_version = 7;",
            "VACUUM;",
            "ATTACH DATABASE 'other.db' AS other;",
            "DETACH DATABASE other;",
            "SELECT 1;",
            "-- hidden behind a comment\nCOMMIT;",
            "COMMIT TRANSACTION;",
            "VACUUM INTO 'copy.db';",
            "ANALYZE t;",
            "REINDEX t;",
            "EXPLAIN DROP TABLE t;",
            "VALUES (1);",
            ";",
        ],
    )
    def test_refused(self, statement: str) -> None:
        """Transaction control, pragmas and the rest would break the one transaction."""
        with pytest.raises(MigrationError, match="holds only"):
            check_statement(statement, source="0002_x.sql")

    @pytest.mark.parametrize(
        "statement",
        [
            "ALTER TABLE t ALTER COLUMN c SET NOT NULL;",
            "ALTER TABLE t ADD CONSTRAINT t_c_positive CHECK (c > 0);",
            "ALTER TABLE t DROP CONSTRAINT t_c_positive;",
            "ALTER TABLE t RENAME a TO b;",
            "ALTER TABLE t ADD c TEXT;",
        ],
    )
    def test_alter_table_forms_the_images_lack_are_refused(self, statement: str) -> None:
        """Only the four forms SQLite 3.40 has; the short forms are spelled out."""
        with pytest.raises(MigrationError, match="rebuild the table"):
            check_statement(statement, source="0002_x.sql")

    def test_a_file_with_a_refused_statement_is_refused_when_split(self) -> None:
        """The check runs while the file is read, before anything is applied."""
        with pytest.raises(MigrationError, match=r"0002_x\.sql"):
            split_statements("CREATE TABLE t (x INTEGER);\nCOMMIT;\n", source="0002_x.sql")


@pytest.mark.unit
class TestLoadMigrations:
    """Files are numbered 1, 2, 3 … and named ``NNNN_<name>.sql``."""

    def test_files_come_back_in_order(self, tmp_path: Path) -> None:
        """The number decides the order, not the directory listing."""
        _write(tmp_path, "0002_second.sql", "DROP TABLE t;\n")
        _write(tmp_path, "0001_first.sql")
        loaded = load_migrations(tmp_path)
        assert [(m.number, m.name, m.filename) for m in loaded] == [
            (1, "first", "0001_first.sql"),
            (2, "second", "0002_second.sql"),
        ]
        assert loaded[1].statements == ("DROP TABLE t;",)

    def test_other_files_are_ignored(self, tmp_path: Path) -> None:
        """Only ``.sql`` files are migrations."""
        _write(tmp_path, "0001_first.sql")
        _write(tmp_path, "README.md", "notes")
        _write(tmp_path, "__init__.py", "")
        assert [m.number for m in load_migrations(tmp_path)] == [1]

    def test_a_gap_is_refused(self, tmp_path: Path) -> None:
        """A missing number would leave a version no file stands for."""
        _write(tmp_path, "0001_first.sql")
        _write(tmp_path, "0003_third.sql")
        with pytest.raises(MigrationError, match="without a gap"):
            load_migrations(tmp_path)

    def test_a_number_used_twice_is_refused(self, tmp_path: Path) -> None:
        """Two branches that both took the next number must not both apply."""
        _write(tmp_path, "0001_first.sql")
        _write(tmp_path, "0002_one.sql")
        _write(tmp_path, "0002_other.sql")
        with pytest.raises(MigrationError, match="without a gap"):
            load_migrations(tmp_path)

    def test_numbers_start_at_one(self, tmp_path: Path) -> None:
        """Version 0 is the empty file; the first migration is 0001."""
        _write(tmp_path, "0000_zero.sql")
        with pytest.raises(MigrationError, match="without a gap"):
            load_migrations(tmp_path)

    @pytest.mark.parametrize(
        "name", ["1_short.sql", "0001-dash.sql", "0001_Upper.sql", "0001_.sql", "first.sql"]
    )
    def test_a_badly_named_file_is_refused(self, tmp_path: Path, name: str) -> None:
        """A file that would be skipped silently is an error instead."""
        _write(tmp_path, name)
        with pytest.raises(MigrationError, match="not named"):
            load_migrations(tmp_path)

    def test_a_file_with_a_refused_statement_is_refused_at_load(self, tmp_path: Path) -> None:
        """Every file is read when the list is, not in the middle of a run."""
        _write(tmp_path, "0001_first.sql")
        _write(tmp_path, "0002_second.sql", "DROP TABLE t;\nPRAGMA foreign_keys = OFF;\n")
        with pytest.raises(MigrationError, match=r"0002_second\.sql"):
            load_migrations(tmp_path)

    def test_checksum_follows_the_bytes(self, tmp_path: Path) -> None:
        """A changed comment is a changed file."""
        _write(tmp_path, "0001_first.sql", "CREATE TABLE t (x INTEGER);\n")
        before = load_migrations(tmp_path)[0].sha256
        _write(tmp_path, "0001_first.sql", "CREATE TABLE t (x INTEGER); -- edited\n")
        assert load_migrations(tmp_path)[0].sha256 != before


@pytest.mark.unit
class TestShippedMigrations:
    """The files this code ships."""

    def test_schema_version_is_the_number_of_files(self) -> None:
        """A database at version N has had the files 1 to N applied."""
        shipped = migrations()
        assert [m.number for m in shipped] == list(range(1, len(shipped) + 1))
        assert len(shipped) == SCHEMA_VERSION
        assert shipped[0].filename == "0001_baseline.sql"

    def test_every_file_is_pinned(self) -> None:
        """A new migration gets its line in ``RELEASED_SHA256`` with the release."""
        assert sorted(RELEASED_SHA256) == [m.number for m in migrations()]

    @pytest.mark.parametrize("number", sorted(RELEASED_SHA256))
    def test_released_file_is_unchanged(self, number: int) -> None:
        """Editing a released file would leave stations with another schema than new ones."""
        migration = migrations()[number - 1]
        assert migration.sha256 == RELEASED_SHA256[number], (
            f"{migration.filename} was edited. A released migration is never changed: "
            "write a new file with the next number."
        )

    def test_migration_0009_bat_genera_match_taxonomy(self) -> None:
        """Migration 0009's SQL genus list matches ``CHIROPTERA_GENERA`` verbatim."""
        shipped = migrations()
        assert len(shipped) >= 9
        migration_0009 = shipped[8]
        bat_update = migration_0009.statements[0]
        match = re.search(r"IN\s*\(([^)]+)\)", bat_update, flags=re.IGNORECASE | re.DOTALL)
        assert match is not None, bat_update
        sql_genera = frozenset(re.findall(r"'([^']+)'", match.group(1)))
        assert sql_genera == CHIROPTERA_GENERA


@pytest.mark.unit
class TestRefusalMessage:
    """A refused version says which way it differs and what resolves it."""

    def test_older_database_names_the_migration_step(self) -> None:
        """An older file is waiting for the step that did not run."""
        error = SchemaVersionError(found=1, expected=2)
        assert (error.found, error.expected) == (1, 2)
        assert "older" in str(error)
        assert MIGRATE_COMMAND in str(error)
        assert "services/database/README.md" in str(error)

    def test_newer_database_names_release_backup_and_the_one_time_delete(self) -> None:
        """A newer file needs the newer images, the backup, or (before v0.9.0) a delete."""
        message = str(SchemaVersionError(found=3, expected=2))
        assert "newer" in message
        assert "backup" in message
        assert "deleted" in message
        assert MIGRATE_COMMAND not in message
