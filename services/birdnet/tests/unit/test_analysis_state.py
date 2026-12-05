"""The worker writes structured ``analysis_state`` entries (ADR-0033)."""

import asyncio
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from silvasonic.birdnet.service import BirdNETService


@pytest.fixture
def service(tmp_path: Path) -> BirdNETService:
    with patch.dict(
        "os.environ",
        {
            "SILVASONIC_INSTANCE_ID": "birdnet-test",
            "SILVASONIC_WORKSPACE_DIR": str(tmp_path),
        },
    ):
        from silvasonic.core.schemas.settings import BirdnetSettings, StationSettings

        svc = BirdNETService()
        svc.birdnet_config = BirdnetSettings()
        svc.station_config = StationSettings()
        return svc


def _recording() -> MagicMock:
    recording = MagicMock()
    recording.id = uuid.UUID("0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f")
    recording.started_at = datetime(2026, 6, 15, 6, 0, 0, tzinfo=UTC)
    recording.processed_path = "mic/data/processed/seg.wav"
    recording.raw_path = "mic/data/raw/seg.wav"
    recording.analysis_state = {}
    return recording


async def _run_once(
    service: BirdNETService,
    recording: MagicMock,
    process: Any,
    *,
    file_exists: bool = True,
    real_enrichment: bool = False,
) -> MagicMock:
    """Run one worker iteration on ``recording``; return a mock of the stored detections.

    The worker claims through ``_claim_next_recording`` and writes its result
    through ``_finish_recording`` (ADR-0037). The fake finish stores the
    entry on ``recording`` as the database would.

    With ``real_enrichment`` the labels go to the service's own enrichment
    task (whose lookup is the ``enrichment_io`` fake) instead of a recorder.
    """
    add_all = MagicMock()
    order: list[str] = []

    async def enrich(labels: set[str]) -> None:
        order.append("enrich")
        add_all.enriched = labels

    async def finish(recording_id: Any, state: Any, detections: Any = None) -> None:
        assert recording_id == recording.id
        if detections:
            add_all(detections)
        recording.analysis_state = {**recording.analysis_state, "birdnet": state.to_json()}
        order.append("finish")
        service._shutdown_event.set()

    class FakeSession:
        async def execute(self, *args: Any, **kwargs: Any) -> Any:
            result = MagicMock()
            result.scalar_one.return_value = 1
            return result

    class FakeSessionCtx:
        async def __aenter__(self) -> FakeSession:
            return FakeSession()

        async def __aexit__(self, *exc: object) -> None:
            pass

    with (
        patch("builtins.open"),
        patch("silvasonic.birdnet.service.Interpreter"),
        patch("silvasonic.birdnet.service.get_session", return_value=FakeSessionCtx()),
        patch("silvasonic.birdnet.service.register_species", new=AsyncMock()) as ensure,
        patch.object(service, "_refresh_config"),
        patch.object(service, "_claim_next_recording", AsyncMock(return_value=recording)),
        patch.object(service, "_finish_recording", side_effect=finish),
        patch.object(
            service, "_enrich_species", new=service._enrich_species if real_enrichment else enrich
        ),
        patch.object(service, "_previous_segment_path", return_value=None),
        patch.object(service, "_process_recording", side_effect=process),
        patch.object(service, "_get_allowed_species_mask", return_value=(np.array([True]), False)),
        patch("silvasonic.birdnet.service.Path.exists", return_value=file_exists),
    ):
        await service.run()
    add_all.ensure = ensure
    add_all.order = order
    return add_all


def _assert_entry(entry: dict[str, Any], state: str, reason: str | None, count: int | None) -> None:
    assert set(entry) == {"state", "reason", "finished_at", "detection_count"}
    assert entry["state"] == state
    assert entry["reason"] == reason
    assert entry["detection_count"] == count
    # RFC 3339 UTC
    assert entry["finished_at"].endswith("Z")
    datetime.fromisoformat(entry["finished_at"].replace("Z", "+00:00"))


