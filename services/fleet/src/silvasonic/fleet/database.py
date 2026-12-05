"""The fleet server's database: one SQLite file of its own (ADR-0047 §2.5).

The fleet server never opens a station's database, and no station opens this
one.  The file is configured as the station database is (ADR-0037): WAL,
``synchronous = NORMAL``, foreign keys on, a busy timeout, and every write
transaction starts with ``BEGIN IMMEDIATE``.  The requests that only read
use a second engine (``read_only=True``): its transactions are snapshots
that take no lock, and its connections refuse writes.

The schema is what the numbered SQL files in ``migrations/`` produce
(ADR-0039): ``PRAGMA user_version`` counts the files applied.  The first
connection applies the pending files in one transaction, all of them or
none.  Unlike a station, whose database several services share, this file
has one owner, so the server migrates it itself when it starts.

**Interim.**  The runner of ADR-0039 is being built in
``silvasonic.core.database``.  The loop below is the part of it this server
needs; once the runner is released, this module hands it the files of this
package and keeps only the engine.
"""

import re
import sqlite3
import time
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

BUSY_TIMEOUT_MS = 5_000

MIGRATION_FILE = re.compile(r"^(?P<number>\d{4})_(?P<name>[a-z0-9]+(?:_[a-z0-9]+)*)\.sql$")


class SchemaVersionError(RuntimeError):
    """The database file was written by a newer version of the server."""


class MigrationError(RuntimeError):
    """A migration file could not be read; nothing was changed."""


def split_statements(sql: str, *, source: str = "sql") -> tuple[str, ...]:
    """Split a migration file into its statements.

    The end of a statement is what ``sqlite3.complete_statement`` says it
    is, so a ``;`` inside a string literal and the body of a trigger stay
    whole.  Each statement ends on a line of its own.

    Raises:
        MigrationError: If the text ends inside a statement.
    """
    statements: list[str] = []
    buffer = ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer.strip())
            buffer = ""
    rest = "\n".join(
        line for line in buffer.splitlines() if line.strip() and not line.lstrip().startswith("--")
    )
    if rest:
        msg = f"{source} ends inside a statement: {rest[:80]!r}"
        raise MigrationError(msg)
    return tuple(statements)


def load_migrations(directory: Any) -> tuple[tuple[str, ...], ...]:
    """Read the files ``NNNN_<name>.sql`` of ``directory``; entry N-1 holds file N.

    Raises:
        MigrationError: If a ``.sql`` file is named otherwise, or the numbers
            are not 1, 2, 3, … without a gap.
    """
    found: dict[int, tuple[str, ...]] = {}
    for entry in directory.iterdir():
        if not entry.name.endswith(".sql"):
            continue
        match = MIGRATION_FILE.match(entry.name)
        if match is None or int(match["number"]) in found:
            msg = f"migration file {entry.name!r} is not a unique NNNN_<name>.sql"
            raise MigrationError(msg)
        found[int(match["number"])] = split_statements(
            entry.read_text(encoding="utf-8"), source=entry.name
        )
    if sorted(found) != list(range(1, len(found) + 1)):
        msg = f"migration files must be numbered 1 to {len(found)}, found {sorted(found)}"
        raise MigrationError(msg)
    return tuple(found[number] for number in sorted(found))


@cache
def migrations() -> tuple[tuple[str, ...], ...]:
    """The migrations this server ships, in order."""
    return load_migrations(files("silvasonic.fleet").joinpath("migrations"))


def _user_version(cursor: Any) -> int:
    cursor.execute("PRAGMA user_version")
    return int(cursor.fetchone()[0])


def ensure_schema(
    dbapi_connection: Any, pending_from: tuple[tuple[str, ...], ...] | None = None
) -> None:
    """Apply the migrations the database lacks, in one transaction.

    Args:
        dbapi_connection: A DBAPI connection in autocommit mode with foreign
            keys off, as :func:`create_fleet_engine` hands it over.
        pending_from: The migrations to bring the database to; those this
            server ships if omitted.

    Raises:
        SchemaVersionError: If the file is at a version above the newest
            migration: a newer server wrote it.
    """
    shipped = migrations() if pending_from is None else pending_from
    cursor = dbapi_connection.cursor()
    try:
        version = _user_version(cursor)
        if version < len(shipped):
            cursor.execute("BEGIN IMMEDIATE")
            try:
                # Another process may have migrated while this one waited.
                version = _user_version(cursor)
                for number in range(version + 1, len(shipped) + 1):
                    for statement in shipped[number - 1]:
                        cursor.execute(statement)
                    cursor.execute(f"PRAGMA user_version = {number}")
                cursor.execute("COMMIT")
            except BaseException:
                cursor.execute("ROLLBACK")
                raise
            version = _user_version(cursor)
        if version > len(shipped):
            msg = (
                f"fleet database schema version {version} is newer than this server, "
                f"which knows {len(shipped)}: start the release that wrote it, or "
                "restore the backup taken before the update"
            )
            raise SchemaVersionError(msg)
    finally:
        cursor.close()


def _enable_wal(cursor: Any) -> None:
    """Switch the file to WAL mode, waiting out a concurrent switch.

    The switch needs an exclusive lock and does not wait for one, so the two
    engines of the server, opening a new file together, would fail with
    "database is locked".
    """
    deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
    while True:
        cursor.execute("PRAGMA journal_mode")
        if str(cursor.fetchone()[0]).lower() == "wal":
            return
        try:
            cursor.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() > deadline:
                raise
            time.sleep(0.05)  # only on the very first start


def _configure_connection(dbapi_connection: Any, _connection_record: Any) -> None:
    """Set the pragmas on a new connection and bring the schema up to date."""
    # The driver must not start transactions itself; the begin hook does.
    dbapi_connection.isolation_level = None
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        _enable_wal(cursor)
        cursor.execute("PRAGMA synchronous = NORMAL")
    finally:
        cursor.close()
    # Migrations run with foreign keys off (ADR-0039); they go on afterwards.
    ensure_schema(dbapi_connection)
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys = ON")
    finally:
        cursor.close()


def _configure_read_only_connection(dbapi_connection: Any, connection_record: Any) -> None:
    """Configure a connection as every other, then refuse writes on it."""
    _configure_connection(dbapi_connection, connection_record)
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA query_only = ON")
    finally:
        cursor.close()


def _begin_write(connection: Connection) -> None:
    """Start a transaction with the write lock, so it cannot fail half-way."""
    connection.exec_driver_sql("BEGIN IMMEDIATE")


def _begin_read(connection: Connection) -> None:
    """Start a read transaction: a snapshot, no lock (WAL)."""
    connection.exec_driver_sql("BEGIN")


def create_fleet_engine(
    path: Path | str, *, read_only: bool = False, echo: bool = False
) -> AsyncEngine:
    """Create an engine for the fleet database file at ``path``.

    The parent directory must exist; the file is created, and its schema
    built, on first connect.

    Args:
        path: The database file.
        read_only: Read snapshots without a lock and refuse writes.
        echo: Log every statement.
    """
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{path}",
        echo=echo,
        connect_args={"timeout": BUSY_TIMEOUT_MS / 1000},
    )
    sync_engine = engine.sync_engine
    if read_only:
        event.listen(sync_engine, "connect", _configure_read_only_connection)
        event.listen(sync_engine, "begin", _begin_read)
    else:
        event.listen(sync_engine, "connect", _configure_connection)
        event.listen(sync_engine, "begin", _begin_write)
    return engine
