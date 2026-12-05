"""The ``model`` setting picks the model the worker runs (ADR-0046).

The worker loads the model at the start, loads another when the setting
changes, and keeps the one in use when the other fails to load.  A model at
another rate than the Recorder's 48 kHz hears the same audio, resampled.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
import soundfile as sf
from silvasonic.birdnet.labels import read_label_table
from silvasonic.birdnet.models import BIRDNET_PLUS_V3_0_12K, BIRDNET_V2_4
from silvasonic.birdnet.service import INPUT_SR, BirdNETService
from silvasonic.core.schemas.settings import BirdnetSettings, StationSettings

LABEL_FIXTURES = Path(__file__).parent.parent / "fixtures" / "labels"


@pytest.fixture
def service(tmp_path: Path) -> BirdNETService:
    with patch.dict(
        "os.environ",
        {
            "SILVASONIC_INSTANCE_ID": "birdnet-test",
            "SILVASONIC_WORKSPACE_DIR": str(tmp_path),
        },
    ):
        svc = BirdNETService()
    svc.birdnet_config = BirdnetSettings()
    svc.station_config = StationSettings(latitude=53.5, longitude=10.0)
    return svc


class RecordingEngine:
    """An engine at a rate of its own that keeps every window it is given."""

    def __init__(self, sample_rate_hz: int, n_classes: int = 1) -> None:
        """Three seconds at ``sample_rate_hz``, scoring every class 0."""
        self.sample_rate_hz = sample_rate_hz
        self.window_samples = 3 * sample_rate_hz
        self.windows: list[np.ndarray] = []
        self.n_classes = n_classes

    def scores(self, window: np.ndarray, sensitivity: float) -> np.ndarray:
        self.windows.append(window.copy())
        return np.zeros(self.n_classes, dtype=np.float32)


def _inline_loop() -> MagicMock:
    """An event loop stand-in whose executor runs the function at once."""
    loop = MagicMock()

    def run_in_executor(_executor: Any, func: Any, *args: Any) -> asyncio.Future[Any]:
        future: asyncio.Future[Any] = asyncio.get_event_loop().create_future()
        future.set_result(func(*args))
        return future

    loop.run_in_executor.side_effect = run_in_executor
    return loop


@pytest.mark.unit
@pytest.mark.asyncio
class TestResampledWindows:
    """A 32 kHz model gets the same three seconds the 48 kHz windows cover."""

    async def test_each_window_is_the_same_span_at_the_models_rate(
        self, service: BirdNETService, tmp_path: Path
    ) -> None:
        """Ten seconds at 48 kHz: windows at 0, 3, 6 and 7 s, each 96 000 samples at 32 kHz.

        The audio is a ramp whose value is its own time in seconds / 100, so
        each window's samples say which span of the recording they are.
        """
        path = tmp_path / "ramp.wav"
        ramp = (np.arange(10 * INPUT_SR) / INPUT_SR / 100).astype(np.float32)
        sf.write(str(path), ramp, INPUT_SR, subtype="FLOAT")
        engine = RecordingEngine(32_000)
        recording = MagicMock()
        recording.started_at = datetime(2026, 6, 15, 6, 0, 0, tzinfo=UTC)

        with patch(
            "silvasonic.birdnet.service.asyncio.get_running_loop", return_value=_inline_loop()
        ):
            await service._process_recording(
                recording, path, engine, ["A_a"], np.array([True]), False
            )

        assert [len(w) for w in engine.windows] == [96_000] * 4
        for window, start_s in zip(engine.windows, [0, 3, 6, 7], strict=True):
            # Away from the edges of the recording, where the resampler rings
            for i in (16_000, 48_000, 80_000):
                assert window[i] == pytest.approx((start_s + i / 32_000) / 100, abs=1e-4)

    async def test_detections_keep_the_recordings_time(
        self, service: BirdNETService, tmp_path: Path
    ) -> None:
        """A hit in the window at 6 s is stored from 6 to 9 s, whatever the model's rate."""
        path = tmp_path / "quiet.wav"
        sf.write(str(path), np.zeros(10 * INPUT_SR, dtype=np.float32), INPUT_SR)
        engine = RecordingEngine(32_000)
        hit_at = {2}  # third window

        def scores(window: np.ndarray, sensitivity: float) -> np.ndarray:
            engine.windows.append(window)
            return np.array([0.9 if len(engine.windows) - 1 in hit_at else 0.0])

        engine.scores = scores  # type: ignore[method-assign]
        recording = MagicMock()
        recording.id = "rec"
        recording.started_at = datetime(2026, 6, 15, 6, 0, 0, tzinfo=UTC)

        with patch(
            "silvasonic.birdnet.service.asyncio.get_running_loop", return_value=_inline_loop()
        ):
            detections = await service._process_recording(
                recording,
                path,
                engine,
                ["Turdus merula_Common Blackbird"],
                np.array([True]),
                False,
            )

        [detection] = detections
        assert detection.started_at == datetime(2026, 6, 15, 6, 0, 6, tzinfo=UTC)
        assert detection.ended_at == datetime(2026, 6, 15, 6, 0, 9, tzinfo=UTC)


