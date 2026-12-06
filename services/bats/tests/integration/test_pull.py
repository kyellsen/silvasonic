"""Integration tests for the Worker Pull statements against a real station database."""

from __future__ import annotations

import asyncio
import sqlite3
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.bats.model import MODEL_INFO
from silvasonic.bats.service import register_model
from silvasonic.bats.species import label_species_id, register_species
from silvasonic.core.database import pull as pull_module
from silvasonic.core.database.models.detections import Detection, DetectionRollup
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.pull import (
    MAX_ATTEMPTS,
    claim_attempt,
    claim_next,
    count_pending,
    finish,
    mark_skipped,
)
from silvasonic.core.database.session import get_session
from silvasonic.core.schemas.analysis import CLAIM_LEASE, AnalysisClaim, AnalysisState
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

ANALYZER = "bats"
ULTRASONIC = Recording.sample_rate_hz == 384_000
NOT_ULTRASONIC = Recording.sample_rate_hz != 384_000
PIPISTRELLE = "Pipistrellus pipistrellus"

BIRDNET_DONE = {
    "birdnet": {
        "state": "done",
        "reason": None,
        "finished_at": "2027-04-12T20:00:11Z",
        "detection_count": 0,
    }
}


def _claimed(age: timedelta) -> dict[str, Any]:
    return {ANALYZER: AnalysisClaim.at(datetime.now(UTC) - age).to_json()}


def _detection(
    recording_id: uuid.UUID, started_at: datetime, label: str = PIPISTRELLE
) -> Detection:
    return Detection(
        recording_id=recording_id,
        analyzer=ANALYZER,
        model_id=MODEL_INFO.id,
        started_at=started_at,
        ended_at=started_at + timedelta(seconds=1.024),
        label=label,
        species_id=label_species_id(label),
        confidence=0.9,
        details={},
    )


async def _count(model: Any) -> int:
    async with get_session() as session:
        return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