@pytest.mark.unit
@pytest.mark.asyncio
class TestAnalysisState:
    """done, failed and skipped carry a reason code and a count, never error text."""

    async def test_done_counts_detections_and_registers_species(
        self, service: BirdNETService
    ) -> None:
        recording = _recording()
        det_a = MagicMock(label="Turdus merula_Eurasian Blackbird")
        det_b = MagicMock(label="Erithacus rubecula_European Robin")

        async def process(*args: Any, **kwargs: Any) -> list[Any]:
            return [det_a, det_b]

        add_all = await _run_once(service, recording, process)

        _assert_entry(recording.analysis_state["birdnet"], "done", None, 2)
        add_all.assert_called_once_with([det_a, det_b])
        add_all.ensure.assert_awaited_once()
        classes, label_set = add_all.ensure.await_args.args
        assert {model_label.label for model_label in classes} == {
            "Turdus merula_Eurasian Blackbird",
            "Erithacus rubecula_European Robin",
        }
        # The species rows name the label set of the model that reported them
        assert label_set == service.model.acoustic.label_set

    async def test_done_without_detections(self, service: BirdNETService) -> None:
        recording = _recording()

        async def process(*args: Any, **kwargs: Any) -> list[Any]:
            return []

        add_all = await _run_once(service, recording, process)

        _assert_entry(recording.analysis_state["birdnet"], "done", None, 0)
        add_all.ensure.assert_not_awaited()

    async def test_failure_stores_code_not_text(self, service: BirdNETService) -> None:
        recording = _recording()

        async def process(*args: Any, **kwargs: Any) -> list[Any]:
            raise ValueError("tensor shape mismatch in layer 7")

        await _run_once(service, recording, process)

        _assert_entry(recording.analysis_state["birdnet"], "failed", "error", None)
        assert "tensor" not in str(recording.analysis_state)

    async def test_missing_file(self, service: BirdNETService) -> None:
        recording = _recording()
        process = AsyncMock(return_value=[])

        await _run_once(service, recording, process, file_exists=False)

        _assert_entry(recording.analysis_state["birdnet"], "failed", "file_missing", None)
        process.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
class TestSpeciesEnrichment:
    """The Wikipedia lookup follows the stored result and cannot undo it."""

    async def test_enrichment_runs_after_the_result_is_stored(
        self, service: BirdNETService
    ) -> None:
        recording = _recording()
        det = MagicMock(label="Turdus merula_Eurasian Blackbird")

        async def process(*args: Any, **kwargs: Any) -> list[Any]:
            return [det]

        add_all = await _run_once(service, recording, process)

        assert add_all.order == ["finish", "enrich"]
        assert add_all.enriched == {"Turdus merula_Eurasian Blackbird"}

    async def test_no_detections_no_enrichment(self, service: BirdNETService) -> None:
        recording = _recording()

        async def process(*args: Any, **kwargs: Any) -> list[Any]:
            return []

        add_all = await _run_once(service, recording, process)

        assert add_all.order == ["finish"]

    async def test_the_loop_only_queues_labels(
        self, service: BirdNETService, enrichment_io: SimpleNamespace
    ) -> None:
        """Handing labels over starts no lookup: that is the background task's work."""
        await service._enrich_species({"A a_A", "B b_B"})

        assert service.enrichment.pending == ("A a_A", "B b_B")
        enrichment_io.lookup.assert_not_awaited()

    async def test_analysis_finishes_while_a_lookup_hangs(
        self, service: BirdNETService, enrichment_io: SimpleNamespace
    ) -> None:
        """A station without internet: the lookup never returns, the recording is done."""
        lookup_started = asyncio.Event()

        async def hang(*_args: Any) -> None:
            lookup_started.set()
            await asyncio.Event().wait()

        # A species left over from an earlier run keeps the task busy from the start
        enrichment_io.seed.return_value = ["Parus major_Great Tit"]
        enrichment_io.lookup.side_effect = hang
        recording = _recording()
        det = MagicMock(label="Turdus merula_Eurasian Blackbird")

        async def process(*args: Any, **kwargs: Any) -> list[Any]:
            await asyncio.sleep(0)  # the model runs; the enrichment task gets its turn
            assert lookup_started.is_set()
            return [det]

        add_all = await asyncio.wait_for(
            _run_once(service, recording, process, real_enrichment=True), timeout=5
        )

        _assert_entry(recording.analysis_state["birdnet"], "done", None, 1)
        add_all.assert_called_once_with([det])
        # Both species still wait for their lookup; the task ended with the loop
        assert service.enrichment.pending == (
            "Parus major_Great Tit",
            "Turdus merula_Eurasian Blackbird",
        )
        assert not service.enrichment.running

    async def test_analysis_finishes_when_every_lookup_fails(
        self, service: BirdNETService, enrichment_io: SimpleNamespace
    ) -> None:
        """An error in the enrichment task stays there."""
        enrichment_io.seed.return_value = ["Parus major_Great Tit"]
        enrichment_io.lookup.side_effect = RuntimeError("unexpected")
        recording = _recording()
        det = MagicMock(label="Turdus merula_Eurasian Blackbird")

        async def process(*args: Any, **kwargs: Any) -> list[Any]:
            await asyncio.sleep(0)
            return [det]

        await asyncio.wait_for(
            _run_once(service, recording, process, real_enrichment=True), timeout=5
        )

        _assert_entry(recording.analysis_state["birdnet"], "done", None, 1)
        enrichment_io.lookup.assert_awaited_once()

    async def test_teardown_stops_the_enrichment_task(self, service: BirdNETService) -> None:
        """Shutdown by signal cancels ``run()``; teardown takes the task down with it."""
        service.enrichment.start()
        await asyncio.sleep(0)
        assert service.enrichment.running

        with patch.object(service._ctx, "teardown", new=AsyncMock()) as ctx_teardown:
            await service._teardown()

        assert not service.enrichment.running
        ctx_teardown.assert_awaited_once()
