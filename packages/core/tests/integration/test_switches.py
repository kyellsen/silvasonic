"""The history of switched microphones and modules (``switches``, ADR-0037).

Triggers on ``microphones`` and ``modules`` write it; the views
``switch_intervals`` and ``switched_on`` are what the API and the storage
read.  Each test gets a database of its own.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.database.models.system import Module, Switch
from silvasonic.core.database.schema import migrate
from silvasonic.core.database.session import create_station_engine
from silvasonic.test_utils.helpers import clean_database
from silvasonic.test_utils.schema import connect
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

MIC = "019ad5c0000070008000000000000001"
HOUR = 3_600_000_000


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    """A new station database in memory, with foreign keys on as a station writes."""
    connection = connect(":memory:")
    migrate(connection)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.row_factory = sqlite3.Row
    yield connection
    connection.close()


def _add_microphone(db: sqlite3.Connection, enabled: int = 1, state: str = "pending") -> None:
    db.execute(
        "INSERT INTO microphones (id, hardware_id, name, serial_number, model, hardware, "
        "enabled, enrollment_state) VALUES (?, 'hw', 'Garden', 'sn', 'Test', '{}', ?, ?)",
        (MIC, enabled, state),
    )


def _history(db: sqlite3.Connection) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in db.execute(
            "SELECT subject, subject_id, enabled, enrollment_state, estimated FROM switches "
            "ORDER BY id"
        )
    ]


def _write(db: sqlite3.Connection, *switches: tuple[str, str, int, str | None, int]) -> None:
    """Write switches with times of the test's choosing: (subject, id, enabled, state, at)."""
    db.executemany(
        "INSERT INTO switches (subject, subject_id, enabled, enrollment_state, switched_at) "
        "VALUES (?, ?, ?, ?, ?)",
        switches,
    )


def _on_at(db: sqlite3.Connection, subject: str, subject_id: str, at: int) -> bool:
    """The query of "was it on at t", as the view's comment gives it."""
    row = db.execute(
        "SELECT count(*) FROM switch_intervals WHERE subject = :subject AND subject_id = :id "
        "AND active AND started_at <= :at AND (ended_at IS NULL OR ended_at > :at)",
        {"subject": subject, "id": subject_id, "at": at},
    ).fetchone()
    return bool(row[0])


@pytest.mark.integration
class TestTriggers:
    """Every state a microphone or a module takes is written once."""

    def test_first_state_starts_the_history(self, db: sqlite3.Connection) -> None:
        """A new row is a switch: no query needs a case without history."""
        _add_microphone(db, enabled=1, state="pending")
        db.execute("INSERT INTO modules (id, enabled) VALUES ('bats', 0)")

        assert _history(db) == [
            ("microphone", MIC, 1, "pending", 0),
            ("module", "bats", 0, None, 0),
        ]

    def test_changes_are_written_and_nothing_else(self, db: sqlite3.Connection) -> None:
        """``enabled`` and ``enrollment_state`` count; other columns and same values do not."""
        _add_microphone(db)
        db.execute("INSERT INTO modules (id, enabled) VALUES ('bats', 1)")

        db.execute("UPDATE microphones SET enrollment_state = 'enrolled'")
        db.execute("UPDATE microphones SET enrollment_state = 'enrolled', last_seen_at = 5")
        db.execute("UPDATE microphones SET connection_state = 'connected', enabled = 1")
        db.execute("UPDATE microphones SET enabled = 0")
        db.execute("UPDATE modules SET enabled = 1, updated_at = 7")
        db.execute("UPDATE modules SET enabled = 0")

        assert _history(db) == [
            ("microphone", MIC, 1, "pending", 0),
            ("module", "bats", 1, None, 0),
            ("microphone", MIC, 1, "enrolled", 0),
            ("microphone", MIC, 0, "enrolled", 0),
            ("module", "bats", 0, None, 0),
        ]

    def test_switch_time_is_the_clock_in_microseconds(self, db: sqlite3.Connection) -> None:
        """The column default: epoch microseconds, as every time in the schema."""
        before = db.execute(
            "SELECT CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER)"
        ).fetchone()[0]
        db.execute("INSERT INTO modules (id, enabled) VALUES ('bats', 1)")

        [(at,)] = db.execute("SELECT switched_at FROM switches").fetchall()
        assert before - 1_000_000 < at < before + 60_000_000

    def test_history_outlives_a_deleted_microphone(self, db: sqlite3.Connection) -> None:
        """No reference: the row may go, the history stays."""
        _add_microphone(db)
        db.execute("DELETE FROM microphones")

        assert _history(db) == [("microphone", MIC, 1, "pending", 0)]

    @pytest.mark.parametrize(
        "statement",
        ["UPDATE switches SET enabled = 0", "DELETE FROM switches"],
    )
    def test_history_only_grows(self, db: sqlite3.Connection, statement: str) -> None:
        """A switch, once written, is neither changed nor deleted."""
        db.execute("INSERT INTO modules (id, enabled) VALUES ('bats', 1)")

        with pytest.raises(sqlite3.IntegrityError, match="switches only grows"):
            db.execute(statement)
        assert _history(db) == [("module", "bats", 1, None, 0)]

    @pytest.mark.parametrize(
        ("values", "constraint"),
        [
            (("recorder", "x", 1, None), "switches_subject_known"),
            (("module", "bats", 2, None), "switches_enabled_bool"),
            (("module", "bats", 1, "enrolled"), "switches_enrollment_state_microphone_only"),
            (("microphone", MIC, 1, None), "switches_enrollment_state_microphone_only"),
        ],
    )
    def test_checks_refuse_impossible_switches(
        self, db: sqlite3.Connection, values: tuple[Any, ...], constraint: str
    ) -> None:
        """An enrollment state belongs to a microphone, and only there."""
        with pytest.raises(
            sqlite3.IntegrityError, match=rf"CHECK constraint failed: {constraint}$"
        ):
            db.execute(
                "INSERT INTO switches (subject, subject_id, enabled, enrollment_state) "
                "VALUES (?, ?, ?, ?)",
                values,
            )


