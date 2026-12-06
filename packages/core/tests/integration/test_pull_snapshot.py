"""Integration tests: the Worker Pull looks in a snapshot and writes under the same condition.

``claim_next`` and ``mark_skipped`` find their recordings without the write
lock, then write by id under the condition they found them by. These tests
let another writer commit between the two steps.

Each test gets a station database file of its own in ``tmp_path``; the pull
functions reach it through ``override_engine``.
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.core.database import pull as pull_module
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.pull import claim_next, count_pending, mark_skipped
from silvasonic.core.database.session import (
    create_station_engine,
    get_session,
    override_engine,
    reset_engine,
)
from silvasonic.core.schemas.analysis import AnalysisClaim, AnalysisState
from sqlalchemy import select

ANALYZER = "analyzer"
OTHER = "other"
LOW_RATE = Recording.sample_rate_hz < 96_000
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


async def _microphone() -> uuid.UUID:
    async with get_session() as session:
        microphone = Microphone(
            hardware_id="hw-ultra",
            name="ultra",
            serial_number="sn-ultra",
            model="Test",
            hardware={},
            workspace_name="ultra",
        )
        session.add(microphone)
        await session.commit()
        return microphone.id


async def _recording(
    microphone_id: uuid.UUID,
    index: int,
    *,
    sample_rate_hz: int = 384_000,
    analysis_state: dict[str, Any] | None = None,
) -> uuid.UUID:
    """Add a recording ten seconds after the one before it."""
    async with get_session() as session:
        recording = Recording(
            started_at=NIGHT + timedelta(seconds=10 * index),
            microphone_id=microphone_id,
            raw_path=f"ultra/data/raw/seg_{index:04d}.wav",
            duration_s=10.0,
            sample_rate_hz=sample_rate_hz,
            raw_size_bytes=1,
            analysis_state=analysis_state or {},
        )
        session.add(recording)
        await session.commit()
        return recording.id


async def _state(recording_id: uuid.UUID) -> dict[str, Any]:
    async with get_session() as session:
        result = await session.execute(
            select(Recording.analysis_state).where(Recording.id == recording_id)
        )
        return dict(result.scalar_one())


async def _set_entry(recording_id: uuid.UUID, key: str, entry: dict[str, Any]) -> None:
    """Another writer sets one analyzer's entry and commits."""
    async with get_session() as session:
        row = await session.get(Recording, recording_id)
        assert row is not None
        row.analysis_state = {**row.analysis_state, key: entry}
        await session.commit()


class Interleaved:
    """A ``get_read_session`` after whose first read another writer commits."""

    def __init__(self, write: Callable[[], Awaitable[None]]) -> None:
        """Run *write* once, after the first read session has ended."""
        self._write = write
        self._read = pull_module.get_read_session
        self.reads = 0

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[Any]:
        """The real read session, then the other writer's commit."""
        self.reads += 1
        async with self._read() as session:
            yield session
        if self.reads == 1:
            await self._write()


@pytest.mark.integration
class TestIdlePoll:
    """A poll that finds nothing writes nothing: it waits for no writer and holds none up."""

    async def test_passes_a_held_write_lock(self, station_file: Path) -> None:
        microphone = await _microphone()
        await _recording(microphone, 0, analysis_state={ANALYZER: AnalysisState.done(0).to_json()})
        writer = sqlite3.connect(station_file, isolation_level=None, timeout=0)
        try:
            writer.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            assert await claim_next(ANALYZER) is None
            assert await count_pending(ANALYZER) == 0
            assert await mark_skipped(ANALYZER, "r", where=[LOW_RATE], limit=10) == 0
            # Under the write lock each would wait out the busy timeout (5 s) and fail
            assert time.monotonic() - started < 2.0
        finally:
            writer.execute("ROLLBACK")
            writer.close()


@pytest.mark.integration
class TestClaimAgainstAnotherWriter:
    """The claim is written under the condition the candidate was found by."""

    async def test_a_recording_claimed_since_the_snapshot_is_left(self, station_file: Path) -> None:
        """Another worker claims the candidate between the read and the write: the next is taken."""
        microphone = await _microphone()
        first = await _recording(microphone, 0)
        second = await _recording(microphone, 1)
        claimed_meanwhile = AnalysisClaim.at(datetime.now(UTC)).to_json()
        interleaved = Interleaved(lambda: _set_entry(first, ANALYZER, claimed_meanwhile))

        with patch.object(pull_module, "get_read_session", new=interleaved.session):
            recording = await claim_next(ANALYZER)

        assert recording is not None and recording.id == second
        assert interleaved.reads == 2
        assert (await _state(first))[ANALYZER] == claimed_meanwhile

    async def test_a_recording_changed_but_still_claimable_is_claimed(
        self, station_file: Path
    ) -> None:
        """Another analyzer's result on the candidate does not stop the claim, nor is it lost."""
        microphone = await _microphone()
        first = await _recording(microphone, 0)
        await _recording(microphone, 1)
        other_done = AnalysisState.done(3).to_json()
        interleaved = Interleaved(lambda: _set_entry(first, OTHER, other_done))

        with patch.object(pull_module, "get_read_session", new=interleaved.session):
            recording = await claim_next(ANALYZER)

        assert recording is not None and recording.id == first
        assert interleaved.reads == 1
        state = await _state(first)
        assert state[OTHER] == other_done
        assert state[ANALYZER]["state"] == "running"


@pytest.mark.integration
class TestMarkSkippedAgainstAnotherWriter:
    """Skipping is written under the condition the recordings were found by."""

    async def test_a_recording_handled_since_the_snapshot_keeps_its_entry(
        self, station_file: Path
    ) -> None:
        """A claim written between the read and the write is not overwritten, nor counted."""
        microphone = await _microphone()
        first = await _recording(microphone, 0, sample_rate_hz=48_000)
        second = await _recording(microphone, 1, sample_rate_hz=48_000)
        claimed_meanwhile = AnalysisClaim.at(datetime.now(UTC)).to_json()
        interleaved = Interleaved(lambda: _set_entry(first, ANALYZER, claimed_meanwhile))

        with patch.object(pull_module, "get_read_session", new=interleaved.session):
            marked = await mark_skipped(ANALYZER, "rate", where=[LOW_RATE], limit=10)

        assert marked == 1
        assert interleaved.reads == 1
        assert (await _state(first))[ANALYZER] == claimed_meanwhile
        skipped = (await _state(second))[ANALYZER]
        assert (skipped["state"], skipped["reason"]) == ("skipped", "rate")