@pytest.mark.integration
class TestClaim:
    """Claiming the next recording."""

    async def test_oldest_first_one_at_a_time(self, station: Any) -> None:
        mic = await station.microphone("ultra")
        first = await station.recording(mic)
        second = await station.recording(mic)

        claimed = await claim_next(ANALYZER)
        assert claimed is not None and claimed.id == first
        assert (await station.state(first))[ANALYZER]["state"] == "running"
        assert ANALYZER not in await station.state(second)

        claimed = await claim_next(ANALYZER)
        assert claimed is not None and claimed.id == second
        assert await claim_next(ANALYZER) is None

    async def test_newest_first(self, station: Any) -> None:
        mic = await station.microphone("ultra")
        await station.recording(mic)
        newest = await station.recording(mic)
        claimed = await claim_next(ANALYZER, newest_first=True)
        assert claimed is not None and claimed.id == newest

    async def test_condition_selects_the_recordings(self, station: Any) -> None:
        """Only 384 kHz recordings are claimed, however old the others are."""
        birds = await station.microphone("birds")
        ultra = await station.microphone("ultra")
        await station.recording(birds, sample_rate_hz=48_000)
        ultrasonic = await station.recording(ultra)

        claimed = await claim_next(ANALYZER, where=[ULTRASONIC])
        assert claimed is not None and claimed.id == ultrasonic
        assert await claim_next(ANALYZER, where=[ULTRASONIC]) is None

    async def test_recording_gone_from_disk_is_not_claimed(self, station: Any) -> None:
        mic = await station.microphone("ultra")
        await station.recording(mic, deleted=True)
        assert await claim_next(ANALYZER) is None

    async def test_other_analyzers_do_not_matter(self, station: Any) -> None:
        """A recording BirdNET has finished still waits for the bat worker."""
        mic = await station.microphone("ultra")
        recording = await station.recording(mic, analysis_state=BIRDNET_DONE)

        claimed = await claim_next(ANALYZER)
        assert claimed is not None and claimed.id == recording
        state = await station.state(recording)
        assert state["birdnet"] == BIRDNET_DONE["birdnet"]
        assert state[ANALYZER]["state"] == "running"

    async def test_handled_recording_is_not_claimed_again(self, station: Any) -> None:
        mic = await station.microphone("ultra")
        for state in (AnalysisState.done(0), AnalysisState.failed(), AnalysisState.skipped("x")):
            await station.recording(mic, analysis_state={ANALYZER: state.to_json()})
        assert await claim_next(ANALYZER) is None

    async def test_fresh_claim_is_respected(self, station: Any) -> None:
        mic = await station.microphone("ultra")
        await station.recording(mic, analysis_state=_claimed(CLAIM_LEASE - timedelta(minutes=1)))
        assert await claim_next(ANALYZER) is None

    async def test_stale_claim_is_taken_over(self, station: Any) -> None:
        """A worker that died leaves its claim; after the lease another takes it."""
        mic = await station.microphone("ultra")
        recording = await station.recording(
            mic, analysis_state=_claimed(CLAIM_LEASE + timedelta(minutes=1))
        )
        claimed = await claim_next(ANALYZER)
        assert claimed is not None and claimed.id == recording
        # The new claim is fresh: nobody takes it a second time
        assert await claim_next(ANALYZER) is None

    async def test_takeovers_are_counted(self, station: Any) -> None:
        """Each claim of a recording is one attempt more than the claim it replaced."""
        mic = await station.microphone("ultra")
        recording = await station.recording(mic)
        stale = CLAIM_LEASE + timedelta(minutes=1)

        attempts = []
        for _ in range(MAX_ATTEMPTS + 1):
            claimed = await claim_next(ANALYZER)
            assert claimed is not None and claimed.id == recording
            attempts.append(claim_attempt(claimed.analysis_state, ANALYZER))
            # The worker dies: its claim grows old
            async with get_session() as session:
                row = await session.get(Recording, recording)
                assert row is not None
                entry = dict(row.analysis_state[ANALYZER])
                entry["claimed_at"] = AnalysisClaim.timestamp(datetime.now(UTC) - stale)
                row.analysis_state = {**row.analysis_state, ANALYZER: entry}
                await session.commit()
        assert attempts == [1, 2, 3, 4]

    async def test_counted_claim_is_still_a_claim(self, station: Any) -> None:
        """Readers of a claim (Station API, Janitor) see what they saw before."""
        mic = await station.microphone("ultra")
        await station.recording(mic, analysis_state=BIRDNET_DONE)
        claimed = await claim_next(ANALYZER)
        assert claimed is not None
        assert AnalysisClaim.model_validate(claimed.analysis_state[ANALYZER]).state == "running"
        assert claimed.analysis_state["birdnet"] == BIRDNET_DONE["birdnet"]

    async def test_claim_without_a_counter_is_the_first_attempt(self, station: Any) -> None:
        """A claim written before attempts were counted."""
        mic = await station.microphone("ultra")
        await station.recording(mic, analysis_state=_claimed(CLAIM_LEASE + timedelta(minutes=1)))
        claimed = await claim_next(ANALYZER)
        assert claimed is not None
        assert claim_attempt(claimed.analysis_state, ANALYZER) == 2

    async def test_two_workers_never_claim_the_same_recording(self, station: Any) -> None:
        mic = await station.microphone("ultra")
        ids = {await station.recording(mic) for _ in range(6)}

        claims = await asyncio.gather(*(claim_next(ANALYZER) for _ in range(8)))
        claimed = [recording.id for recording in claims if recording is not None]
        assert len(claimed) == 6
        assert set(claimed) == ids


