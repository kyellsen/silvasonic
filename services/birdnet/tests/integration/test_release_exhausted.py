"""Another model tries the recordings an earlier one gave up (attempts_exhausted).

``silvasonic.core.database.pull.release_exhausted`` against SQLite, and the
BirdNET worker that runs it at the start and after a change of model.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.birdnet.models import BIRDNET_PLUS_V3_0_10K_BNL, BIRDNET_PLUS_V3_0_12K
from silvasonic.birdnet.service import BirdNETService
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.pull import MAX_ATTEMPTS, release_exhausted
from silvasonic.core.database.session import get_session, get_session_factory
from silvasonic.core.schemas.analysis import (
    REASON_ATTEMPTS_EXHAUSTED,
    AnalysisClaim,
    AnalysisState,
)
from sqlalchemy import Engine, event

M12K = BIRDNET_PLUS_V3_0_12K.key
BNL = BIRDNET_PLUS_V3_0_10K_BNL.key
START = datetime(2026, 6, 1, 4, 0, tzinfo=UTC)


async def _recordings(
    states: list[dict[str, Any]], *, deleted: frozenset[int] = frozenset()
) -> list[uuid.UUID]:
    """One recording per entry, ten seconds apart, with that ``analysis_state``."""
    async with get_session() as session:
        mic = Microphone(hardware_id="mic", name="mic", serial_number="1", model="mic")
        session.add(mic)
        await session.flush()
        rows = [
            Recording(
                started_at=START + timedelta(seconds=10 * i),
                microphone_id=mic.id,
                raw_path=f"raw/{i}.wav",
                processed_path=f"processed/{i}.wav",
                duration_s=10.0,
                sample_rate_hz=48000,
                raw_size_bytes=100,
                analysis_state=state,
                deleted_at=START if i in deleted else None,
            )
            for i, state in enumerate(states)
        ]
        session.add_all(rows)
        await session.commit()
        return [row.id for row in rows]


async def _states(ids: list[uuid.UUID]) -> list[dict[str, Any]]:
    states = []
    async with get_session() as session:
        for rid in ids:
            row = await session.get(Recording, rid)
            assert row is not None
            states.append(row.analysis_state)
    return states


def _given_up(model: str | None) -> dict[str, Any]:
    return AnalysisState.failed(REASON_ATTEMPTS_EXHAUSTED, model=model).to_json()


def _engine() -> Engine:
    """The engine the test's sessions run on."""
    return get_session_factory().kw["bind"].sync_engine


