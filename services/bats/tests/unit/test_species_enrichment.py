"""The bat worker hands its species to the enrichment task and never waits for it.

Tests cover:
- Detected species are handed over once their result is stored, with the
  worker's analyzer, its labels' species ids and its own workspace
- ``Background`` and recordings without a pass hand over nothing
- A lookup that fails, hangs or finds Wikipedia unreachable disturbs no
  analysis, and is retried as the birds' are
- Teardown stops the task

``enrichment_io`` (conftest) fakes the task's seed and lookup: no database,
no network.  No test here replaces ``asyncio.sleep``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from silvasonic.analysis import worker as worker_module
from silvasonic.bats import service as service_module
from silvasonic.bats.service import BatsService
from silvasonic.bats.species import label_species_id
from silvasonic.bats.spectrogram import SAMPLE_RATE
from silvasonic.core.enrichment import enrichment_task
from silvasonic.core.enrichment.wiki_enricher import WikiEnrichmentResult, WikiUnreachableError

PIPISTRELLE = "Pipistrellus pipistrellus"
RAW = "mic/data/raw/seg.wav"


def _service(tmp_path: Path, model: Any = None) -> BatsService:
    with patch.dict(
        "os.environ",
        {
            "SILVASONIC_INSTANCE_ID": "test-bats",
            "SILVASONIC_WORKSPACE_DIR": str(tmp_path / "bats"),
            "SILVASONIC_RECORDINGS_DIR": str(tmp_path / "recorder"),
            "SILVASONIC_BATS_MODEL_DIR": str(tmp_path / "models"),
            "SILVASONIC_POLLING_INTERVAL_S": "0",
            "SILVASONIC_DB_RETRY_INTERVAL_S": "0",
        },
    ):
        service = BatsService(model=model)
    # The config refresh opens a real session; a unit test touches no database
    service._refresh_config = AsyncMock()
    return service


def _recording(number: int = 42) -> Any:
    return SimpleNamespace(
        id=uuid.UUID(int=number),
        raw_path=RAW,
        started_at=datetime(2027, 4, 12, 20, 30, 0, tzinfo=UTC),
        sample_rate_hz=SAMPLE_RATE,
        analysis_state={
            "bats": {"state": "running", "claimed_at": "2027-04-12T20:40:00Z", "attempt": 1}
        },
    )


@pytest.fixture
def pull() -> Iterator[SimpleNamespace]:
    """The database statements of the worker, faked."""
    with (
        patch.object(worker_module, "claim_next", new=AsyncMock(return_value=None)) as claim,
        patch.object(worker_module, "finish", new=AsyncMock()) as finish,
        patch.object(service_module, "mark_skipped", new=AsyncMock(return_value=0)),
        patch.object(service_module, "count_pending", new=AsyncMock(return_value=0)),
        patch.object(service_module, "register_species", new=AsyncMock()) as species,
        patch.object(
            service_module, "register_model", new=AsyncMock(return_value="fake-bat-0-0-abababab")
        ),
    ):
        yield SimpleNamespace(claim=claim, finish=finish, species=species)


@pytest.fixture
def calls(tmp_path: Path, synth: Any) -> Path:
    """A recording with bat calls at 1.0 and 1.1 s."""
    return synth.write_wav(tmp_path / "recorder" / RAW, synth.with_calls(3.0, [1.0, 1.1]))


async def _until(condition: Any, timeout_s: float = 5.0) -> None:
    async def poll() -> None:
        while not condition():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(poll(), timeout=timeout_s)


def _states(finish: AsyncMock) -> list[str]:
    """The end state each ``finish`` call stored."""
    return [call.args[2].state for call in finish.await_args_list]


@pytest.mark.unit
class TestHandOver:
    """What the worker hands to the task, and when."""

    async def test_detected_species_are_handed_over_after_the_result_is_stored(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, calls: Path
    ) -> None:
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        queued_at_finish: list[tuple[str, ...]] = []
        pull.finish.side_effect = lambda *_args, **_claim: queued_at_finish.append(
            service.enrichment.pending
        )

        await service._handle(_recording(), model)

        assert queued_at_finish == [()]  # not before the species row and result are stored
        assert service.enrichment.pending == (PIPISTRELLE,)
        pull.species.assert_awaited_once_with({PIPISTRELLE})

    async def test_background_is_never_handed_over(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, calls: Path
    ) -> None:
        """The model's ``Background`` class forms no pass, so it is never looked up."""
        model = fake_classifier({"Background": 0.99})
        service = _service(tmp_path, model=model)

        await service._handle(_recording(), model)

        assert _states(pull.finish) == ["done"]
        assert service.enrichment.pending == ()
        pull.species.assert_not_called()

    async def test_the_worker_looks_up_its_own_species_in_its_own_workspace(
        self,
        tmp_path: Path,
        fake_classifier: Any,
        pull: SimpleNamespace,
        calls: Path,
        enrichment_io: SimpleNamespace,
    ) -> None:
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        answers = iter([_recording()])

        async def claim(*_args: Any, **_kwargs: Any) -> Any:
            recording = next(answers, None)
            if recording is None:
                service._shutdown_event.set()
            return recording

        pull.claim.side_effect = claim
        try:
            await service.run()
            await _until(lambda: enrichment_io.lookup.await_count == 1)
        finally:
            await service.enrichment.stop()

        enrichment_io.seed.assert_awaited_once_with("bats")
        lookup = enrichment_io.lookup.await_args
        assert lookup.args == (PIPISTRELLE, tmp_path / "bats")
        assert lookup.kwargs == {"analyzer": "bats", "species_id_of": label_species_id}
        assert _states(pull.finish) == ["done"]


