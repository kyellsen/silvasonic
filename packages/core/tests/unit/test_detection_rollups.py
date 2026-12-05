"""Unit tests for the hourly detection rollups (ADR-0037).

The hour bucket, the counting and the upsert statement, without a database.
"""

import uuid
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from silvasonic.core.database.models.detections import Detection, DetectionRollup
from silvasonic.core.database.rollups import (
    RollupKey,
    count_detections,
    hour_bucket,
    rollup_upsert,
    store_detections,
)
from sqlalchemy import Table
from sqlalchemy.dialects import sqlite

MICROPHONE = uuid.UUID(int=1)
OTHER_MICROPHONE = uuid.UUID(int=2)
RECORDING = uuid.UUID(int=10)
OTHER_RECORDING = uuid.UUID(int=20)
MICROPHONE_IDS = {RECORDING: MICROPHONE, OTHER_RECORDING: OTHER_MICROPHONE}
NOON = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
MODEL = "birdnet-2-4-55f3e405"
OTHER_MODEL = "birdnet-3-0-1-1486452f"


def _literal_sql(statement: Any) -> str:
    """The statement as SQLite would get it, with the values in their stored form."""
    return str(statement.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}))


def _detection(
    started_at: datetime,
    species_id: str | None = "turdus-merula",
    recording_id: uuid.UUID = RECORDING,
    model_id: str = MODEL,
) -> Detection:
    return Detection(
        recording_id=recording_id,
        analyzer="birdnet",
        model_id=model_id,
        started_at=started_at,
        ended_at=started_at + timedelta(seconds=3),
        label="Turdus merula_Eurasian Blackbird",
        species_id=species_id,
        confidence=0.9,
        details={},
    )


@pytest.mark.unit
class TestHourBucket:
    """The bucket is the UTC hour that holds the moment."""

    def test_floors_to_the_hour(self) -> None:
        """Minutes, seconds and microseconds are dropped."""
        assert hour_bucket(datetime(2026, 5, 1, 12, 34, 56, 789012, tzinfo=UTC)) == NOON

    def test_hour_boundaries(self) -> None:
        """The first microsecond belongs to the hour, the one before it to the last."""
        assert hour_bucket(NOON) == NOON
        assert hour_bucket(NOON - timedelta(microseconds=1)) == NOON - timedelta(hours=1)
        assert hour_bucket(NOON + timedelta(hours=1) - timedelta(microseconds=1)) == NOON

    def test_other_time_zone_is_bucketed_in_utc(self) -> None:
        """A local time maps to the UTC hour, also where the offset is not whole hours."""
        berlin = timezone(timedelta(hours=2))
        assert hour_bucket(datetime(2026, 5, 1, 14, 30, tzinfo=berlin)) == NOON
        india = timezone(timedelta(hours=5, minutes=30))
        # 17:45 +05:30 is 12:15 UTC
        assert hour_bucket(datetime(2026, 5, 1, 17, 45, tzinfo=india)) == NOON

    def test_naive_moment_is_taken_as_utc(self) -> None:
        """As the UTCDateTime column type takes it."""
        assert hour_bucket(datetime(2026, 5, 1, 12, 59, 59)) == NOON

    def test_result_is_aware_utc(self) -> None:
        """The bucket comes back timezone-aware."""
        assert hour_bucket(datetime(2026, 5, 1, 14, 30, tzinfo=timezone(timedelta(hours=2)))).tzinfo

    def test_day_and_year_change(self) -> None:
        """The last hour of a year stays in that year."""
        assert hour_bucket(datetime(2026, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)) == datetime(
            2026, 12, 31, 23, 0, tzinfo=UTC
        )

    def test_before_the_epoch(self) -> None:
        """A negative timestamp is floored, not truncated towards zero."""
        assert hour_bucket(datetime(1969, 12, 31, 23, 30, tzinfo=UTC)) == datetime(
            1969, 12, 31, 23, 0, tzinfo=UTC
        )


