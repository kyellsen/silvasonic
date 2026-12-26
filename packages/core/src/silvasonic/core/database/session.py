"""Database engine and sessions for the station database (SQLite, ADR-0037).

This module is the only place that opens database connections.  Every
connection is configured identically:

*   ``journal_mode = WAL``: readers never block the writer, nor it them.
*   ``synchronous = NORMAL``: a power loss can drop the last commits, never
    corrupt the file.
*   ``foreign_keys = ON``: SQLite enforces references only when asked.
    It is switched on after the schema check: a new database is built with
    foreign keys off, as a migration runs (ADR-0039).
*   ``busy_timeout``: a writer waits for the lock instead of failing at once.

Every transaction starts with ``BEGIN IMMEDIATE``.  It takes the write lock
up front, so a transaction that reads and then writes cannot fail half-way
because another service wrote in between.  The price is that only one
transaction runs at a time: keep them short, and never hold one open
across inference, file I/O or a network call.  A transaction that holds
the lock longer than ``SLOW_TRANSACTION_S`` is logged.

A writing service reads without the lock in :func:`get_read_session`: its
transaction starts with a plain ``BEGIN`` too, a snapshot that waits for
no writer and holds none up.  It must not write; a write in it fails, or
races the snapshot.

A service that only reads (the API) opens its engine with
``read_only=True`` instead: its transactions start with a plain ``BEGIN``,
which in WAL mode reads a snapshot without taking any lock, and
``query_only = ON`` refuses every write on its connections.  Its reads then
never queue behind, or hold up, the services that write.

The first connection to a new file creates the schema
(:mod:`silvasonic.core.database.schema`), whether or not it is read-only.
A file that holds a schema is never changed here: the migration step does
that (:mod:`silvasonic.core.database.migrate`).

**A database at another schema version is refused**, and so is a file not
built from the baseline (its ``application_id``), when a connection is
opened and at every ``BEGIN``: a service that kept its connection open
through a migration must not go on writing rows in the old form.  The
refusal raises :class:`~silvasonic.core.database.schema.SchemaVersionError`
and is reported as the health component ``database_schema``
(:func:`silvasonic.core.health.report_condition`), so it does not look like
a locked database: the service stays alive, its health endpoint answers
``503`` and names the two versions, and the component clears with the first
transaction that finds the version it expects.

Engine and session factory are created on first use, not at import time.
For **integration tests**, create an engine for a temporary file with
``create_station_engine(path)`` and inject it with ``override_engine()``;
call ``reset_engine()`` in teardown.
"""

import os
import sqlite3
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import structlog
from silvasonic.core.database.schema import (
    SCHEMA_VERSION,
    SchemaVersionError,
    check_version,
    enable_wal,
    ensure_schema,
)
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.health import report_condition
from silvasonic.core.schemas.status import HealthComponent
from silvasonic.core.settings import DatabaseSettings
from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

logger = structlog.get_logger()

BUSY_TIMEOUT_MS = 5_000
SLOW_TRANSACTION_S = 1.0
_BEGIN_KEY = "silvasonic_transaction_started"

#: Execution option of a connection whose transaction only reads: it starts
#: with a plain ``BEGIN``, not ``BEGIN IMMEDIATE`` (:func:`get_read_session`).
READ_SNAPSHOT = "silvasonic_read_snapshot"

#: The health component a refused schema version is reported as.
SCHEMA_HEALTH_COMPONENT: HealthComponent = HealthComponent.DATABASE_SCHEMA

# Raw SQL (``text()``) bypasses the SQLAlchemy column types.  These adapters
# make a parameter bound there land in the same form the ORM stores: a UUID
# as 32 hex digits (``Uuid`` on SQLite), a datetime as epoch microseconds
# (``UTCDateTime``).  Values read back by raw SQL stay in that stored form.
sqlite3.register_adapter(uuid.UUID, lambda value: value.hex)
sqlite3.register_adapter(datetime, to_epoch_us)


def _version_refused(error: SchemaVersionError) -> None:
    """Report a refused schema version; log it when that is news."""
    if report_condition(SCHEMA_HEALTH_COMPONENT, str(error)):
        logger.error(
            "database.schema_version_refused",
            found=error.found,
            expected=error.expected,
            error=str(error),
        )


