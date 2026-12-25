"""Integration tests for the station database (SQLite, ADR-0037).

Uses the shared ``station_db`` fixture from ``silvasonic-test-utils``: a
database file per test process, created by its first connection.
"""

import asyncio
import sqlite3
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from silvasonic.core.database.schema import SCHEMA_VERSION, SchemaVersionError, ensure_schema
from silvasonic.core.database.session import (
    create_station_engine,
    get_read_session,
    get_session,
    override_engine,
    reset_engine,
)
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


@pytest.mark.integration
class TestStationDatabase:
    """Every connection gets the schema and the same pragmas."""

    async def test_first_connection_creates_schema(self, tmp_path: Path) -> None:
        """A new file holds every table and the current schema version."""
        engine = create_station_engine(tmp_path / "new.db")
        async with engine.connect() as conn:
            version = (await conn.exec_driver_sql("PRAGMA user_version")).scalar_one()
            tables = {
                row[0]
                for row in await conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        await engine.dispose()

        assert version == SCHEMA_VERSION
        assert {"recordings", "detections", "microphones", "settings", "uploads"} <= tables

    async def test_concurrent_first_connections_create_schema_once(self, tmp_path: Path) -> None:
        """Services starting at the same time do not race on CREATE TABLE."""
        path = tmp_path / "race.db"
        engines = [create_station_engine(path) for _ in range(4)]

        async def touch(engine: AsyncEngine) -> int:
            async with engine.connect() as conn:
                return int((await conn.exec_driver_sql("PRAGMA user_version")).scalar_one())

        versions = await asyncio.gather(*(touch(e) for e in engines))
        for engine in engines:
            await engine.dispose()

        assert versions == [SCHEMA_VERSION] * 4

    async def test_pragmas_on_every_connection(self, station_db: Path) -> None:
        """WAL, foreign keys and the busy timeout are set per connection."""
        engine = create_station_engine(station_db)
        async with engine.connect() as conn:
            journal = (await conn.exec_driver_sql("PRAGMA journal_mode")).scalar_one()
            foreign_keys = (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar_one()
            busy_timeout = (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar_one()
        await engine.dispose()

        assert journal == "wal"
        assert foreign_keys == 1
        assert busy_timeout > 0

    async def test_foreign_keys_enforced(self, station_db: Path) -> None:
        """A recording must reference an existing microphone."""
        engine = create_station_engine(station_db)
        with pytest.raises(IntegrityError):
            async with engine.begin() as conn:
                await conn.exec_driver_sql(
                    "INSERT INTO recordings (started_at, microphone_id, raw_path, duration_s, "
                    "sample_rate_hz, raw_size_bytes) "
                    "VALUES (0, 'no-such-microphone', 'a.wav', 1, 1, 1)"
                )
        await engine.dispose()

    async def test_strict_tables_reject_wrong_types(self, station_db: Path) -> None:
        """A STRICT table refuses a value that cannot become its column type."""
        engine = create_station_engine(station_db)
        with pytest.raises(IntegrityError):
            async with engine.begin() as conn:
                await conn.exec_driver_sql(
                    "INSERT INTO modules (id, enabled, updated_at) VALUES ('x', 1, 'yesterday')"
                )
        await engine.dispose()

    async def test_unknown_schema_version_is_refused(self, tmp_path: Path) -> None:
        """A file from another schema version is refused instead of being used.

        What a service does then, and the same check at every ``BEGIN``:
        ``test_schema_migrations.py``.
        """
        path = tmp_path / "future.db"
        engine = create_station_engine(path)
        async with engine.begin() as conn:  # user_version is transactional
            await conn.exec_driver_sql(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        await engine.dispose()

        engine = create_station_engine(path)
        with pytest.raises((SchemaVersionError, OperationalError)):
            async with engine.connect() as conn:
                await conn.exec_driver_sql("SELECT 1")
        await engine.dispose()

    def test_newer_schema_version_is_refused_with_instructions(self, tmp_path: Path) -> None:
        """A file from a later version is refused, and the message says what to do."""
        path = tmp_path / "newer.db"
        con = sqlite3.connect(path, isolation_level=None)
        try:
            ensure_schema(con)
            con.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
            with pytest.raises(SchemaVersionError, match="deleted") as raised:
                ensure_schema(con)
        finally:
            con.close()
        assert "services/database/README.md" in str(raised.value)


@pytest.mark.integration
class TestReadOnlyEngine:
    """``read_only=True`` reads without locks and refuses writes."""

    async def test_first_read_only_connection_creates_schema(self, tmp_path: Path) -> None:
        """A reader that opens a new file first still leaves the full schema."""
        engine = create_station_engine(tmp_path / "new.db", read_only=True)
        async with engine.connect() as conn:
            version = (await conn.exec_driver_sql("PRAGMA user_version")).scalar_one()
            query_only = (await conn.exec_driver_sql("PRAGMA query_only")).scalar_one()
        await engine.dispose()

        assert version == SCHEMA_VERSION
        assert query_only == 1

    async def test_write_is_refused(self, station_db: Path) -> None:
        """No statement on a read-only engine can change the database."""
        engine = create_station_engine(station_db, read_only=True)
        with pytest.raises(OperationalError, match="readonly"):
            async with engine.begin() as conn:
                await conn.exec_driver_sql("INSERT INTO modules (id, updated_at) VALUES ('x', 0)")
        await engine.dispose()

    async def test_open_read_does_not_block_a_writer(self, tmp_path: Path) -> None:
        """A writer commits while a reader's transaction is still open."""
        path = tmp_path / "shared.db"
        reader = create_station_engine(path, read_only=True)
        writer = create_station_engine(path)
        try:
            async with reader.connect() as read_conn, read_conn.begin():
                before = (
                    await read_conn.exec_driver_sql("SELECT count(*) FROM modules")
                ).scalar_one()
                # The writer would wait out busy_timeout if the reader held a lock.
                async with asyncio.timeout(2), writer.begin() as write_conn:
                    await write_conn.exec_driver_sql(
                        "INSERT INTO modules (id, updated_at) VALUES ('read_only_probe', 0)"
                    )
                # The reader keeps the snapshot it started with.
                during = (
                    await read_conn.exec_driver_sql("SELECT count(*) FROM modules")
                ).scalar_one()
            async with reader.connect() as read_conn:
                after = (
                    await read_conn.exec_driver_sql("SELECT count(*) FROM modules")
                ).scalar_one()
        finally:
            await reader.dispose()
            await writer.dispose()

        assert during == before
        assert after == before + 1


@pytest.mark.integration
class TestReadSession:
    """``get_read_session`` reads a snapshot on a writing engine, without the lock."""

    async def test_open_read_does_not_block_a_writer(self, tmp_path: Path) -> None:
        """A writer commits while the read session is open; the next session locks again."""
        path = tmp_path / "shared.db"
        engine = create_station_engine(path)
        override_engine(engine)
        try:
            async with get_read_session() as session:
                await session.execute(text("SELECT count(*) FROM modules"))
                # Would wait out busy_timeout if the read held the write lock
                other = sqlite3.connect(path, isolation_level=None, timeout=0)
                try:
                    other.execute("INSERT INTO modules (id, updated_at) VALUES ('probe', 0)")
                finally:
                    other.close()
            # The option does not stay on the pooled connection: this one locks
            async with get_session() as session:
                await session.execute(text("SELECT count(*) FROM modules"))
                other = sqlite3.connect(path, isolation_level=None, timeout=0)
                try:
                    with pytest.raises(sqlite3.OperationalError, match="locked"):
                        other.execute("BEGIN IMMEDIATE")
                finally:
                    other.close()
        finally:
            reset_engine()
            await engine.dispose()


@pytest.mark.integration
class TestCheckDatabaseConnection:
    """Verify ``check_database_connection()`` against a real station database.

    This is the cross-package integration test that was previously missing:
    Controller calls ``check_database_connection()`` (from ``core.database.check``)
    which internally uses ``get_session()`` → ``AsyncSessionLocal`` → real DB.

    We patch the session module's engine + session factory to point at the
    test database instead of the default (env-based) file.
    """

    async def test_check_returns_true_on_live_db(self, station_db: Path) -> None:
        """check_database_connection() returns True against a reachable database."""
        engine = create_station_engine(station_db)
        session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        with patch(
            "silvasonic.core.database.session._get_session_factory",
            return_value=session_factory,
        ):
            from silvasonic.core.database.check import check_database_connection

            result = await check_database_connection()

        await engine.dispose()
        assert result is True

    async def test_check_returns_false_on_dead_db(self) -> None:
        """check_database_connection() returns False when the DB is unreachable."""
        # A directory that does not exist: SQLite cannot create the file
        bad_engine = create_async_engine("sqlite+aiosqlite:////nonexistent/dir/gone.db")
        bad_session = async_sessionmaker(bad_engine, class_=AsyncSession, expire_on_commit=False)
        before = set(threading.enumerate())

        with patch(
            "silvasonic.core.database.session._get_session_factory",
            return_value=bad_session,
        ):
            from silvasonic.core.database.check import check_database_connection

            result = await check_database_connection()

        await bad_engine.dispose()
        assert result is False

        # aiosqlite stops the thread of a failed connection without waiting
        # for it; the thread then reports to this test's event loop.  Let it
        # finish while the loop still runs: on a closed loop it would die with
        # "Event loop is closed", which pytest pins on whichever test runs then.
        workers = [thread for thread in threading.enumerate() if thread not in before]
        for worker in workers:
            await asyncio.to_thread(worker.join, 5)
        assert not any(worker.is_alive() for worker in workers)

    async def test_transaction_end_hook_tolerates_invalidated_connection(
        self, tmp_path: Path
    ) -> None:
        """Rollback on an invalidated connection must preserve ``CancelledError``."""
        engine = create_station_engine(tmp_path / "invalidated.db")
        try:
            with pytest.raises(asyncio.CancelledError):
                async with engine.begin() as conn:
                    await conn.execute(text("SELECT 1"))
                    # Simulate mid-transaction cancellation invalidating the DBAPI
                    # connection before rollback fires the ``_end`` listener.
                    await conn.invalidate()
                    raise asyncio.CancelledError
        finally:
            await engine.dispose()