@pytest.mark.integration
class TestSwitchIntervals:
    """``switch_intervals`` answers "was it on at t"."""

    def test_on_at_t(self, db: sqlite3.Connection) -> None:
        """From its switch on (inclusive) to the next switch (exclusive)."""
        _write(
            db,
            ("module", "bats", 1, None, 10 * HOUR),
            ("module", "bats", 0, None, 12 * HOUR),
            ("module", "bats", 1, None, 15 * HOUR),
        )

        assert [_on_at(db, "module", "bats", h * HOUR) for h in (9, 10, 11, 12, 14, 15, 99)] == [
            False,
            True,
            True,
            False,
            False,
            True,
            True,
        ]

    def test_a_microphone_is_on_when_enabled_and_enrolled(self, db: sqlite3.Connection) -> None:
        """What the Controller records from: either one missing is off."""
        _write(
            db,
            ("microphone", MIC, 1, "pending", 1 * HOUR),
            ("microphone", MIC, 1, "enrolled", 2 * HOUR),
            ("microphone", MIC, 0, "enrolled", 3 * HOUR),
            ("microphone", MIC, 1, "ignored", 4 * HOUR),
        )

        rows = db.execute(
            "SELECT active, started_at, ended_at FROM switch_intervals ORDER BY switch_id"
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            (0, 1 * HOUR, 2 * HOUR),
            (1, 2 * HOUR, 3 * HOUR),
            (0, 3 * HOUR, 4 * HOUR),
            (0, 4 * HOUR, None),
        ]

    def test_order_of_writing_holds_when_the_clock_went_back(self, db: sqlite3.Connection) -> None:
        """A clock set late gives times out of order; the intervals keep the order of writing."""
        _write(
            db,
            ("module", "bats", 1, None, 50 * HOUR),
            ("module", "bats", 0, None, 20 * HOUR),
        )

        rows = db.execute("SELECT active, started_at, ended_at FROM switch_intervals").fetchall()
        assert [tuple(row) for row in rows] == [(1, 50 * HOUR, 20 * HOUR), (0, 20 * HOUR, None)]

    def test_subjects_do_not_mix(self, db: sqlite3.Connection) -> None:
        """A microphone and a module with the same id have a history each."""
        _write(
            db,
            ("module", "x", 1, None, 1 * HOUR),
            ("microphone", "x", 0, "enrolled", 2 * HOUR),
        )

        assert _on_at(db, "module", "x", 3 * HOUR)
        assert not _on_at(db, "microphone", "x", 3 * HOUR)