def _version_accepted() -> None:
    """Clear a refusal reported earlier; log that the database fits again."""
    if report_condition(SCHEMA_HEALTH_COMPONENT, None):
        logger.info("database.schema_version_accepted", version=SCHEMA_VERSION)


def apply_station_pragmas(
    cursor: Any,
    *,
    busy_timeout_ms: int = BUSY_TIMEOUT_MS,
    foreign_keys: bool = True,
) -> None:
    """Apply the standard station SQLite pragmas on *cursor*.

    Shared between service connections (:func:`_configure_connection`) and
    station-local tools such as ``recover_admin`` so every writer runs with
    identical ``busy_timeout``, ``journal_mode = WAL``, ``synchronous = NORMAL``,
    and (when *foreign_keys* is ``True``) ``foreign_keys = ON``.
    """
    cursor.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
    enable_wal(cursor, timeout_s=busy_timeout_ms / 1000)
    cursor.execute("PRAGMA synchronous = NORMAL")
    if foreign_keys:
        cursor.execute("PRAGMA foreign_keys = ON")


def _configure_connection(dbapi_connection: Any, _connection_record: Any) -> None:
    """Set the pragmas on a new connection and make sure the schema fits."""
    # The driver must not start transactions itself; ``_begin`` does.
    dbapi_connection.isolation_level = None
    cursor = dbapi_connection.cursor()
    try:
        # Foreign keys stay off until after ensure_schema, as the schema is built with.
        apply_station_pragmas(cursor, busy_timeout_ms=BUSY_TIMEOUT_MS, foreign_keys=False)
        try:
            ensure_schema(dbapi_connection)
        except SchemaVersionError as error:
            _version_refused(error)
            raise
        # A refusal reported earlier is cleared by the first transaction, not here.
        cursor.execute("PRAGMA foreign_keys = ON")
    finally:
        cursor.close()


def _configure_read_only_connection(dbapi_connection: Any, connection_record: Any) -> None:
    """Configure a connection as every other, then refuse writes on it.

    ``query_only`` comes after the schema check, so a reader that is the
    first to open a new file still creates the schema.
    """
    _configure_connection(dbapi_connection, connection_record)
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA query_only = ON")
    finally:
        cursor.close()


def _refuse_other_version(connection: Connection) -> None:
    """End the transaction just begun unless the database is this code's schema.

    Raises:
        SchemaVersionError: If the file is at another version, or was not
            built from the baseline (``ForeignDatabaseError``).  The
            transaction is rolled back first, so the lock is free again.
    """
    # On the driver's cursor: the check belongs to BEGIN and is no statement
    # of the caller, for the statement log as for a test that counts them.
    cursor = connection.connection.cursor()
    try:
        check_version(cursor)
    except SchemaVersionError as error:
        refused: SchemaVersionError | None = error
    else:
        refused = None
    finally:
        cursor.close()
    if refused is None:
        _version_accepted()
        return
    connection.exec_driver_sql("ROLLBACK")
    _version_refused(refused)
    raise refused


def _begin(connection: Connection) -> None:
    """Start every transaction with the write lock and check the version under it.

    A connection with the execution option ``READ_SNAPSHOT`` starts a read
    transaction instead (:func:`_begin_read`).
    """
    if connection.get_execution_options().get(READ_SNAPSHOT):
        _begin_read(connection)
        return
    connection.exec_driver_sql("BEGIN IMMEDIATE")
    _refuse_other_version(connection)
    connection.info[_BEGIN_KEY] = time.monotonic()


def _begin_read(connection: Connection) -> None:
    """Start a read transaction: a snapshot, no lock (WAL), at this code's version."""
    connection.exec_driver_sql("BEGIN")
    _refuse_other_version(connection)
    connection.info[_BEGIN_KEY] = time.monotonic()


def _end(connection: Connection) -> None:
    """Log a transaction that was open too long.

    A writer held the write lock that long; a reader held a WAL snapshot,
    which keeps a checkpoint from reaching the end of the WAL.
    """
    if connection.invalidated or connection.closed:
        return
    started = connection.info.pop(_BEGIN_KEY, None)
    if started is None:
        return
    held_s = time.monotonic() - started
    if held_s > SLOW_TRANSACTION_S:
        logger.warning(
            "database.slow_transaction",
            held_s=round(held_s, 3),
            limit_s=SLOW_TRANSACTION_S,
        )