@pytest.mark.integration
@pytest.mark.asyncio
class TestReleaseExhausted:
    """Only this analyzer's own entries, only this reason, only another model's."""

    async def test_releases_what_another_model_gave_up(self, station_db: Path) -> None:
        ids = await _recordings(
            [
                {"birdnet": _given_up(M12K)},  # another model: released
                {"birdnet": _given_up(BNL)},  # the model in use: stays
                {"birdnet": _given_up(None)},  # from before model tracking: released
                {"birdnet": AnalysisState.failed().to_json()},  # another reason: stays
                {"birdnet": AnalysisState.done(2).to_json()},
                {"bats": _given_up("bsg-bat-r1")},  # another analyzer: stays
                {"birdnet": _given_up(M12K), "bats": AnalysisState.done(0).to_json()},
            ]
        )
        before = await _states(ids)

        released = await release_exhausted("birdnet", BNL, legacy_model="")

        after = await _states(ids)
        assert released == 3
        assert after[0] == {}
        assert after[2] == {}
        assert after[6] == {"bats": before[6]["bats"]}, "the other analyzer's entry stays"
        assert [after[i] for i in (1, 3, 4, 5)] == [before[i] for i in (1, 3, 4, 5)]

    async def test_walks_the_table_in_steps(self, station_db: Path) -> None:
        """Seven recordings, three per step: every one is reached, a deleted one never."""
        ids = await _recordings(
            [{"birdnet": _given_up(M12K)} for _ in range(7)], deleted=frozenset({4})
        )
        steps: list[None] = []

        released = await release_exhausted(
            "birdnet", BNL, legacy_model="", chunk_rows=3, each_chunk=lambda: steps.append(None)
        )

        after = await _states(ids)
        assert released == 6
        assert [state == {} for state in after] == [True] * 4 + [False] + [True] * 2
        assert len(steps) == 3

    async def test_recordings_with_the_same_start_are_all_reached(self, station_db: Path) -> None:
        """Two microphones start a segment at the same second: a step never splits them."""
        ids = await _recordings([{"birdnet": _given_up(M12K)} for _ in range(4)])
        async with get_session() as session:
            for rid in ids:
                row = await session.get(Recording, rid)
                assert row is not None
                row.started_at = START
            await session.commit()

        released = await release_exhausted("birdnet", BNL, legacy_model="", chunk_rows=3)

        assert released == 4

    async def test_nothing_to_release_takes_no_write_lock(self, station_db: Path) -> None:
        """The usual start: no step writes, so a writer elsewhere waits for nothing.

        Another connection holds the write lock the whole time; a step that
        took it would wait for the busy timeout (5 s) and fail.
        """
        await _recordings(
            [
                {"birdnet": _given_up(BNL)},
                {"birdnet": AnalysisState.done(1).to_json()},
                {"birdnet": AnalysisState.failed().to_json()},
                {},
            ]
        )
        statements: list[str] = []

        def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            statements.append(statement.lstrip().upper())

        event.listen(_engine(), "before_cursor_execute", record)
        writer = sqlite3.connect(station_db, isolation_level=None, timeout=0)
        writer.execute("BEGIN IMMEDIATE")
        try:
            released = await asyncio.wait_for(
                release_exhausted("birdnet", BNL, legacy_model="", chunk_rows=2), timeout=3
            )
        finally:
            writer.execute("ROLLBACK")
            writer.close()
            event.remove(_engine(), "before_cursor_execute", record)

        assert released == 0
        assert any(statement.startswith("SELECT") for statement in statements)
        assert not [
            statement
            for statement in statements
            if statement.startswith(("UPDATE", "BEGIN IMMEDIATE", "INSERT", "DELETE"))
        ]

    async def test_an_entry_changed_since_the_read_stays(self, station_db: Path) -> None:
        """A worker claims a recording between the read and the write: the claim stays."""
        claimed, given_up = await _recordings([{"birdnet": _given_up(M12K)} for _ in range(2)])
        claim = {"birdnet": {"state": "running", "claimed_at": START.isoformat(), "attempt": 1}}
        done: list[None] = []

        def claim_after_the_read(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            # Right after the ids were read, from a connection of its own
            if done or not statement.lstrip().startswith("SELECT recordings.id"):
                return
            done.append(None)
            other = sqlite3.connect(station_db, isolation_level=None)
            try:
                other.execute(
                    "UPDATE recordings SET analysis_state = ? WHERE id = ?",
                    (json.dumps(claim), claimed.hex),
                )
            finally:
                other.close()

        event.listen(_engine(), "after_cursor_execute", claim_after_the_read)
        try:
            released = await release_exhausted("birdnet", BNL, legacy_model="")
        finally:
            event.remove(_engine(), "after_cursor_execute", claim_after_the_read)

        assert done, "the claim was written between read and write"
        assert released == 1
        assert await _states([claimed, given_up]) == [claim, {}]


@pytest.mark.integration
@pytest.mark.asyncio
class TestWorkerAcrossModelChanges:
    """The worker gives up with its model, and the next model tries again."""

    @staticmethod
    def _service() -> BirdNETService:
        with patch.dict(
            "os.environ", {"SILVASONIC_INSTANCE_ID": "w1", "SILVASONIC_WORKSPACE_DIR": "/tmp"}
        ):
            return BirdNETService()

    async def _give_up(self, svc: BirdNETService, rid: uuid.UUID) -> None:
        """What the worker stores for its claim past MAX_ATTEMPTS, with its model."""
        claim = {**AnalysisClaim.at(datetime.now(UTC)).to_json(), "attempt": MAX_ATTEMPTS + 1}
        async with get_session() as session:
            row = await session.get(Recording, rid)
            assert row is not None
            row.analysis_state = {**row.analysis_state, "birdnet": claim}
            await session.commit()
        recording = Recording(id=rid, analysis_state={"birdnet": claim})
        assert await svc._give_up_if_exhausted(recording)

    async def test_a_change_there_and_back(self, station_db: Path) -> None:
        a, b = await _recordings([{}, {}])
        svc = self._service()

        svc.model = BIRDNET_PLUS_V3_0_12K
        await self._give_up(svc, a)
        assert (await _states([a]))[0]["birdnet"]["model"] == M12K

        # A restart without a change releases nothing
        await svc._release_exhausted()
        assert (await _states([a]))[0]["birdnet"]["reason"] == REASON_ATTEMPTS_EXHAUSTED

        # A -> B: what A gave up waits again; B gives up the other one
        svc.model = BIRDNET_PLUS_V3_0_10K_BNL
        await svc._release_exhausted()
        await self._give_up(svc, b)
        assert await _states([a, b]) == [{}, {"birdnet": (await _states([b]))[0]["birdnet"]}]
        assert (await _states([b]))[0]["birdnet"]["model"] == BNL

        # B -> A: what B gave up waits again
        svc.model = BIRDNET_PLUS_V3_0_12K
        await svc._release_exhausted()
        assert await _states([a, b]) == [{}, {}]
