"""Unit tests for the DB-Viewer table snippet ordering."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from silvasonic.core.database import create_station_engine
from silvasonic.db_viewer.__main__ import TABLES, app, get_db
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

_ROW_COUNT = 60


def _labels(html: str) -> list[str]:
    """Return the row labels in display order (each cell also repeats it as title)."""
    return list(dict.fromkeys(re.findall(r"row-\d{3}", html)))


@pytest.fixture
def recordings_db(tmp_path: Path) -> Path:
    """Create a SQLite file whose recordings table holds 60 rows in insertion order."""
    db_path = tmp_path / "station.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE recordings ("
            "id INTEGER PRIMARY KEY, label TEXT NOT NULL, rank INTEGER NOT NULL)"
        )
        # rank runs against insertion order, so a column sort is distinguishable.
        conn.executemany(
            "INSERT INTO recordings (label, rank) VALUES (?, ?)",
            [(f"row-{i:03d}", _ROW_COUNT - i) for i in range(1, _ROW_COUNT + 1)],
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


@asynccontextmanager
async def _serve(engine: AsyncEngine) -> AsyncGenerator[httpx.AsyncClient]:
    """Serve the app against ``engine`` through the get_db override."""
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _override() -> AsyncGenerator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as ac:
            yield ac
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.fixture
async def client(recordings_db: Path) -> AsyncGenerator[httpx.AsyncClient]:
    """Serve the app against the temporary recordings database."""
    async with _serve(create_async_engine(f"sqlite+aiosqlite:///{recordings_db}")) as ac:
        yield ac


@pytest.fixture
async def station_client(tmp_path: Path) -> AsyncGenerator[httpx.AsyncClient]:
    """Serve the app against an empty database with the real station schema."""
    async with _serve(create_station_engine(tmp_path / "silvasonic.db", read_only=True)) as ac:
        yield ac


@pytest.mark.unit
class TestTableSnippetOrder:
    """The table snippet shows the newest rows unless a column sort is chosen."""

    async def test_default_view_shows_newest_rows_first(self, client: httpx.AsyncClient) -> None:
        """The request the index page polls (empty sort_by) starts at the newest row."""
        response = await client.get(
            "/snippets/table/recordings?sort_by=&sort_order=desc&interval=5&limit=50"
        )

        assert response.status_code == 200
        labels = _labels(response.text)
        assert len(labels) == 50
        assert labels[0] == f"row-{_ROW_COUNT:03d}"
        assert labels[-1] == "row-011"

    async def test_default_view_honours_ascending_order(self, client: httpx.AsyncClient) -> None:
        """Without sort_by, sort_order=asc lists the rows in insertion order."""
        response = await client.get("/snippets/table/recordings?sort_order=asc&limit=3")

        assert response.status_code == 200
        assert _labels(response.text) == ["row-001", "row-002", "row-003"]

    async def test_explicit_sort_column_still_applies(self, client: httpx.AsyncClient) -> None:
        """A valid sort_by column overrides the insertion order."""
        response = await client.get(
            "/snippets/table/recordings?sort_by=rank&sort_order=desc&limit=2"
        )

        assert response.status_code == 200
        assert _labels(response.text) == ["row-001", "row-002"]


@pytest.mark.unit
class TestStationSchema:
    """The rowid fallback works on every table the viewer lists."""

    @pytest.mark.parametrize("table_name", TABLES)
    async def test_default_view_renders(
        self, station_client: httpx.AsyncClient, table_name: str
    ) -> None:
        """A WITHOUT ROWID table or a view in TABLES would fail here with HTTP 500."""
        response = await station_client.get(f"/snippets/table/{table_name}")

        assert response.status_code == 200
        assert "No data found" in response.text


@pytest.mark.unit
class TestReadOnlyQueryEndpoint:
    """The custom SQL endpoint permits read-only queries and rejects mutations."""

    async def test_select_succeeds(self, client: httpx.AsyncClient) -> None:
        response = await client.post(
            "/query/execute",
            data={"query": "SELECT label FROM recordings ORDER BY id ASC LIMIT 2"},
        )

        assert response.status_code == 200
        assert "row-001" in response.text
        assert "row-002" in response.text

    async def test_explain_succeeds(self, client: httpx.AsyncClient) -> None:
        response = await client.post(
            "/query/execute",
            data={"query": "EXPLAIN QUERY PLAN SELECT * FROM recordings"},
        )

        assert response.status_code == 200
        assert "SCAN" in response.text

    @pytest.mark.parametrize(
        "query",
        [
            "INSERT INTO recordings (label, rank) VALUES ('bad', 0)",
            "UPDATE recordings SET label = 'bad'",
            "DELETE FROM recordings",
            "DROP TABLE recordings",
            "ALTER TABLE recordings ADD COLUMN bad TEXT",
            "CREATE TABLE bad (id INTEGER)",
            "ATTACH DATABASE ':memory:' AS extra",
            "PRAGMA query_only = OFF",
        ],
    )
    async def test_mutating_query_rejected_with_403(
        self, client: httpx.AsyncClient, query: str
    ) -> None:
        response = await client.post("/query/execute", data={"query": query})

        assert response.status_code == 403
        assert "Read-only mode" in response.text
