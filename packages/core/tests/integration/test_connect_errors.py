"""What a worker's narrowed retry sees when a new connection fails.

BirdNET waits out a database error at model registration and catches only
``SQLAlchemyError``, ``OSError`` and ``SchemaVersionError``
(``silvasonic.birdnet.service._register_models``). A connection is set up
in a ``connect`` event (``_configure_connection``); these tests pin that a
raw ``sqlite3`` error raised there reaches the caller wrapped by
SQLAlchemy, so that the catch applies.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from silvasonic.core.database.session import create_station_engine
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, SQLAlchemyError


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_raw_sqlite_error_while_connecting_arrives_wrapped(tmp_path: Path) -> None:
    """``database is locked`` from setting WAL arrives as SQLAlchemy's OperationalError."""
    engine = create_station_engine(tmp_path / "station.db")
    try:
        with (
            patch(
                "silvasonic.core.database.session.enable_wal",
                side_effect=sqlite3.OperationalError("database is locked"),
            ),
            pytest.raises(SQLAlchemyError) as raised,
        ):
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
    finally:
        await engine.dispose()

    assert isinstance(raised.value, OperationalError)
    assert isinstance(raised.value.orig, sqlite3.OperationalError)