def create_station_engine(
    path: Path | str, *, echo: bool = False, read_only: bool = False
) -> AsyncEngine:
    """Create an engine for the database file at ``path``.

    The parent directory must exist; the file is created on first connect.

    Args:
        path: The station database file.
        echo: Log every statement (``SILVASONIC_SQL_ECHO``).
        read_only: Read without locks and refuse writes, for a service
            that never writes (see the module docstring).
    """
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{path}",
        echo=echo,
        # sqlite3's own lock timeout, in seconds; matches busy_timeout
        connect_args={"timeout": BUSY_TIMEOUT_MS / 1000},
    )
    sync_engine = engine.sync_engine
    if read_only:
        event.listen(sync_engine, "connect", _configure_read_only_connection)
        event.listen(sync_engine, "begin", _begin_read)
    else:
        event.listen(sync_engine, "connect", _configure_connection)
        event.listen(sync_engine, "begin", _begin)
    event.listen(sync_engine, "commit", _end)
    event.listen(sync_engine, "rollback", _end)
    return engine


# ---------------------------------------------------------------------------
# Engine override for tests (Audit T-1)
# ---------------------------------------------------------------------------
_engine_override: AsyncEngine | None = None


def override_engine(engine: AsyncEngine) -> None:  # pragma: no cover
    """Inject a pre-configured engine (for integration tests).

    After calling this, all ``get_session()`` / ``get_db()`` calls use the
    provided engine instead of the one ``SILVASONIC_DB_PATH`` names.
    """
    global _engine_override
    _engine_override = engine
    _get_session_factory.cache_clear()


def reset_engine() -> None:  # pragma: no cover
    """Reset to the default engine (re-reads env vars on next call)."""
    global _engine_override
    _engine_override = None
    _get_engine.cache_clear()
    _get_session_factory.cache_clear()


async def dispose_default_engine() -> None:  # pragma: no cover — integration-tested
    """Close the connections of the engine ``SILVASONIC_DB_PATH`` names, if one exists.

    An aiosqlite connection belongs to the event loop that opened it; tests
    call this before their loop closes.  An injected override engine is left
    to whoever injected it.
    """
    if _engine_override is None and _get_engine.cache_info().currsize:
        await _get_engine().dispose()
    _get_engine.cache_clear()
    _get_session_factory.cache_clear()


# ---------------------------------------------------------------------------
# Lazy singletons
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _get_engine() -> AsyncEngine:
    """Create the engine lazily on first use (cached singleton).

    If ``override_engine()`` was called, returns the override instead.
    """
    if _engine_override is not None:  # pragma: no cover — integration-tested
        return _engine_override
    settings = DatabaseSettings()
    return create_station_engine(
        settings.SILVASONIC_DB_PATH,
        echo=os.getenv("SILVASONIC_SQL_ECHO", "False").lower() == "true",
    )


@lru_cache(maxsize=1)
def _get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Create the async session factory lazily on first use (cached singleton)."""
    return async_sessionmaker(  # pragma: no cover — integration-tested
        bind=_get_engine(),
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Public accessor for the cached session factory singleton.

    Used by ``run_all_seeders()`` to create independent per-seeder
    transactions.
    """
    return _get_session_factory()


async def get_db() -> AsyncGenerator[AsyncSession]:
    """Dependency for FastAPI or other services to get a DB session."""
    async with _get_session_factory()() as session:  # pragma: no cover — integration-tested
        yield session


@asynccontextmanager
async def get_session() -> AsyncGenerator[AsyncSession]:
    """Context manager for background tasks/scripts."""
    async with _get_session_factory()() as session:  # pragma: no cover — integration-tested
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


@asynccontextmanager
async def get_read_session() -> AsyncGenerator[AsyncSession]:
    """A session that reads a snapshot without taking the write lock.

    For a writing service that has to read much before it knows whether
    there is anything to write: the read waits for no writer and holds
    none up.  Write in a :func:`get_session` afterwards, under a condition
    that still holds there, since the snapshot may be out of date by then.
    """
    async with get_session() as session:
        await session.connection(execution_options={READ_SNAPSHOT: True})
        yield session
