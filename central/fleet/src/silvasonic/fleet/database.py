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

The files are read and applied by the runner of ADR-0039 in
``silvasonic.core.database.schema``, the same as the station's; this module
hands it the files of this package, the fleet's own refusal and its own
``PRAGMA application_id``, so that neither a station nor the fleet server
opens the other's file.
"""

import json
from collections.abc import Sequence
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Any

import structlog
from silvasonic.core.database import migrate as core_migrate
from silvasonic.core.database import schema
from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

logger = structlog.get_logger()

BUSY_TIMEOUT_MS = 5_000

#: ``PRAGMA application_id`` of a fleet database: "SVFL" in ASCII.  Building
#: version 1 sets it; a file with another value is neither migrated nor opened.
FLEET_APPLICATION_ID = 0x5356464C


def refusal(found: int, expected: int) -> str:
    """Say why a fleet database at version ``found`` is refused, and what resolves it."""
    return (
        f"fleet database schema version {found} is newer than this server, "
        f"which knows {expected}: start the release that wrote it, or "
        "restore the backup taken before the update"
    )


@cache
def migrations() -> tuple[schema.Migration, ...]:
    """The migrations this server ships, in order."""
    return schema.load_migrations(files("silvasonic.fleet").joinpath("migrations"))


def _database_file(cursor: Any) -> Path | None:
    """Path of the ``main`` SQLite file on ``cursor``, or ``None`` for in-memory databases."""
    cursor.execute("PRAGMA database_list")
    for _seq, name, filename in cursor.fetchall():
        if name == "main" and filename:
            return Path(str(filename))
    return None


def ensure_schema(
    dbapi_connection: Any, available: tuple[schema.Migration, ...] | None = None
) -> None:
    """Apply the migrations the database lacks, in one transaction.

    A file that is current takes no lock: every new connection passes here,
    the read-only ones included, and none of them may wait for a writer.
    Its identity is checked all the same.  Before applying pending migrations
    to an existing file, a dated backup is written beside it via
    :func:`silvasonic.core.database.migrate.write_backup`.

    Args:
        dbapi_connection: A DBAPI connection in autocommit mode with foreign
            keys off, as :func:`create_fleet_engine` hands it over.
        available: The migrations to bring the database to; those this
            server ships if omitted.

    Raises:
        ForeignDatabaseError: If the file holds a schema without the
            fleet's ``application_id``: a station's file, or another program's.
        SchemaVersionError: If the file is at a version above the newest
            migration: a newer server wrote it.
        MigrationError: If a file fails; nothing was changed.
    """
    shipped = migrations() if available is None else available
    cursor = dbapi_connection.cursor()
    try:
        version = schema.user_version(cursor)
        if version == len(shipped):
            schema.check_identity(
                version,
                schema.application_id(cursor),
                head=len(shipped),
                expected_id=FLEET_APPLICATION_ID,
            )
            return
        db_path = _database_file(cursor)
    finally:
        cursor.close()

    def back_up(current_version: int, pending: Sequence[schema.Migration]) -> None:
        if db_path is None:
            return
        core_migrate.check_free_space(db_path)
        backup = core_migrate.write_backup(db_path, timeout_s=BUSY_TIMEOUT_MS / 1000)
        logger.info(
            "fleet.migration_backup_written",
            backup=str(backup),
            version=current_version,
            pending=[migration.filename for migration in pending],
        )

    schema.migrate(
        dbapi_connection,
        shipped,
        before_apply=back_up,
        refusal=refusal,
        identity=FLEET_APPLICATION_ID,
    )


def _configure_connection(dbapi_connection: Any, _connection_record: Any) -> None:
    """Set the pragmas on a new connection and bring the schema up to date."""
    # The driver must not start transactions itself; the begin hook does.
    dbapi_connection.isolation_level = None
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        schema.enable_wal(cursor, timeout_s=BUSY_TIMEOUT_MS / 1000)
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


def _compact_json(value: Any) -> str:
    """Serialise JSON columns compactly and ASCII-escaped, matching alert intake bounds."""
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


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
        json_serializer=_compact_json,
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
