"""Create the station schema in a new database file (ADR-0037).

SQLite records the schema version in ``PRAGMA user_version``.  A file at
version 0 is new: the first connection to it applies ``schema.sql`` in one
``BEGIN IMMEDIATE`` transaction, so services that start at the same time
wait for each other instead of racing.

Every change to ``schema.sql`` raises ``SCHEMA_VERSION``.  Changing the
schema of an existing database needs a migration, which this module does
not provide (the tool is pending, ADR-0039).  A version this code does not
know stops the service; until the migration tool exists, the operator
deletes the database directory (``services/database/README.md``).
"""

import sqlite3
from functools import cache
from importlib.resources import files
from typing import Any

# Raised with every change to schema.sql.  1: the first schema (ADR-0033,
# ADR-0037).  2: adds detection_rollups (v0.9.0).  3: one recording per
# segment, raw_path and processed_path unique (v0.9.0).  4: analysis_models;
# detections and rollups name their model, species their label set (ADR-0046).
SCHEMA_VERSION = 4


class SchemaVersionError(RuntimeError):
    """The database file was created by another schema version."""


@cache
def schema_statements() -> tuple[str, ...]:
    """Return the statements of ``schema.sql``, without comments, in order."""
    sql = files("silvasonic.core.database").joinpath("schema.sql").read_text(encoding="utf-8")
    statements: list[str] = []
    buffer = ""
    for line in sql.splitlines():
        stripped = line.split("--", 1)[0].rstrip()
        if not stripped:
            continue
        buffer += stripped + "\n"
        if sqlite3.complete_statement(buffer):
            statements.append(buffer.strip())
            buffer = ""
    if buffer.strip():
        msg = f"schema.sql ends inside a statement: {buffer.strip()[:80]}"
        raise ValueError(msg)
    return tuple(statements)


def _user_version(cursor: Any) -> int:
    cursor.execute("PRAGMA user_version")
    row = cursor.fetchone()
    return int(row[0])


def ensure_schema(dbapi_connection: Any) -> None:
    """Apply the schema if the database is new; refuse an unknown version.

    Args:
        dbapi_connection: A DBAPI connection in autocommit mode
            (``isolation_level = None``), as the engine's connect hook has it.

    Raises:
        SchemaVersionError: If the file holds a schema version other than
            ``SCHEMA_VERSION``.
    """
    cursor = dbapi_connection.cursor()
    try:
        version = _user_version(cursor)
        if version == 0:
            cursor.execute("BEGIN IMMEDIATE")
            try:
                # Another service may have created the schema while we waited.
                if _user_version(cursor) == 0:
                    for statement in schema_statements():
                        cursor.execute(statement)
                    cursor.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                cursor.execute("COMMIT")
            except BaseException:
                cursor.execute("ROLLBACK")
                raise
            version = _user_version(cursor)
        if version != SCHEMA_VERSION:
            msg = (
                f"database schema version {version}, this code expects {SCHEMA_VERSION}. "
                "There is no migration tool yet (ADR-0039): stop the stack and delete "
                "the database directory, then start again; the recordings stay on "
                "disk, detections and upload history are lost "
                "(services/database/README.md, Schema Management)"
            )
            raise SchemaVersionError(msg)
    finally:
        cursor.close()