class FakeSessionCtx:
    """A database session whose every count is 1."""

    async def __aenter__(self) -> Any:
        """Open the session."""
        session = MagicMock()
        result = MagicMock()
        result.scalar_one.return_value = 1
        session.execute = AsyncMock(return_value=result)
        return session

    async def __aexit__(self, *exc: object) -> None:
        """Close nothing."""


async def _run_two_recordings(
    service: BirdNETService, switch_to: str
) -> tuple[AsyncMock, MagicMock]:
    """Run the loop over two recordings; the setting changes after the first.

    Returns:
        The mocks that stood in for ``_process_recording`` and
        ``_get_allowed_species_mask``.
    """
    recording = MagicMock()
    recording.id = "rec"
    recording.started_at = datetime(2026, 6, 15, 6, 0, 0, tzinfo=UTC)
    recording.processed_path = "mic/data/processed/seg.wav"
    claims = 0

    async def claim() -> Any:
        nonlocal claims
        claims += 1
        if claims == 2:
            service._shutdown_event.set()
        return recording

    refreshes = 0

    async def refresh() -> None:
        nonlocal refreshes
        refreshes += 1
        if refreshes == 2:
            assert service.birdnet_config is not None
            service.birdnet_config = service.birdnet_config.model_copy(update={"model": switch_to})

    process = AsyncMock(return_value=[])
    with (
        patch("silvasonic.birdnet.service.get_session", return_value=FakeSessionCtx()),
        patch.object(service, "_refresh_config", side_effect=refresh),
        patch.object(service, "_claim_next_recording", side_effect=claim),
        patch.object(service, "_finish_recording", new=AsyncMock()),
        patch.object(service, "_previous_segment_path", new=AsyncMock(return_value=None)),
        patch.object(service, "_process_recording", new=process),
        patch.object(
            service, "_get_allowed_species_mask", return_value=(np.array([True]), False)
        ) as mask,
        patch("silvasonic.birdnet.service.Path.exists", return_value=True),
    ):
        await service.run()
    return process, mask