@pytest.mark.unit
class TestCountDetections:
    """One counter per hour, microphone, species and model."""

    def test_one_hour_gives_one_key(self) -> None:
        """N detections of one species in one hour are one key with count N."""
        detections = [_detection(NOON + timedelta(minutes=10 * i)) for i in range(6)]

        assert count_detections(detections, MICROPHONE_IDS) == {
            (NOON, MICROPHONE, "turdus-merula", MODEL): 6
        }

    def test_two_hours_give_two_keys(self) -> None:
        """The hour comes from each detection's own started_at."""
        next_hour = NOON + timedelta(hours=1)
        detections = [
            _detection(next_hour - timedelta(seconds=1.5)),  # seam window before a recording
            _detection(next_hour),
            _detection(next_hour + timedelta(seconds=3)),
        ]

        assert count_detections(detections, MICROPHONE_IDS) == {
            (NOON, MICROPHONE, "turdus-merula", MODEL): 1,
            (next_hour, MICROPHONE, "turdus-merula", MODEL): 2,
        }

    def test_species_and_microphones_apart(self) -> None:
        """Another species or another microphone is another key."""
        detections = [
            _detection(NOON),
            _detection(NOON, species_id="parus-major"),
            _detection(NOON, recording_id=OTHER_RECORDING),
        ]

        assert count_detections(detections, MICROPHONE_IDS) == {
            (NOON, MICROPHONE, "turdus-merula", MODEL): 1,
            (NOON, MICROPHONE, "parus-major", MODEL): 1,
            (NOON, OTHER_MICROPHONE, "turdus-merula", MODEL): 1,
        }

    def test_models_apart(self) -> None:
        """The same species in the same hour, reported by two models, is two keys."""
        detections = [
            _detection(NOON),
            _detection(NOON + timedelta(seconds=3)),
            _detection(NOON, model_id=OTHER_MODEL),
        ]

        assert count_detections(detections, MICROPHONE_IDS) == {
            (NOON, MICROPHONE, "turdus-merula", MODEL): 2,
            (NOON, MICROPHONE, "turdus-merula", OTHER_MODEL): 1,
        }

    def test_detection_without_species_is_not_counted(self) -> None:
        """There is no species to count it under."""
        detections = [_detection(NOON, species_id=None), _detection(NOON)]

        assert count_detections(detections, MICROPHONE_IDS) == {
            (NOON, MICROPHONE, "turdus-merula", MODEL): 1
        }

    def test_nothing_to_count(self) -> None:
        """No detections, no keys."""
        assert count_detections([], MICROPHONE_IDS) == {}

    def test_unknown_recording_raises(self) -> None:
        """A detection whose recording has no microphone cannot be counted."""
        with pytest.raises(KeyError):
            count_detections([_detection(NOON, recording_id=uuid.UUID(int=99))], MICROPHONE_IDS)