@pytest.mark.unit
class TestLookupsNeverDisturbAnalysis:
    """Whatever a lookup does, the next recording is analysed and stored."""

    async def test_unreachable_wikipedia_keeps_the_species_and_asks_again(
        self,
        tmp_path: Path,
        fake_classifier: Any,
        pull: SimpleNamespace,
        calls: Path,
        enrichment_io: SimpleNamespace,
    ) -> None:
        """As for birds: the label stays queued, the task backs off and asks again."""
        enrichment_io.lookup.side_effect = [
            WikiUnreachableError("ConnectError: Network is unreachable"),
            WikiEnrichmentResult(settled=True),
        ]
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        with patch.object(enrichment_task, "BACKOFF_START_S", 0.05):
            service.enrichment.start()
            try:
                await service._handle(_recording(1), model)
                await _until(lambda: enrichment_io.lookup.await_count == 1)
                assert service.enrichment.pending == (PIPISTRELLE,)  # kept for the retry

                await service._handle(_recording(2), model)  # analysis goes on meanwhile
                await _until(lambda: enrichment_io.lookup.await_count == 2)
                await _until(lambda: service.enrichment.pending == ())
            finally:
                await service.enrichment.stop()

        assert _states(pull.finish) == ["done", "done"]
        assert [call.args[0] for call in enrichment_io.lookup.await_args_list] == [
            PIPISTRELLE,
            PIPISTRELLE,
        ]

    async def test_failed_lookup_is_retried_with_the_next_detection(
        self,
        tmp_path: Path,
        fake_classifier: Any,
        pull: SimpleNamespace,
        calls: Path,
        enrichment_io: SimpleNamespace,
    ) -> None:
        """Any other error costs the label its place; the next detection queues it again."""
        enrichment_io.lookup.side_effect = [
            RuntimeError("unexpected"),
            WikiEnrichmentResult(settled=True),
        ]
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        with patch.object(enrichment_task, "FAILURE_PAUSE_S", 0.01):
            service.enrichment.start()
            try:
                await service._handle(_recording(1), model)
                await _until(lambda: enrichment_io.lookup.await_count == 1)
                await _until(lambda: service.enrichment.pending == ())

                await service._handle(_recording(2), model)
                await _until(lambda: enrichment_io.lookup.await_count == 2)
            finally:
                await service.enrichment.stop()

        assert _states(pull.finish) == ["done", "done"]

    async def test_hanging_lookup_holds_up_no_recording(
        self,
        tmp_path: Path,
        fake_classifier: Any,
        pull: SimpleNamespace,
        calls: Path,
        enrichment_io: SimpleNamespace,
    ) -> None:
        never = asyncio.Event()

        async def hang(*_args: Any, **_kwargs: Any) -> WikiEnrichmentResult:
            await never.wait()
            return WikiEnrichmentResult()

        enrichment_io.lookup.side_effect = hang
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        service.enrichment.start()
        try:
            await service._handle(_recording(1), model)
            await _until(lambda: enrichment_io.lookup.await_count == 1)
            await asyncio.wait_for(service._handle(_recording(2), model), timeout=5)
        finally:
            await service.enrichment.stop()

        assert _states(pull.finish) == ["done", "done"]


@pytest.mark.unit
class TestShutdown:
    """The task never outlives the worker."""

    async def test_teardown_stops_the_enrichment_task(
        self, tmp_path: Path, enrichment_io: SimpleNamespace
    ) -> None:
        """Shutdown by signal cancels ``run()``; teardown takes the task down with it."""

        async def hang(*_args: Any, **_kwargs: Any) -> WikiEnrichmentResult:
            await asyncio.Event().wait()
            return WikiEnrichmentResult()

        enrichment_io.lookup.side_effect = hang
        service = _service(tmp_path)
        service.enrichment.start()
        service.enrichment.enqueue([PIPISTRELLE])
        await _until(lambda: enrichment_io.lookup.await_count == 1)

        with patch.object(service._ctx, "teardown", new=AsyncMock()) as ctx_teardown:
            await asyncio.wait_for(service._teardown(), timeout=5)

        assert not service.enrichment.running
        ctx_teardown.assert_awaited_once()

    async def test_the_task_ends_with_the_worker_loop(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        service = _service(tmp_path, model=fake_classifier())
        loop_task = asyncio.create_task(service.run())
        await _until(lambda: service.enrichment.running)
        background = service.enrichment._task
        assert background is not None

        service._shutdown_event.set()
        await asyncio.wait_for(loop_task, timeout=5)
        await asyncio.wait({background}, timeout=5)

        assert background.cancelled()
