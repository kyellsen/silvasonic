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