@pytest.mark.unit
@pytest.mark.asyncio
class TestModelSetting:
    """The worker runs the model the setting names, and follows it when it changes."""

    async def test_starts_with_the_model_the_setting_names(
        self, service: BirdNETService, model_runtime: SimpleNamespace, model_registration: AsyncMock
    ) -> None:
        """Its files are verified, its labels read and its row registered before any claim."""
        service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-12k")
        service._shutdown_event.set()

        await service.run()

        model = model_runtime.load_engine.call_args.args[0]
        assert model is BIRDNET_PLUS_V3_0_12K
        model_runtime.read_label_table.assert_called_once()
        assert model_runtime.read_label_table.call_args.args[0] is BIRDNET_PLUS_V3_0_12K
        model_registration.assert_awaited_once_with(BIRDNET_PLUS_V3_0_12K)
        assert service.model is BIRDNET_PLUS_V3_0_12K
        assert service.model_id == BIRDNET_PLUS_V3_0_12K.acoustic.id
        assert service.geo_model_id == BIRDNET_PLUS_V3_0_12K.geo.id

    async def test_a_changed_setting_loads_the_other_model(
        self, service: BirdNETService, model_runtime: SimpleNamespace, model_registration: AsyncMock
    ) -> None:
        """The next recording runs on the new model, with species masks built anew."""
        old, new = MagicMock(name="v24"), MagicMock(name="v30")
        model_runtime.load_engine.side_effect = [old, new]

        process, mask = await _run_two_recordings(service, "birdnet-plus-3.0-12k")

        assert [c.args[2] for c in process.call_args_list] == [old, new]
        assert service.model is BIRDNET_PLUS_V3_0_12K
        assert [c.args[0] for c in model_registration.await_args_list] == [
            BIRDNET_V2_4,
            BIRDNET_PLUS_V3_0_12K,
        ]
        # Same week both times: only a cleared cache builds the mask again
        assert mask.call_count == 2

    async def test_a_model_that_fails_to_load_leaves_the_old_one_running(
        self, service: BirdNETService, model_runtime: SimpleNamespace, model_registration: AsyncMock
    ) -> None:
        """Analysis goes on with the model in use; the masks stay as they were."""
        old = MagicMock(name="v24")
        model_runtime.load_engine.side_effect = [old, RuntimeError("no such file")]

        process, mask = await _run_two_recordings(service, "birdnet-plus-3.0-12k")

        assert [c.args[2] for c in process.call_args_list] == [old, old]
        assert service.model is BIRDNET_V2_4
        assert service.model_id == BIRDNET_V2_4.acoustic.id
        model_registration.assert_awaited_once_with(BIRDNET_V2_4)
        assert mask.call_count == 1


@pytest.mark.unit
@pytest.mark.asyncio
class TestTheModelsOwnClasses:
    """Range filter and species rows follow the label table of the model in use."""

    async def test_another_model_gets_its_own_range_model(self, service: BirdNETService) -> None:
        """The range model of the old model is dropped; the next mask loads the new one."""
        service.range_model = MagicMock(name="old range model")
        await service._activate_model("birdnet-plus-3.0-12k")
        assert service.range_model is None

    async def test_mask_by_the_range_model_position_of_each_class(
        self, service: BirdNETService
    ) -> None:
        """Class i is judged by the range model's value at ``geo_index[i]``, not at i."""
        service.label_table = read_label_table(BIRDNET_PLUS_V3_0_12K, LABEL_FIXTURES)
        # Robin, human, blackbird sit at 2, 0, 1 in the range model
        service.range_model = MagicMock()
        service.range_model.probabilities.return_value = np.array([0.5, 0.01, 0.9])

        mask, active = service._get_allowed_species_mask(service.label_table.names, 20)

        assert active is True
        # robin 0.9, human 0.5, blackbird 0.01, three sound classes never filtered
        assert mask.tolist() == [True, True, False, True, True, True]

    async def test_species_rows_from_the_label_table(self, service: BirdNETService) -> None:
        """A detected class is described by its table: names by language, record type."""
        service.label_table = read_label_table(BIRDNET_PLUS_V3_0_12K, LABEL_FIXTURES)

        # In label order
        gun, blackbird = service._model_labels(["Turdus merula_Common Blackbird", "Gun_Gun"])

        assert blackbird.common_names["de"] == "Amsel"
        assert gun.record_type == "sound_class"
        assert gun.category == "environment"