@pytest.mark.integration
class TestSwitchedOn:
    """``switched_on`` answers "on since when"."""

    def _switched_on(self, db: sqlite3.Connection) -> list[tuple[Any, ...]]:
        return [
            tuple(row)
            for row in db.execute(
                "SELECT subject, subject_id, switched_on_at, on_now, estimated FROM switched_on "
                "ORDER BY subject, subject_id"
            )
        ]

    def test_latest_switch_on(self, db: sqlite3.Connection) -> None:
        """The start of the latest active interval, and whether it lasts."""
        _write(
            db,
            ("module", "bats", 1, None, 1 * HOUR),
            ("module", "bats", 0, None, 2 * HOUR),
            ("module", "bats", 1, None, 3 * HOUR),
            ("module", "birdnet", 1, None, 1 * HOUR),
            ("module", "birdnet", 0, None, 4 * HOUR),
        )

        assert self._switched_on(db) == [
            ("module", "bats", 3 * HOUR, 1, 0),
            ("module", "birdnet", 1 * HOUR, 0, 0),
        ]

    def test_switch_on_is_the_step_from_off(self, db: sqlite3.Connection) -> None:
        """Pending, enrolled, off, on again: on since the last step from off to on."""
        _write(
            db,
            ("microphone", MIC, 1, "pending", 1 * HOUR),
            ("microphone", MIC, 1, "enrolled", 2 * HOUR),
            ("microphone", MIC, 0, "enrolled", 3 * HOUR),
            ("microphone", MIC, 1, "enrolled", 5 * HOUR),
        )

        assert self._switched_on(db) == [("microphone", MIC, 5 * HOUR, 1, 0)]

    def test_a_second_on_state_is_no_new_switch_on(self, db: sqlite3.Connection) -> None:
        """Two active states in a row (an estimated start, then one seen): on since the first."""
        _write(
            db,
            ("module", "bats", 1, None, 1 * HOUR),
            ("module", "bats", 1, None, 3 * HOUR),
        )

        assert self._switched_on(db) == [("module", "bats", 1 * HOUR, 1, 0)]

    def test_never_on_has_no_row(self, db: sqlite3.Connection) -> None:
        """Pending or off since its first state: nothing was switched on."""
        _write(
            db,
            ("microphone", MIC, 1, "pending", 1 * HOUR),
            ("module", "bats", 0, None, 1 * HOUR),
        )

        assert self._switched_on(db) == []

    def test_an_estimated_start_says_so(self, db: sqlite3.Connection) -> None:
        """A history a migration started carries its mark into the answer."""
        db.execute(
            "INSERT INTO switches (subject, subject_id, enabled, switched_at, estimated) "
            "VALUES ('module', 'bats', 1, ?, 1)",
            (HOUR,),
        )

        assert self._switched_on(db) == [("module", "bats", HOUR, 1, 1)]


@pytest.mark.integration
class TestCleanDatabase:
    """The test helper that empties a shared database file between tests."""

    async def test_empties_switches_and_keeps_every_trigger(self, tmp_path: Path) -> None:
        """The table that only grows is emptied too; its guards and writers stay."""
        path = tmp_path / "silvasonic.db"
        connection = connect(path)
        migrate(connection)
        connection.execute("INSERT INTO modules (id, enabled) VALUES ('bats', 1)")
        triggers = connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name"
        ).fetchall()
        connection.close()

        await clean_database(path)

        connection = connect(path)
        try:
            assert connection.execute("SELECT count(*) FROM switches").fetchone()[0] == 0
            assert connection.execute("SELECT count(*) FROM modules").fetchone()[0] == 0
            after = connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name"
            ).fetchall()
        finally:
            connection.close()
        assert after == triggers


@pytest.mark.integration
class TestThroughTheOrm:
    """The services write through SQLAlchemy; the triggers see those writes too."""

    async def test_module_switched_by_an_update_statement(self, tmp_path: Path) -> None:
        """The API switches a module with an UPDATE; the history follows, the ORM reads it."""
        engine = create_station_engine(tmp_path / "silvasonic.db")
        sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with sessions() as session:
                session.add(Module(id="bats", enabled=False))
                await session.commit()
            async with sessions() as session:
                await session.execute(
                    update(Module).where(Module.id == "bats").values(enabled=True)
                )
                await session.commit()
            async with sessions() as session:
                switches = (await session.execute(select(Switch).order_by(Switch.id))).scalars()
                history = [(s.subject, s.subject_id, s.enabled, s.estimated) for s in switches]
        finally:
            await engine.dispose()

        assert history == [("module", "bats", False, False), ("module", "bats", True, False)]
