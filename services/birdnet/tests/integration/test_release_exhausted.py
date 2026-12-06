"""Another model tries the recordings an earlier one gave up (attempts_exhausted).

``silvasonic.core.database.pull.release_exhausted`` against SQLite, and the
BirdNET worker that runs it at the start and after a change of model.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.birdnet.models import BIRDNET_PLUS_V3_0_10K_BNL, BIRDNET_V2_4
from silvasonic.birdnet.service import BirdNETService
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.pull import release_exhausted
from silvasonic.core.database.session import get_session
from silvasonic.core.schemas.analysis import REASON_ATTEMPTS_EXHAUSTED, AnalysisState

V24 = BIRDNET_V2_4.key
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


@pytest.mark.integration
@pytest.mark.asyncio
class TestReleaseExhausted:
    """Only this analyzer's own entries, only this reason, only another model's."""

    async def test_releases_what_another_model_gave_up(self, station_db: Path) -> None:
        ids = await _recordings(
            [
                {"birdnet": _given_up(V24)},  # another model: released
                {"birdnet": _given_up(BNL)},  # the model in use: stays
                {"birdnet": _given_up(None)},  # from before: counts as V2.4, released
                {"birdnet": AnalysisState.failed().to_json()},  # another reason: stays
                {"birdnet": AnalysisState.done(2).to_json()},
                {"bats": _given_up("bsg-bat-r1")},  # another analyzer: stays
                {"birdnet": _given_up(V24), "bats": AnalysisState.done(0).to_json()},
            ]
        )
        before = await _states(ids)

        released = await release_exhausted("birdnet", BNL, legacy_model=V24)

        after = await _states(ids)
        assert released == 3
        assert after[0] == {}
        assert after[2] == {}
        assert after[6] == {"bats": before[6]["bats"]}, "the other analyzer's entry stays"
        assert [after[i] for i in (1, 3, 4, 5)] == [before[i] for i in (1, 3, 4, 5)]

    async def test_walks_the_table_in_steps(self, station_db: Path) -> None:
        """Seven recordings, three per step: every one is reached, a deleted one never."""
        ids = await _recordings(
            [{"birdnet": _given_up(V24)} for _ in range(7)], deleted=frozenset({4})
        )
        steps: list[None] = []

        released = await release_exhausted(
            "birdnet", BNL, legacy_model=V24, chunk_rows=3, each_chunk=lambda: steps.append(None)
        )

        after = await _states(ids)
        assert released == 6
        assert [state == {} for state in after] == [True] * 4 + [False] + [True] * 2
        assert len(steps) == 3

    async def test_recordings_with_the_same_start_are_all_reached(self, station_db: Path) -> None:
        """Two microphones start a segment at the same second: a step never splits them."""
        ids = await _recordings([{"birdnet": _given_up(V24)} for _ in range(4)])
        async with get_session() as session:
            for rid in ids:
                row = await session.get(Recording, rid)
                assert row is not None
                row.started_at = START
            await session.commit()

        released = await release_exhausted("birdnet", BNL, legacy_model=V24, chunk_rows=3)

        assert released == 4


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
        """What the worker stores for a claim past MAX_ATTEMPTS, with its model."""
        recording = Recording(id=rid, analysis_state={"birdnet": {"attempt": 4}})
        assert await svc._give_up_if_exhausted(recording)

    async def test_a_change_there_and_back(self, station_db: Path) -> None:
        a, b = await _recordings([{}, {}])
        svc = self._service()

        svc.model = BIRDNET_V2_4
        await self._give_up(svc, a)
        assert (await _states([a]))[0]["birdnet"]["model"] == V24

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
        svc.model = BIRDNET_V2_4
        await svc._release_exhausted()
        assert await _states([a, b]) == [{}, {}]