@pytest.mark.integration
class TestIdlePoll:
    """A poll that finds nothing writes nothing: it waits for no writer and holds none up."""

    async def test_passes_a_held_write_lock(self, station: Any, station_db: Path) -> None:
        ultra = await station.microphone("ultra")
        await station.recording(ultra, analysis_state={ANALYZER: AnalysisState.done(0).to_json()})
        writer = sqlite3.connect(station_db, isolation_level=None, timeout=0)
        try:
            writer.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            assert await claim_next(ANALYZER) is None
            assert await count_pending(ANALYZER) == 0
            assert await mark_skipped(ANALYZER, "r", where=[NOT_ULTRASONIC], limit=10) == 0
            # Under the write lock each would wait out the busy timeout (5 s) and fail
            assert time.monotonic() - started < 2.0
        finally:
            writer.execute("ROLLBACK")
            writer.close()

    async def test_a_recording_claimed_since_the_snapshot_is_left(self, station: Any) -> None:
        """The claim is written under the condition it was found by; the next one is taken."""
        mic = await station.microphone("ultra")
        first = await station.recording(mic)
        second = await station.recording(mic)
        claimed_meanwhile = AnalysisClaim.at(datetime.now(UTC)).to_json()
        real_read = pull_module.get_read_session
        reads = 0

        @asynccontextmanager
        async def read_then_claim() -> AsyncGenerator[Any]:
            nonlocal reads
            reads += 1
            async with real_read() as session:
                yield session
            if reads == 1:
                # Another worker claims the candidate between the read and the write
                async with get_session() as session:
                    await session.execute(
                        update(Recording)
                        .where(Recording.id == first)
                        .values(analysis_state={ANALYZER: claimed_meanwhile})
                    )
                    await session.commit()

        with patch.object(pull_module, "get_read_session", new=read_then_claim):
            recording = await claim_next(ANALYZER)
        assert recording is not None and recording.id == second
        assert reads == 2
        assert (await station.state(first))[ANALYZER] == claimed_meanwhile


@pytest.mark.integration
class TestMarkSkipped:
    """Marking recordings the analyzer will never analyse."""

    async def test_marks_with_the_reason(self, station: Any) -> None:
        birds = await station.microphone("birds")
        ultra = await station.microphone("ultra")
        bird = await station.recording(birds, sample_rate_hz=48_000, analysis_state=BIRDNET_DONE)
        ultrasonic = await station.recording(ultra)

        marked = await mark_skipped(
            ANALYZER, "sample_rate_unsupported", where=[NOT_ULTRASONIC], limit=100
        )
        assert marked == 1

        state = await station.state(bird)
        entry = AnalysisState.model_validate(state[ANALYZER])
        assert (entry.state, entry.reason) == ("skipped", "sample_rate_unsupported")
        assert entry.detection_count is None
        assert state["birdnet"] == BIRDNET_DONE["birdnet"], "other entries stay as they are"
        assert ANALYZER not in await station.state(ultrasonic)

    async def test_batch_limit(self, station: Any) -> None:
        birds = await station.microphone("birds")
        for _ in range(5):
            await station.recording(birds, sample_rate_hz=48_000)

        assert await mark_skipped(ANALYZER, "r", where=[NOT_ULTRASONIC], limit=2) == 2
        assert await mark_skipped(ANALYZER, "r", where=[NOT_ULTRASONIC], limit=2) == 2
        assert await mark_skipped(ANALYZER, "r", where=[NOT_ULTRASONIC], limit=2) == 1
        assert await mark_skipped(ANALYZER, "r", where=[NOT_ULTRASONIC], limit=2) == 0

    async def test_oldest_first(self, station: Any) -> None:
        birds = await station.microphone("birds")
        oldest = await station.recording(birds, sample_rate_hz=48_000)
        newer = await station.recording(birds, sample_rate_hz=48_000)
        await mark_skipped(ANALYZER, "r", where=[NOT_ULTRASONIC], limit=1)
        assert ANALYZER in await station.state(oldest)
        assert ANALYZER not in await station.state(newer)

    async def test_handled_and_deleted_recordings_are_left_alone(self, station: Any) -> None:
        birds = await station.microphone("birds")
        done = await station.recording(
            birds, sample_rate_hz=48_000, analysis_state={ANALYZER: AnalysisState.done(2).to_json()}
        )
        claimed = await station.recording(
            birds, sample_rate_hz=48_000, analysis_state=_claimed(timedelta(seconds=1))
        )
        deleted = await station.recording(birds, sample_rate_hz=48_000, deleted=True)

        assert await mark_skipped(ANALYZER, "r", where=[NOT_ULTRASONIC], limit=10) == 0
        assert (await station.state(done))[ANALYZER]["state"] == "done"
        assert (await station.state(claimed))[ANALYZER]["state"] == "running"
        assert ANALYZER not in await station.state(deleted)


