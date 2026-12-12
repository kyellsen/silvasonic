"""The bat worker registers detected species rows offline for Processor to enrich.

Species portrait fetching moved to ``silvasonic-processor.service``
(ADR-0042 §2.10, S6-2).  These tests verify that ``BatsService`` continues to
insert ``species`` rows for detected bat species (and skips ``Background``)
without instantiating or running any ``EnrichmentTask`` or outbound HTTP client.
"""

from __future__ import annotations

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
from silvasonic.bats.spectrogram import SAMPLE_RATE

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


def _states(finish: AsyncMock) -> list[str]:
    """The end state each ``finish`` call stored."""
    return [call.args[2].state for call in finish.await_args_list]


@pytest.mark.unit
class TestOfflineSpeciesRegistration:
    """BatsService inserts species rows for Processor without running enrichment itself."""

    async def test_detected_species_are_registered_without_enrichment_task(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, calls: Path
    ) -> None:
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        assert not hasattr(service, "enrichment")

        order: list[str] = []
        pull.species.side_effect = lambda _labels: order.append("register_species")
        pull.finish.side_effect = lambda *_args, **_kwargs: order.append("finish")

        await service._handle(_recording(), model)

        assert order == ["register_species", "finish"]
        pull.species.assert_awaited_once_with({PIPISTRELLE})

    async def test_background_is_never_registered(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, calls: Path
    ) -> None:
        """The model's ``Background`` class forms no pass, so no species row is inserted."""
        model = fake_classifier({"Background": 0.99})
        service = _service(tmp_path, model=model)

        await service._handle(_recording(), model)

        assert _states(pull.finish) == ["done"]
        pull.species.assert_not_called()

    async def test_run_registers_species_offline_with_zero_http_or_enrichment_calls(
        self,
        tmp_path: Path,
        fake_classifier: Any,
        pull: SimpleNamespace,
        calls: Path,
    ) -> None:
        """Running the worker loop performs zero outbound HTTP calls or enrichment startups."""
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        answers = iter([_recording()])

        async def claim(*_args: Any, **_kwargs: Any) -> Any:
            recording = next(answers, None)
            if recording is None:
                service._shutdown_event.set()
            return recording

        def _forbid_http(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("Bats worker must never perform outbound HTTP or enrichment")

        pull.claim.side_effect = claim
        with (
            patch("httpx.AsyncClient", side_effect=_forbid_http),
            patch("httpx.Client", side_effect=_forbid_http),
            patch(
                "silvasonic.core.enrichment.enrichment_task.EnrichmentTask.start",
                side_effect=_forbid_http,
            ),
        ):
            await service.run()

        pull.species.assert_awaited_once_with({PIPISTRELLE})
        assert _states(pull.finish) == ["done"]
