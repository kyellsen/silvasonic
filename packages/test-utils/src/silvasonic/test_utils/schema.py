"""Helpers for tests of the schema migrations (ADR-0039).

The shipped files end at the newest version, so a test that needs something
to apply writes the files of a later release itself: :func:`next_release`.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from silvasonic.core.database.schema import Migration, migrations

#: A migration as a later release would ship it, in the shape ADR-0039 §2
#: gives a rebuild: ``modules`` gets a column, and the ``birdnet`` settings
#: row gets the default of a new field.  The default of the column holds a
#: ``--``, which a splitter that cuts comments by hand would break.
REBUILD_MODULES = """\
-- Rebuild modules with a note.
CREATE TABLE new_modules (
    id TEXT NOT NULL PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1
        CONSTRAINT modules_enabled_bool CHECK (enabled IN (0, 1)),
    note TEXT NOT NULL DEFAULT 'none -- yet',
    updated_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER))
) STRICT;
INSERT INTO new_modules (id, enabled, updated_at)
    SELECT id, enabled, updated_at FROM modules;
DROP TABLE modules;
ALTER TABLE new_modules RENAME TO modules;
CREATE TRIGGER modules_switch_first AFTER INSERT ON modules
-- A module's first state starts its history
BEGIN
    INSERT INTO switches (subject, subject_id, enabled) VALUES ('module', NEW.id, NEW.enabled);
END;
CREATE TRIGGER modules_switch_changed AFTER UPDATE OF enabled ON modules
FOR EACH ROW WHEN OLD.enabled IS NOT NEW.enabled
BEGIN
    INSERT INTO switches (subject, subject_id, enabled) VALUES ('module', NEW.id, NEW.enabled);
END;

UPDATE settings SET value = json_set(value, '$.volume', 7)
WHERE section = 'birdnet' AND json_type(value, '$.volume') IS NULL;
"""

#: A further migration that works: an index.
INDEX_MODULES = "CREATE INDEX ix_modules_updated_at ON modules (updated_at);\n"

#: A migration whose second statement fails.
FAILING = """\
CREATE TABLE half_done (x INTEGER) STRICT;
INSERT INTO no_such_table (x) VALUES (1);
"""


_CREATE = re.compile(
    r"^CREATE\s+(?:UNIQUE\s+)?(?P<kind>TABLE|INDEX|TRIGGER|VIEW)\s+(?P<name>\w+)"
    r"(?:.*?\bON\s+(?P<on>\w+))?",
    re.IGNORECASE | re.DOTALL,
)


def _baseline_objects() -> list[tuple[str, str, str | None, str]]:
    """``(kind, name, table it is on, statement)`` for every CREATE of the baseline."""
    objects = []
    for statement in migrations()[0].statements:
        match = _CREATE.match(re.sub(r"--[^\n]*", "", statement).strip())
        if match:
            kind = match["kind"].upper()
            on = match["on"] if kind in {"INDEX", "TRIGGER"} else None
            objects.append((kind, match["name"], on, statement))
    return objects


def rebuild(table: str) -> str:
    """A migration that rebuilds ``table`` unchanged, as ADR-0039 §2 shapes one.

    Taken from the baseline's own statements: every view and every trigger
    of another table whose text names ``table`` is dropped first and created
    again last, the table's indexes and triggers are created again after the
    rename.  Nothing may be lost or added on the way.
    """
    objects = _baseline_objects()
    [create] = [s for kind, name, _, s in objects if kind == "TABLE" and name == table]
    own = [s for kind, _, on, s in objects if on == table]
    # A view on a view of the table depends on it too: collect until nothing is added.
    named = {table}
    dependents: list[tuple[str, str, str]] = []
    while True:
        found = [
            (kind, name, s)
            for kind, name, on, s in objects
            if kind in {"VIEW", "TRIGGER"}
            and on != table
            and name not in {d[1] for d in dependents}
            and any(re.search(rf"\b{n}\b", s.split("\n", 1)[1]) for n in named)
        ]
        if not found:
            break
        dependents += found
        named |= {name for kind, name, _ in found if kind == "VIEW"}
    dependents.sort(key=lambda d: [o[1] for o in objects].index(d[1]))
    renamed = re.sub(rf"CREATE TABLE {table} \(", f"CREATE TABLE new_{table} (", create, count=1)
    return "\n".join(
        [
            *(f"DROP {kind} {name};" for kind, name, _ in reversed(dependents)),
            f"{renamed}",
            f"INSERT INTO new_{table} SELECT * FROM {table};",
            f"DROP TABLE {table};",
            f"ALTER TABLE new_{table} RENAME TO {table};",
            *own,
            *(s for _, _, s in dependents),
            "",
        ]
    )


def next_release(*sql: str) -> tuple[Migration, ...]:
    """The shipped files, followed by one more file per text in ``sql``."""
    shipped = migrations()
    return (
        *shipped,
        *(
            Migration(number=len(shipped) + offset, name=f"synthetic_{offset}", sql=text)
            for offset, text in enumerate(sql, start=1)
        ),
    )


def connect(path: Path | str) -> sqlite3.Connection:
    """A connection as the runner wants it: autocommit, foreign keys off."""
    return sqlite3.connect(path, isolation_level=None)


def schema_version(path: Path | str) -> int:
    """``PRAGMA user_version`` of the file."""
    connection = connect(path)
    try:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])
    finally:
        connection.close()


def normalise_sql(sql: str) -> str:
    """A stored statement without what a rename changes: quotes and layout."""
    return re.sub(r"\s+", " ", sql.replace('"', "")).strip()


def schema_objects(connection: sqlite3.Connection) -> dict[str, str]:
    """Every table, index, trigger and view by name, with its normalised SQL."""
    rows = connection.execute(
        "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {str(name): normalise_sql(str(sql)) for name, sql in rows}


def table_names(connection: sqlite3.Connection) -> list[str]:
    """The tables of the schema, sorted."""
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name"
    ).fetchall()
    return [str(name) for (name,) in rows]


def table_rows(connection: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    """Every row of every table as stored, each table sorted by its columns."""
    dump: dict[str, list[dict[str, Any]]] = {}
    for table in table_names(connection):
        cursor = connection.execute(f"SELECT * FROM {table}")
        columns = [description[0] for description in cursor.description]
        rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
        dump[table] = sorted(rows, key=lambda row: [repr(value) for value in row.values()])
    return dump