@pytest.mark.integration
class TestCountPending:
    """The backlog."""

    async def test_counts_unhandled_recordings_on_disk(self, station: Any) -> None:
        birds = await station.microphone("birds")
        ultra = await station.microphone("ultra")
        await station.recording(ultra)
        await station.recording(ultra, analysis_state=BIRDNET_DONE)
        await station.recording(ultra, analysis_state={ANALYZER: AnalysisState.done(0).to_json()})
        await station.recording(ultra, analysis_state=_claimed(timedelta(seconds=1)))
        await station.recording(ultra, deleted=True)
        await station.recording(birds, sample_rate_hz=48_000)

        assert await count_pending(ANALYZER) == 3
        assert await count_pending(ANALYZER, where=[ULTRASONIC]) == 2


@pytest.mark.integration
class TestFinish:
    """Result, detections and their hourly counts in one transaction."""

    async def test_done_with_detections_and_rollups(self, station: Any) -> None:
        await register_model(MODEL_INFO)
        await register_species({PIPISTRELLE})
        mic = await station.microphone("ultra")
        recording_id = await station.recording(mic, analysis_state=BIRDNET_DONE)
        claimed = await claim_next(ANALYZER)
        assert claimed is not None

        detections = [
            _detection(recording_id, claimed.started_at + timedelta(seconds=1)),
            _detection(recording_id, claimed.started_at + timedelta(seconds=6)),
        ]
        await finish(ANALYZER, recording_id, AnalysisState.done(2), detections)

        state = await station.state(recording_id)
        assert state[ANALYZER]["state"] == "done"
        assert state[ANALYZER]["detection_count"] == 2
        assert state["birdnet"] == BIRDNET_DONE["birdnet"]
        assert await _count(Detection) == 2

        async with get_session() as session:
            rollup = (await session.execute(select(DetectionRollup))).scalar_one()
        assert rollup.microphone_id == mic
        assert rollup.species_id == "pipistrellus-pipistrellus"
        assert rollup.model_id == "bsg-bat-0-21-42f209d0"
        assert rollup.detection_count == 2
        assert rollup.hour_started_at == claimed.started_at.replace(minute=0, second=0)

    async def test_done_without_detections(self, station: Any) -> None:
        mic = await station.microphone("ultra")
        recording_id = await station.recording(mic)
        await claim_next(ANALYZER)
        await finish(ANALYZER, recording_id, AnalysisState.done(0))

        entry = (await station.state(recording_id))[ANALYZER]
        assert (entry["state"], entry["detection_count"]) == ("done", 0)
        assert await _count(Detection) == 0
        assert await _count(DetectionRollup) == 0

    async def test_all_or_nothing(self, station: Any) -> None:
        """A detection the database refuses takes state and counts with it."""
        await register_model(MODEL_INFO)
        await register_species({PIPISTRELLE})
        mic = await station.microphone("ultra")
        recording_id = await station.recording(mic)
        claimed = await claim_next(ANALYZER)
        assert claimed is not None

        good = _detection(recording_id, claimed.started_at)
        # No species row for this label: the foreign key refuses the detection
        bad = _detection(recording_id, claimed.started_at, label="Myotis myotis")
        with pytest.raises(IntegrityError):
            await finish(ANALYZER, recording_id, AnalysisState.done(2), [good, bad])

        assert (await station.state(recording_id))[ANALYZER]["state"] == "running"
        assert await _count(Detection) == 0
        assert await _count(DetectionRollup) == 0

    async def test_failed_and_skipped(self, station: Any) -> None:
        mic = await station.microphone("ultra")
        failed = await station.recording(mic)
        skipped = await station.recording(mic)
        await finish(ANALYZER, failed, AnalysisState.failed("file_missing"))
        await finish(ANALYZER, skipped, AnalysisState.skipped("sample_rate_unsupported"))

        entry = (await station.state(failed))[ANALYZER]
        assert (entry["state"], entry["reason"]) == ("failed", "file_missing")
        entry = (await station.state(skipped))[ANALYZER]
        assert (entry["state"], entry["reason"]) == ("skipped", "sample_rate_unsupported")
