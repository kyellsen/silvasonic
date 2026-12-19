"""Integration tests for the hourly detection rollups (ADR-0037).

Each test gets a database file of its own in ``tmp_path``, created by its
first connection exactly as on a station.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from silvasonic.core.database import rollups
from silvasonic.core.database.models.detections import Detection, DetectionRollup
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.species import Species
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.rollups import store_detections
from silvasonic.core.database.session import create_station_engine
from silvasonic.test_utils.analysis_models import (
    TEST_LABEL_SET,
    TEST_MODEL_ID,
    add_test_model,
    other_test_model,
)
from sqlalchemy import Table, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

NOON = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
BLACKBIRD = "turdus-merula"
GREAT_TIT = "parus-major"

type SessionFactory = async_sessionmaker[AsyncSession]


@pytest.fixture
async def session_factory(tmp_path: Path) -> AsyncIterator[SessionFactory]:
    """Sessions on a new station database file."""
    engine = create_station_engine(tmp_path / "silvasonic.db")
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


async def _seed_recording(session_factory: SessionFactory, name: str = "a") -> Recording:
    """Insert a microphone with one recording, the model and the two species.

    Returns the recording.
    """
    async with session_factory() as session:
        await add_test_model(session)
        for species_id, label in (
            (BLACKBIRD, "Turdus merula_Eurasian Blackbird"),
            (GREAT_TIT, "Parus major_Great Tit"),
        ):
            if await session.get(Species, species_id) is None:
                session.add(
                    Species(
                        id=species_id,
                        analyzer="birdnet",
                        label_set=TEST_LABEL_SET,
                        label=label,
                        scientific_name=label.split("_")[0],
                        common_names={},
                        descriptions={},
                        category="bird",
                    )
                )
        microphone = Microphone(
            hardware_id=f"hw-{name}",
            name=f"Microphone {name}",
            serial_number=f"sn-{name}",
            model="Test",
            hardware={},
        )
        session.add(microphone)
        await session.flush()
        recording = Recording(
            started_at=NOON,
            microphone_id=microphone.id,
            raw_path=f"{name}/data/raw/a.wav",
            duration_s=7200.0,
            sample_rate_hz=48000,
            raw_size_bytes=1,
        )
        session.add(recording)
        await session.commit()
    return recording


def _detection(
    recording_id: uuid.UUID,
    started_at: datetime,
    species_id: str | None = BLACKBIRD,
    model_id: str = TEST_MODEL_ID,
    confidence: float = 0.9,
) -> Detection:
    return Detection(
        recording_id=recording_id,
        analyzer="birdnet",
        model_id=model_id,
        started_at=started_at,
        ended_at=started_at + timedelta(seconds=3),
        label="as reported",
        species_id=species_id,
        confidence=confidence,
        details={},
    )


async def _store(session_factory: SessionFactory, detections: list[Detection]) -> None:
    """Write detections the way an analyzer does: one short transaction."""
    async with session_factory() as session:
        await store_detections(session, detections)
        await session.commit()


async def _rollups(session_factory: SessionFactory) -> list[tuple[datetime, uuid.UUID, str, int]]:
    async with session_factory() as session:
        rows = await session.execute(
            select(DetectionRollup).order_by(
                DetectionRollup.hour_started_at,
                DetectionRollup.microphone_id,
                DetectionRollup.species_id,
            )
        )
        return [
            (r.hour_started_at, r.microphone_id, r.species_id, r.detection_count)
            for r in rows.scalars()
        ]


async def _detection_count(session_factory: SessionFactory) -> int:
    async with session_factory() as session:
        return (await session.execute(select(func.count()).select_from(Detection))).scalar_one()


@pytest.mark.integration
class TestDetectionRollups:
    """Detections and their hourly counts are written together."""

    async def test_detections_of_one_hour_give_one_row(
        self, session_factory: SessionFactory
    ) -> None:
        """N detections in one hour are one rollup row with count N."""
        recording = await _seed_recording(session_factory)
        detections = [
            _detection(recording.id, NOON + timedelta(minutes=9 * i, seconds=i)) for i in range(7)
        ]

        await _store(session_factory, detections)

        assert await _detection_count(session_factory) == 7
        assert await _rollups(session_factory) == [(NOON, recording.microphone_id, BLACKBIRD, 7)]

    async def test_two_hours_give_two_rows(self, session_factory: SessionFactory) -> None:
        """The hour boundary splits the count, to the microsecond."""
        recording = await _seed_recording(session_factory)
        next_hour = NOON + timedelta(hours=1)

        await _store(
            session_factory,
            [
                _detection(recording.id, NOON),
                _detection(recording.id, next_hour - timedelta(microseconds=1)),
                _detection(recording.id, next_hour),
            ],
        )

        assert await _rollups(session_factory) == [
            (NOON, recording.microphone_id, BLACKBIRD, 2),
            (next_hour, recording.microphone_id, BLACKBIRD, 1),
        ]

    async def test_later_write_raises_the_counter(self, session_factory: SessionFactory) -> None:
        """A second transaction in the same hour adds to the row instead of adding a row."""
        recording = await _seed_recording(session_factory)

        await _store(session_factory, [_detection(recording.id, NOON)])
        await _store(
            session_factory,
            [_detection(recording.id, NOON + timedelta(minutes=m)) for m in (5, 10, 15)],
        )

        assert await _detection_count(session_factory) == 4
        assert await _rollups(session_factory) == [(NOON, recording.microphone_id, BLACKBIRD, 4)]

    async def test_species_and_microphones_are_counted_apart(
        self, session_factory: SessionFactory
    ) -> None:
        """One row per species and per microphone within the same hour."""
        first = await _seed_recording(session_factory, "a")
        second = await _seed_recording(session_factory, "b")

        await _store(
            session_factory,
            [
                _detection(first.id, NOON),
                _detection(first.id, NOON, GREAT_TIT),
                _detection(first.id, NOON + timedelta(seconds=3), GREAT_TIT),
                _detection(second.id, NOON),
            ],
        )

        # Microphone ids are UUIDv7: the first one made sorts first
        assert await _rollups(session_factory) == [
            (NOON, first.microphone_id, GREAT_TIT, 2),
            (NOON, first.microphone_id, BLACKBIRD, 1),
            (NOON, second.microphone_id, BLACKBIRD, 1),
        ]

    async def test_models_are_counted_apart(self, session_factory: SessionFactory) -> None:
        """Two models reporting one species in one hour keep a row each (ADR-0046)."""
        recording = await _seed_recording(session_factory)
        second = other_test_model()
        async with session_factory() as session:
            await add_test_model(session, second)
            await session.commit()

        await _store(
            session_factory,
            [
                _detection(recording.id, NOON),
                _detection(recording.id, NOON + timedelta(seconds=3)),
                _detection(recording.id, NOON, model_id=second.id),
            ],
        )

        async with session_factory() as session:
            rows = await session.execute(
                select(DetectionRollup.model_id, DetectionRollup.detection_count)
            )
            counts = {model_id: count for model_id, count in rows}
        assert counts == {TEST_MODEL_ID: 2, second.id: 1}

    async def test_clock_states_and_bands_are_counted_apart(
        self, session_factory: SessionFactory
    ) -> None:
        """The recording's clock state and each tenth of the confidence keep a row."""
        synced = await _seed_recording(session_factory, "a")
        unsynced = await _seed_recording(session_factory, "b")
        async with session_factory() as session:
            recording = await session.get(Recording, unsynced.id)
            assert recording is not None
            recording.clock_synced = False
            await session.commit()

        await _store(
            session_factory,
            [
                _detection(synced.id, NOON, confidence=0.71),
                _detection(synced.id, NOON + timedelta(seconds=3), confidence=0.79),
                _detection(synced.id, NOON + timedelta(seconds=6), confidence=1.0),
                _detection(unsynced.id, NOON, confidence=0.7),
            ],
        )

        async with session_factory() as session:
            rows = await session.execute(
                select(
                    DetectionRollup.microphone_id,
                    DetectionRollup.clock_synced,
                    DetectionRollup.confidence_band,
                    DetectionRollup.detection_count,
                )
            )
            counts = {(m, c, b): n for m, c, b, n in rows}
        assert counts == {
            (synced.microphone_id, True, 7): 2,
            (synced.microphone_id, True, 9): 1,
            (unsynced.microphone_id, False, 7): 1,
        }

    async def test_unregistered_model_is_refused(self, session_factory: SessionFactory) -> None:
        """A detection must name a model the station has a row for.

        The detection has no species, so no rollup row is written: it is the
        ``detections`` table itself that refuses.
        """
        recording = await _seed_recording(session_factory)

        with pytest.raises(IntegrityError, match="FOREIGN KEY"):
            await _store(
                session_factory,
                [_detection(recording.id, NOON, None, model_id="never-registered")],
            )

        assert await _detection_count(session_factory) == 0

    async def test_rollup_of_an_unregistered_model_is_refused(
        self, session_factory: SessionFactory
    ) -> None:
        """A counter must name a model the station has a row for, too."""
        recording = await _seed_recording(session_factory)

        with pytest.raises(IntegrityError, match="FOREIGN KEY"):
            async with session_factory() as session:
                connection = await session.connection()
                await connection.exec_driver_sql(
                    "INSERT INTO detection_rollups (hour_started_at, microphone_id, "
                    "species_id, model_id, clock_synced, confidence_band, detection_count) "
                    "VALUES (?, ?, ?, 'never-registered', 1, 9, 1)",
                    (1_777_636_800_000_000, recording.microphone_id.hex, BLACKBIRD),
                )
                await session.commit()

        assert await _rollups(session_factory) == []

    async def test_detection_without_species_is_stored_but_not_counted(
        self, session_factory: SessionFactory
    ) -> None:
        """A rollup row needs a species; the detection itself is kept."""
        recording = await _seed_recording(session_factory)

        await _store(session_factory, [_detection(recording.id, NOON, None)])

        assert await _detection_count(session_factory) == 1
        assert await _rollups(session_factory) == []

    async def test_refused_detection_leaves_no_rollup(
        self, session_factory: SessionFactory
    ) -> None:
        """When the detection insert fails, neither detections nor counts are written.

        The batch holds valid detections and one the database refuses (its
        recording does not exist).  A counter written earlier keeps its value.
        """
        recording = await _seed_recording(session_factory)
        await _store(session_factory, [_detection(recording.id, NOON)])
        batch = [
            _detection(recording.id, NOON + timedelta(minutes=1)),
            _detection(recording.id, NOON + timedelta(hours=1)),
            _detection(uuid.uuid4(), NOON + timedelta(minutes=2)),
        ]

        with pytest.raises(IntegrityError):
            async with session_factory() as session:
                await store_detections(session, batch)
                await session.commit()

        assert await _detection_count(session_factory) == 1
        assert await _rollups(session_factory) == [(NOON, recording.microphone_id, BLACKBIRD, 1)]

    async def test_rollback_after_the_count_takes_both(
        self, session_factory: SessionFactory
    ) -> None:
        """Detections and counts share one transaction: a later failure undoes both."""
        recording = await _seed_recording(session_factory)

        async with session_factory() as session:
            await store_detections(session, [_detection(recording.id, NOON)])
            # Both are visible inside the transaction ...
            assert (
                await session.execute(select(func.count()).select_from(DetectionRollup))
            ).scalar_one() == 1
            await session.rollback()

        # ... and gone with it.
        assert await _detection_count(session_factory) == 0
        assert await _rollups(session_factory) == []

    async def test_refused_count_takes_the_detections_with_it(
        self, session_factory: SessionFactory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When the rollup cannot be written, the detections are not kept either.

        The detections are valid and already inserted when the rollup
        statement fails; here the table refuses a count of zero.
        """
        recording = await _seed_recording(session_factory)
        monkeypatch.setattr(
            rollups,
            "count_detections",
            lambda detections, recordings: {
                (NOON, recording.microphone_id, BLACKBIRD, TEST_MODEL_ID, True, 9): 0
            },
        )

        with pytest.raises(IntegrityError, match="CHECK constraint failed"):
            await _store(session_factory, [_detection(recording.id, NOON)])

        assert await _detection_count(session_factory) == 0
        assert await _rollups(session_factory) == []

    async def test_rollups_outlive_their_detections(self, session_factory: SessionFactory) -> None:
        """Deleting old detections, as retention will, leaves the statistics."""
        recording = await _seed_recording(session_factory)
        await _store(
            session_factory,
            [_detection(recording.id, NOON + timedelta(minutes=m)) for m in range(3)],
        )

        async with session_factory() as session:
            await session.execute(delete(Detection))
            await session.execute(delete(Recording))
            await session.commit()

        assert await _detection_count(session_factory) == 0
        assert await _rollups(session_factory) == [(NOON, recording.microphone_id, BLACKBIRD, 3)]

    async def test_seam_detection_after_small_correction_is_never_falsely_shifted(
        self, session_factory: SessionFactory
    ) -> None:
        """A BirdNET seam detection (-1.5 s) claimed after a +5 s correction must not shift."""
        recording = await _seed_recording(session_factory, name="seam-after-corr")
        orig = datetime(2026, 12, 17, 22, 28, 47, tzinfo=UTC)
        corr = orig + timedelta(seconds=5)
        async with session_factory() as session:
            rec = await session.get(Recording, recording.id)
            assert rec is not None
            rec.original_started_at = orig
            rec.started_at = corr
            rec.duration_s = 10.0
            rec.clock_synced = False
            rec.time_quality = "corrected"
            await session.commit()

        # BirdNET claimed after correction (corr) and found a call in the 1.5 s seam window.
        seam_start = corr - timedelta(seconds=1.5)
        det = _detection(recording.id, seam_start)
        async with session_factory() as session:
            await store_detections(session, [det], recording_started_at=corr)
            await session.commit()

        # Calling store_detections with recording_started_at=None also never guesses/shifts.
        det_direct = _detection(recording.id, seam_start)
        await _store(session_factory, [det_direct])

        async with session_factory() as session:
            stored = (
                (await session.execute(select(Detection).order_by(Detection.id))).scalars().all()
            )
        assert len(stored) == 2
        for row in stored:
            assert row.started_at == seam_start
            assert row.ended_at == seam_start + timedelta(seconds=3)

    async def test_mid_segment_stale_detection_with_small_offset_shifts_by_exact_delta(
        self, session_factory: SessionFactory
    ) -> None:
        """A stale-claim mid-segment detection shifts even when |offset| < duration_s."""
        recording = await _seed_recording(session_factory, name="mid-stale-small-offset")
        orig = datetime(2026, 12, 17, 22, 59, 56, tzinfo=UTC)
        corr = orig + timedelta(seconds=2)
        async with session_factory() as session:
            rec = await session.get(Recording, recording.id)
            assert rec is not None
            rec.original_started_at = orig
            rec.started_at = corr
            rec.duration_s = 10.0
            rec.clock_synced = False
            rec.time_quality = "corrected"
            await session.commit()

        # Analyzer claimed before re-anchor (orig) and built a detection at +3..+6 s
        # (22:59:59 -> shifts +2 s to 23:00:01, crossing the UTC hour boundary!).
        stale_start = orig + timedelta(seconds=3)
        det = _detection(recording.id, stale_start)
        async with session_factory() as session:
            await store_detections(session, [det], recording_started_at=orig)
            await session.commit()

        async with session_factory() as session:
            stored = (await session.execute(select(Detection))).scalar_one()
        assert stored.started_at == corr + timedelta(seconds=3)
        assert stored.ended_at == corr + timedelta(seconds=6)
        assert await _rollups(session_factory) == [
            (datetime(2026, 12, 17, 23, 0, 0, tzinfo=UTC), recording.microphone_id, BLACKBIRD, 1)
        ]


@pytest.mark.integration
class TestDetectionRollupsTable:
    """``schema.sql`` and the ORM model describe the same table."""

    async def test_columns_match_the_model(self, session_factory: SessionFactory) -> None:
        """Same columns, same key order, STRICT and without a rowid."""
        async with session_factory() as session:
            connection = await session.connection()
            info = (
                (await connection.exec_driver_sql("PRAGMA table_info(detection_rollups)"))
                .mappings()
                .all()
            )
            ddl = (
                await connection.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE name = 'detection_rollups'"
                )
            ).scalar_one()

        table = DetectionRollup.__table__
        assert isinstance(table, Table)
        assert [row["name"] for row in info] == [column.name for column in table.columns]
        # table_info numbers the primary key columns from 1, in key order
        key = [row["name"] for row in sorted((r for r in info if r["pk"]), key=lambda r: r["pk"])]
        assert key == [column.name for column in table.primary_key.columns]
        assert all(row["notnull"] == 1 for row in info), "every column is NOT NULL"
        assert "STRICT, WITHOUT ROWID" in ddl

    @pytest.mark.parametrize(
        ("hour_us", "count"),
        [
            pytest.param(1_777_636_800_000_001, 1, id="not-a-full-hour"),
            pytest.param(1_777_636_800_000_000, 0, id="empty-counter"),
        ],
    )
    async def test_checks_refuse_impossible_rows(
        self, session_factory: SessionFactory, hour_us: int, count: int
    ) -> None:
        """A row is a full UTC hour with at least one detection."""
        recording = await _seed_recording(session_factory)

        with pytest.raises(IntegrityError, match="CHECK constraint failed"):
            async with session_factory() as session:
                connection = await session.connection()
                await connection.exec_driver_sql(
                    "INSERT INTO detection_rollups (hour_started_at, microphone_id, "
                    "species_id, model_id, clock_synced, confidence_band, detection_count) "
                    "VALUES (?, ?, ?, ?, 1, 9, ?)",
                    (hour_us, recording.microphone_id.hex, BLACKBIRD, TEST_MODEL_ID, count),
                )
