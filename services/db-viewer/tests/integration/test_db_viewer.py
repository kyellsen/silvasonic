"""Integration tests for the DB-Viewer API endpoints and read-only WAL enforcement."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import httpx
import pytest
from silvasonic.core.database.session import create_station_engine
from silvasonic.db_viewer.__main__ import (
    _get_read_only_engine,
    _get_session_factory,
    app,
    get_db,
)
from silvasonic.test_utils.helpers import clean_database
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest.mark.integration
class TestDBViewerAPI:
    """Tests for the DB Viewer HTML and Export endpoints."""

    @pytest.fixture(autouse=True)
    async def _clean_db_tables(self, station_db: Path) -> AsyncGenerator[None]:
        """Reset application tables before and after each test for parallel safety."""
        await clean_database(station_db)
        yield
        await clean_database(station_db)

    @pytest.fixture
    async def writer_session_factory(self, station_db: Path) -> AsyncGenerator[Any]:
        """Provide a writable session factory for seeding test data."""
        engine = create_station_engine(station_db)
        session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        yield session_factory
        await engine.dispose()

    @pytest.fixture
    async def reader_session_factory(self, station_db: Path) -> AsyncGenerator[Any]:
        """Provide a read-only session factory attached to the test database."""
        engine = create_station_engine(station_db, read_only=True)
        session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        yield session_factory
        await engine.dispose()

    @pytest.fixture
    async def override_get_db_session(self, reader_session_factory: Any) -> AsyncGenerator[None]:
        """Yield a read-only async session for the FastAPI dependency override."""

        async def _override() -> AsyncGenerator[AsyncSession]:
            async with reader_session_factory() as session:
                yield session

        app.dependency_overrides[get_db] = _override
        yield
        app.dependency_overrides.clear()

    @pytest.fixture
    async def client(self, override_get_db_session: Any) -> AsyncGenerator[httpx.AsyncClient]:
        """Provide an async test client for the DB Viewer app."""
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as ac:
            yield ac

    async def test_table_snippet_renders_data(
        self,
        writer_session_factory: Any,
        client: httpx.AsyncClient,
    ) -> None:
        """Verify the snippet endpoint renders DB data as HTML."""
        async with writer_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO settings (section, value) "
                    "VALUES ('test_key', '{\"test\": \"test_value\"}')"
                )
            )
            await session.commit()

        response = await client.get("/snippets/table/settings")
        assert response.status_code == 200
        html = response.text
        assert "test_key" in html
        assert "test_value" in html
        assert "<table" in html

    async def test_export_table_csv(
        self,
        writer_session_factory: Any,
        client: httpx.AsyncClient,
    ) -> None:
        """Verify the export endpoint returns CSV data."""
        async with writer_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO settings (section, value) "
                    "VALUES ('export_key', '{\"test\": \"export_val\"}')"
                )
            )
            await session.commit()

        response = await client.get("/export/settings?fmt=csv")
        assert response.status_code == 200
        assert "text/csv" in response.headers["content-type"]
        csv_data = response.text

        assert "export_key" in csv_data
        assert "export_val" in csv_data
        assert "section" in csv_data

    async def test_export_table_invalid_table(self, client: httpx.AsyncClient) -> None:
        """Verify export endpoint rejects invalid tables."""
        response = await client.get("/export/invalid_table_name?fmt=csv")
        assert response.status_code == 400


def _snapshot_db(db_path: Path) -> tuple[list[str], list[tuple[str, str]]]:
    """Return sorted table names and settings rows directly from SQLite."""
    conn = sqlite3.connect(db_path)
    try:
        tables = sorted(
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        )
        rows = sorted(conn.execute("SELECT section, value FROM settings").fetchall())
        return tables, rows
    finally:
        conn.close()


@pytest.mark.integration
class TestDBViewerReadOnlyWAL:
    """End-to-end read-only enforcement against a real WAL-mode station SQLite database."""

    @pytest.fixture
    async def wal_db(self, tmp_path: Path) -> AsyncGenerator[Path]:
        """Create and seed a real WAL-mode station database in tmp_path."""
        db_path = tmp_path / "station.db"
        writer = create_station_engine(db_path)
        factory = async_sessionmaker(writer, class_=AsyncSession, expire_on_commit=False)
        try:
            async with factory() as session:
                mode = (await session.execute(text("PRAGMA journal_mode"))).scalar_one()
                assert str(mode).lower() == "wal"
                await session.execute(
                    text(
                        "INSERT INTO settings (section, value) "
                        "VALUES ('seed_section', '{\"k\": \"v\"}')"
                    )
                )
                await session.commit()
        finally:
            await writer.dispose()
        yield db_path

    @pytest.fixture
    async def wal_client(
        self, wal_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> AsyncGenerator[httpx.AsyncClient]:
        """Serve the app using its real read-only engine pointed at wal_db."""
        monkeypatch.setenv("SILVASONIC_DB_PATH", str(wal_db))
        _get_read_only_engine.cache_clear()
        _get_session_factory.cache_clear()
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as ac:
                yield ac
        finally:
            if _get_read_only_engine.cache_info().currsize:
                await _get_read_only_engine().dispose()
            _get_read_only_engine.cache_clear()
            _get_session_factory.cache_clear()

    async def test_production_engine_enforces_query_only_on_wal_db(
        self, wal_db: Path, wal_client: httpx.AsyncClient
    ) -> None:
        """The production session has PRAGMA query_only=1 and blocks raw writes."""
        before = _snapshot_db(wal_db)

        async with _get_session_factory()() as session:
            query_only = (await session.execute(text("PRAGMA query_only"))).scalar_one()
            assert query_only == 1

            with pytest.raises(OperationalError, match="readonly"):
                await session.execute(
                    text(
                        "INSERT INTO settings (section, value) VALUES ('bypass', '{\"bad\": true}')"
                    )
                )
            await session.rollback()

        assert _snapshot_db(wal_db) == before

    async def test_read_queries_and_inspection_exports_succeed_on_wal_db(
        self, wal_client: httpx.AsyncClient
    ) -> None:
        """SELECT, EXPLAIN, read PRAGMA, table snippet, and exports all work on WAL."""
        select_res = await wal_client.post(
            "/query/execute",
            data={"query": "SELECT section, value FROM settings"},
        )
        assert select_res.status_code == 200
        assert "seed_section" in select_res.text

        explain_res = await wal_client.post(
            "/query/execute",
            data={"query": "EXPLAIN SELECT * FROM settings"},
        )
        assert explain_res.status_code == 200

        plan_res = await wal_client.post(
            "/query/execute",
            data={"query": "EXPLAIN QUERY PLAN SELECT * FROM settings"},
        )
        assert plan_res.status_code == 200

        pragma_res = await wal_client.post(
            "/query/execute",
            data={"query": "PRAGMA table_info(settings)"},
        )
        assert pragma_res.status_code == 200
        assert "section" in pragma_res.text

        snippet_res = await wal_client.get("/snippets/table/settings")
        assert snippet_res.status_code == 200
        assert "seed_section" in snippet_res.text

        for fmt, expected_ct in (
            ("csv", "text/csv"),
            ("json", "application/json"),
            ("parquet", "application/vnd.apache.parquet"),
        ):
            export_res = await wal_client.get(f"/export/settings?fmt={fmt}")
            assert export_res.status_code == 200
            assert expected_ct in export_res.headers["content-type"]

    @pytest.mark.parametrize(
        "query",
        [
            pytest.param(
                "INSERT INTO settings (section, value) VALUES ('injected', '{}')",
                id="insert",
            ),
            pytest.param(
                "UPDATE settings SET value = '{\"mutated\": true}' WHERE section = 'seed_section'",
                id="update",
            ),
            pytest.param("DELETE FROM settings WHERE section = 'seed_section'", id="delete"),
            pytest.param("DROP TABLE settings", id="drop-table"),
            pytest.param("ALTER TABLE settings ADD COLUMN injected TEXT", id="alter-table"),
            pytest.param("CREATE TABLE injected (id INTEGER PRIMARY KEY)", id="create-table"),
            pytest.param(
                "REPLACE INTO settings (section, value) VALUES ('seed_section', '{}')",
                id="replace-into",
            ),
            pytest.param("VACUUM", id="vacuum"),
            pytest.param("ATTACH DATABASE ':memory:' AS extra", id="attach-database"),
            pytest.param("DETACH DATABASE main", id="detach-database"),
            pytest.param("REINDEX", id="reindex"),
            pytest.param("PRAGMA query_only = OFF", id="pragma-query-only-off"),
            pytest.param("PRAGMA query_only(0)", id="pragma-query-only-call"),
            pytest.param("SELECT 1; DELETE FROM settings;", id="multi-statement"),
        ],
    )
    async def test_mutating_queries_rejected_and_leave_wal_db_unchanged(
        self,
        wal_db: Path,
        wal_client: httpx.AsyncClient,
        query: str,
    ) -> None:
        """Every mutating SQL statement returns 403 and leaves the WAL database untouched."""
        before = _snapshot_db(wal_db)

        response = await wal_client.post("/query/execute", data={"query": query})

        assert response.status_code == 403
        assert "Read-only mode" in response.text
        assert _snapshot_db(wal_db) == before