@pytest.mark.unit
class TestRollupUpsert:
    """The statement inserts new keys and raises the counter of existing ones."""

    def test_on_conflict_adds_to_the_counter(self) -> None:
        """A conflict on the key adds the new count to the stored one."""
        sql = _literal_sql(rollup_upsert({RollupKey(NOON, MICROPHONE, "turdus-merula", MODEL): 3}))

        assert sql.startswith("INSERT INTO detection_rollups")
        assert "ON CONFLICT (hour_started_at, microphone_id, species_id, model_id) DO UPDATE" in sql
        assert (
            "SET detection_count = (detection_rollups.detection_count + excluded.detection_count)"
            in sql
        )

    def test_rows_in_key_order_and_stored_form(self) -> None:
        """One VALUES row per key, sorted; times as microseconds, ids as hex."""
        next_hour = NOON + timedelta(hours=1)
        sql = _literal_sql(
            rollup_upsert(
                {
                    RollupKey(next_hour, MICROPHONE, "turdus-merula", MODEL): 2,
                    RollupKey(NOON, MICROPHONE, "turdus-merula", MODEL): 5,
                    RollupKey(NOON, MICROPHONE, "parus-major", MODEL): 1,
                }
            )
        )

        # 2026-05-01T12:00:00Z is 1 777 636 800 s after the epoch
        assert (
            "VALUES "
            f"(1777636800000000, '{MICROPHONE.hex}', 'parus-major', '{MODEL}', 1), "
            f"(1777636800000000, '{MICROPHONE.hex}', 'turdus-merula', '{MODEL}', 5), "
            f"(1777640400000000, '{MICROPHONE.hex}', 'turdus-merula', '{MODEL}', 2) "
            "ON CONFLICT"
        ) in sql

    def test_model_key(self) -> None:
        """The table is keyed by hour, microphone, species and model, without a rowid."""
        table = DetectionRollup.__table__
        assert isinstance(table, Table)
        assert [column.name for column in table.primary_key.columns] == [
            "hour_started_at",
            "microphone_id",
            "species_id",
            "model_id",
        ]
        assert table.columns["detection_count"].nullable is False
        assert table.dialect_options["sqlite"]["with_rowid"] is False

    def test_rollup_key_names_the_key_columns(self) -> None:
        """``RollupKey`` and the table's primary key are the same columns, in order.

        The upsert takes its conflict target from ``RollupKey``; a key column
        the tuple does not know would make every write fail.
        """
        table = DetectionRollup.__table__
        assert isinstance(table, Table)
        assert list(RollupKey._fields) == [column.name for column in table.primary_key.columns]


class _FakeSession:
    """Records what ``store_detections`` asks of the session, in order."""

    def __init__(self, recordings: dict[uuid.UUID, uuid.UUID]) -> None:
        self.calls: list[str] = []
        self.statements: list[Any] = []
        self._recordings = recordings

    def add_all(self, instances: Any) -> None:
        self.calls.append("add_all")
        self.added = list(instances)

    async def flush(self) -> None:
        self.calls.append("flush")

    async def execute(self, statement: Any) -> Any:
        self.calls.append("execute")
        self.statements.append(statement)

        class _Row:
            def __init__(self, recording_id: uuid.UUID, microphone_id: uuid.UUID) -> None:
                self.id = recording_id
                self.microphone_id = microphone_id

        return [_Row(*item) for item in self._recordings.items()]


@pytest.mark.unit
class TestStoreDetections:
    """Detections first, then their counts, in the caller's transaction."""

    async def test_inserts_detections_before_counting(self) -> None:
        """The flush comes first: a refused detection never reaches a counter."""
        session = _FakeSession(MICROPHONE_IDS)
        detections = [_detection(NOON), _detection(NOON + timedelta(minutes=1))]

        await store_detections(session, detections)  # ty: ignore[invalid-argument-type]

        assert session.calls == ["add_all", "flush", "execute", "execute"]
        assert session.added == detections
        upsert = _literal_sql(session.statements[1])
        assert upsert.startswith("INSERT INTO detection_rollups")
        assert (
            f"VALUES (1777636800000000, '{MICROPHONE.hex}', 'turdus-merula', '{MODEL}', 2) ON"
            in upsert
        )

    async def test_no_detections_touch_nothing(self) -> None:
        """An empty result opens no statement at all."""
        session = _FakeSession(MICROPHONE_IDS)

        await store_detections(session, [])  # ty: ignore[invalid-argument-type]

        assert session.calls == []

    async def test_only_uncounted_detections_skip_the_upsert(self) -> None:
        """Detections without a species are stored; no rollup statement is sent."""
        session = _FakeSession(MICROPHONE_IDS)

        await store_detections(session, [_detection(NOON, species_id=None)])  # ty: ignore[invalid-argument-type]

        assert session.calls == ["add_all", "flush", "execute"]
