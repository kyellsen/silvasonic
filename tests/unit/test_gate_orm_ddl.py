"""Gate rule G6: the ORM models describe the tables the migrations build.

The schema of each database is what its numbered SQL files produce
(ADR-0039); the services read and write it through SQLAlchemy models that
nothing derives from those files.  A column a migration adds and the model
lacks, a ``NOT NULL`` on one side only, or a key in another order shows up
only when a query meets the row.  This test builds the station database and
the fleet database from the files they ship, in memory, with the runner the
services use, and compares every table with its model: columns in order,
storage type, ``NOT NULL``, primary key, foreign keys and unique keys.

Checks, defaults, triggers and views stay with the migrations: the models
never create the schema, so they need not repeat what only SQLite enforces.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from silvasonic.core.database import schema
from silvasonic.core.database.models import Base as StationBase
from silvasonic.fleet import database as fleet_database
from silvasonic.fleet.models import Base as FleetBase
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Float,
    Index,
    Integer,
    LargeBinary,
    String,
    Table,
    Uuid,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.schema import UniqueConstraint
from sqlalchemy.types import TypeDecorator, TypeEngine


@dataclass(frozen=True)
class Database:
    """A database: the migrations that build it and the models that use it."""

    name: str
    base: type[DeclarativeBase]
    build: Callable[[sqlite3.Connection], object]


DATABASES = (
    Database("station", StationBase, lambda connection: schema.migrate(connection)),
    Database(
        "fleet",
        FleetBase,
        lambda connection: schema.migrate(
            connection,
            fleet_database.migrations(),
            refusal=fleet_database.refusal,
            identity=fleet_database.FLEET_APPLICATION_ID,
        ),
    ),
)

#: The type a STRICT table declares for a column of each SQLAlchemy type,
#: most specific first (``Boolean`` before ``Integer``, ``Uuid`` and ``JSON``
#: before ``String``).  A type not listed fails the test: add it here once
#: it is clear how SQLite stores it.
STRICT_TYPES: tuple[tuple[type[TypeEngine[Any]], str], ...] = (
    (Boolean, "INTEGER"),
    (Integer, "INTEGER"),
    (Float, "REAL"),
    (Uuid, "TEXT"),
    (JSON, "TEXT"),
    (String, "TEXT"),
    (LargeBinary, "BLOB"),
)

#: Unique indexes the models do not declare, by database and index name,
#: each with the reason and when it falls.  Listed by name, so that a new
#: one is a decision.  An entry fails the test once it no longer holds: when
#: its index is gone (test_every_exception_still_exists), or when a model
#: declares it after all (its key then shows on the model's side only).
NOT_IN_THE_MODELS: dict[tuple[str, str], str] = {
    ("fleet", "alerts_active"): (
        "partial unique index on an expression (at most one unresolved alert per "
        "station, code and subject, fleet 0001_baseline.sql); SQLite enforces it, "
        "and the alert logic reads it as a rule, not as a key of the model. "
        "Falls when a migration drops the index or the Alert model declares it."
    ),
}


def _strict_type(column: Column[Any]) -> str:
    """The type a STRICT table declares for ``column``, from its SQLAlchemy type."""
    column_type: TypeEngine[Any] = column.type
    if isinstance(column_type, TypeDecorator):
        column_type = column_type.impl_instance
    for sqlalchemy_type, declared in STRICT_TYPES:
        if isinstance(column_type, sqlalchemy_type):
            return declared
    pytest.fail(
        f"{column.table.name}.{column.name}: no STRICT type known for "
        f"{type(column_type).__name__}; add it to STRICT_TYPES"
    )


def _tables(base: type[DeclarativeBase]) -> list[Table]:
    return [base.metadata.tables[name] for name in sorted(base.metadata.tables)]


def _table_params() -> list[Any]:
    return [
        pytest.param(database, table, id=f"{database.name}-{table.name}")
        for database in DATABASES
        for table in _tables(database.base)
    ]


@pytest.fixture(scope="module")
def built() -> Iterator[dict[str, sqlite3.Connection]]:
    """Each database, built from its migrations in memory."""
    with contextlib.ExitStack() as stack:
        connections = {}
        for database in DATABASES:
            connection = stack.enter_context(
                contextlib.closing(sqlite3.connect(":memory:", isolation_level=None))
            )
            database.build(connection)
            connections[database.name] = connection
        yield connections


def _db_tables(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    )
    return {str(name) for (name,) in rows}


def _db_unique_keys(
    connection: sqlite3.Connection, database: str, table: str
) -> set[tuple[str, ...]]:
    """The unique keys of a table but its primary key, by column names."""
    keys = set()
    for _, index, unique, origin, _partial in connection.execute(f"PRAGMA index_list({table})"):
        if not unique or origin == "pk" or (database, index) in NOT_IN_THE_MODELS:
            continue
        columns = tuple(name for _, _, name in connection.execute(f"PRAGMA index_info({index})"))
        keys.add(columns)
    return keys


def _orm_unique_keys(table: Table) -> set[tuple[str, ...]]:
    keys: set[tuple[str, ...]] = {(column.name,) for column in table.columns if column.unique}
    keys |= {
        tuple(column.name for column in constraint.columns)
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    keys |= {
        tuple(column.name for column in index.columns)
        for index in table.indexes
        if isinstance(index, Index) and index.unique
    }
    return keys


@pytest.mark.unit
class TestOrmMatchesMigrations:
    """Every table the migrations build is the table its model describes."""

    @pytest.mark.parametrize("database", DATABASES, ids=lambda database: database.name)
    def test_same_tables(self, built: dict[str, sqlite3.Connection], database: Database) -> None:
        """No table without a model, no model without a table."""
        assert sorted(_db_tables(built[database.name])) == sorted(database.base.metadata.tables)

    @pytest.mark.parametrize(("database", "table"), _table_params())
    def test_same_columns(
        self, built: dict[str, sqlite3.Connection], database: Database, table: Table
    ) -> None:
        """Same columns in the same order, each with its type and ``NOT NULL``."""
        info = built[database.name].execute(f"PRAGMA table_info({table.name})").fetchall()

        found = [
            (name, declared.upper(), bool(notnull) or bool(pk))
            for _, name, declared, notnull, _, pk in info
        ]
        expected = [
            (column.name, _strict_type(column), not column.nullable) for column in table.columns
        ]
        assert found == expected

    @pytest.mark.parametrize(("database", "table"), _table_params())
    def test_same_keys(
        self, built: dict[str, sqlite3.Connection], database: Database, table: Table
    ) -> None:
        """Same primary key in key order, same foreign keys, same unique keys."""
        connection = built[database.name]
        info = connection.execute(f"PRAGMA table_info({table.name})").fetchall()
        # table_info numbers the primary key columns from 1, in key order
        primary_key = [
            row[1] for row in sorted((row for row in info if row[5]), key=lambda row: row[5])
        ]
        foreign_keys = sorted(
            (str(column), str(target), str(target_column))
            for _, _, target, column, target_column, *_ in connection.execute(
                f"PRAGMA foreign_key_list({table.name})"
            )
        )

        assert primary_key == [column.name for column in table.primary_key.columns]
        assert foreign_keys == sorted(
            (key.parent.name, key.column.table.name, key.column.name) for key in table.foreign_keys
        )
        assert _db_unique_keys(connection, database.name, table.name) == _orm_unique_keys(table)

    @pytest.mark.parametrize(("database", "index"), sorted(NOT_IN_THE_MODELS))
    def test_every_exception_still_exists(
        self, built: dict[str, sqlite3.Connection], database: str, index: str
    ) -> None:
        """An exception whose index is gone is struck from the list."""
        row = (
            built[database]
            .execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (index,))
            .fetchone()
        )
        assert row is not None, (
            f"{database}: index {index} is gone; remove it from NOT_IN_THE_MODELS"
        )
