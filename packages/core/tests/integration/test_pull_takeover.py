"""Integration tests: after a takeover only the claim stored writes.

A worker that outlives ``CLAIM_LEASE`` still finishes its analysis while a
second worker analyses the same recording again. ``finish`` and ``release``
write only under the caller's own claim (``claimed_at``), so the late one
stores nothing: no detections, no rollup counts, no entry.

Each test gets a station database file of its own in ``tmp_path``; the pull
functions reach it through ``override_engine``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.database.models.detections import Detection, DetectionRollup
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.species import Species
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.pull import (
    ClaimLostError,
    claim_attempt,
    claim_next,
    claim_stamp,
    finish,
    release,
)
from silvasonic.core.database.session import (
    create_station_engine,
    get_session,
    override_engine,
    reset_engine,
)
from silvasonic.core.schemas.analysis import CLAIM_LEASE, AnalysisClaim, AnalysisState
from silvasonic.test_utils.analysis_models import TEST_LABEL_SET, TEST_MODEL_ID, add_test_model
from sqlalchemy import func, select

#: The test model's analyzer: a detection names it with the model.
ANALYZER = "birdnet"
BLACKBIRD = "turdus-merula"
NIGHT = datetime(2027, 4, 12, 20, 0, 0, tzinfo=UTC)


@pytest.fixture
async def station_file(tmp_path: Path) -> AsyncIterator[Path]:
    """A new station database file, the one the pull functions write to."""
    path = tmp_path / "silvasonic.db"
    engine = create_station_engine(path)
    override_engine(engine)
    try:
        yield path
    finally:
        reset_engine()
        await engine.dispose()


async def _seed() -> uuid.UUID:
    """The model, one species and one recording whose claim ran out.

    Returns:
        The recording's id.
    """
    stale = AnalysisClaim.at(datetime.now(UTC) - CLAIM_LEASE - timedelta(minutes=1))
    async with get_session() as session:
        await add_test_model(session)
        session.add(
            Species(
                id=BLACKBIRD,
                analyzer=ANALYZER,
                label_set=TEST_LABEL_SET,
                label="Turdus merula_Eurasian Blackbird",
                scientific_name="Turdus merula",
                common_names={},
                descriptions={},
                category="bird",
            )
        )
        microphone = Microphone(
            hardware_id="hw-mic",
            name="mic",
            serial_number="sn-mic",
            model="Test",
            hardware={},
            workspace_name="mic",
        )
        session.add(microphone)
        await session.flush()
        recording = Recording(
            started_at=NIGHT,
            microphone_id=microphone.id,
            raw_path="mic/data/raw/seg_0000.wav",
            duration_s=10.0,
            sample_rate_hz=48_000,
            raw_size_bytes=1,
            analysis_state={ANALYZER: stale.to_json()},
        )
        session.add(recording)
        await session.commit()
        return recording.id


def _detection(recording_id: uuid.UUID) -> Detection:
    return Detection(
        recording_id=recording_id,
        analyzer=ANALYZER,
        model_id=TEST_MODEL_ID,
        started_at=NIGHT + timedelta(seconds=3),
        ended_at=NIGHT + timedelta(seconds=6),
        label="Turdus merula_Eurasian Blackbird",
        species_id=BLACKBIRD,
        confidence=0.8,
        details={},
    )


async def _stored(recording_id: uuid.UUID) -> tuple[dict[str, Any], int, list[int]]:
    """The analyzer's entry, the detections and the rollup counts, as committed."""
    async with get_session() as session:
        row = await session.get(Recording, recording_id)
        detections = (
            await session.execute(select(func.count()).select_from(Detection))
        ).scalar_one()
        counts = (await session.execute(select(DetectionRollup.detection_count))).scalars()
        assert row is not None
        return dict(row.analysis_state[ANALYZER]), detections, list(counts)


@pytest.mark.integration
class TestTakenOverClaim:
    """Worker A's claim ran out and worker B took the recording over."""

    async def _take_over(self, station_file: Path) -> tuple[uuid.UUID, str, Recording]:
        """Seed the recording under A's old claim and let B claim it.

        Returns:
            The recording's id, A's stamp and B's recording as claimed.
        """
        recording_id = await _seed()
        (a_entry, _, _) = await _stored(recording_id)
        b = await claim_next(ANALYZER)
        assert b is not None and b.id == recording_id
        assert claim_attempt(b.analysis_state, ANALYZER) == 2
        return recording_id, a_entry["claimed_at"], b

    async def test_the_second_finish_writes_nothing(self, station_file: Path) -> None:
        """B stores first; A's finish later stores no detections, no counts and no entry."""
        recording_id, a_stamp, b = await self._take_over(station_file)
        await finish(
            ANALYZER,
            recording_id,
            AnalysisState.done(1),
            [_detection(recording_id)],
            claimed_at=claim_stamp(b.analysis_state, ANALYZER),
        )
        stored_by_b = await _stored(recording_id)

        with pytest.raises(ClaimLostError):
            await finish(
                ANALYZER,
                recording_id,
                AnalysisState.failed(),
                [_detection(recording_id)],
                claimed_at=a_stamp,
            )

        assert await _stored(recording_id) == stored_by_b
        entry, detections, counts = stored_by_b
        assert (entry["state"], entry["detection_count"]) == ("done", 1)
        assert (detections, counts) == (1, [1])

    async def test_a_finish_after_the_takeover_leaves_the_claim_to_its_holder(
        self, station_file: Path
    ) -> None:
        """A finishes before B: nothing stored, B's claim stays, and B stores once."""
        recording_id, a_stamp, b = await self._take_over(station_file)
        claimed_by_b = await _stored(recording_id)

        with pytest.raises(ClaimLostError):
            await finish(
                ANALYZER,
                recording_id,
                AnalysisState.done(1),
                [_detection(recording_id)],
                claimed_at=a_stamp,
            )

        assert await _stored(recording_id) == claimed_by_b
        await finish(
            ANALYZER,
            recording_id,
            AnalysisState.done(1),
            [_detection(recording_id)],
            claimed_at=claim_stamp(b.analysis_state, ANALYZER),
        )
        entry, detections, counts = await _stored(recording_id)
        assert (entry["state"], detections, counts) == ("done", 1, [1])

    async def test_a_stale_release_leaves_the_successors_claim(self, station_file: Path) -> None:
        """A's release after the takeover changes nothing; B's own release still works."""
        recording_id, a_stamp, b = await self._take_over(station_file)
        claimed_by_b = await _stored(recording_id)

        with pytest.raises(ClaimLostError):
            await release(ANALYZER, recording_id, claimed_at=a_stamp)

        assert await _stored(recording_id) == claimed_by_b
        await release(ANALYZER, recording_id, claimed_at=claim_stamp(b.analysis_state, ANALYZER))
        entry, _, _ = await _stored(recording_id)
        assert entry["released"] is True
        assert entry["claimed_at"] < claimed_by_b[0]["claimed_at"]
