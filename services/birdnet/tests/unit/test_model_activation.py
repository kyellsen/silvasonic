"""The ``model`` setting picks the model the worker runs (ADR-0046).

The worker loads the model at the start, loads another when the setting
changes, and goes back to a smaller build in the chain when the new one fails
to load.  It falls back down to BNL rather than stand, holds when even BNL
cannot load, holds one model at a time, and does not try a failed value again
until the setting changes.  A model at another rate than the Recorder's 48 kHz
hears the same audio, resampled.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import weakref
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
import soundfile as sf
from silvasonic.birdnet.engine import OnnxEngine
from silvasonic.birdnet.labels import read_label_table
from silvasonic.birdnet.models import (
    BIRDNET_PLUS_V3_0_10K_BNL,
    BIRDNET_PLUS_V3_0_12K,
    BIRDNET_PLUS_V3_0_12K_FP16,
)
from silvasonic.birdnet.service import INPUT_SR, BirdNETService, NonFiniteScoresError
from silvasonic.core.schemas.birdnet_models import MODEL_VARIABLE, SMALLEST, memory_of
from silvasonic.core.schemas.settings import BirdnetSettings, StationSettings
from silvasonic.test_utils.loops import budgeted
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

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


class RecordingEngine(OnnxEngine):
    """An engine at a rate of its own that keeps every window it is given."""

    def __init__(
        self,
        sample_rate_hz: int,
        n_classes: int = 1,
        score_fn: Callable[[np.ndarray, float], np.ndarray] | None = None,
    ) -> None:
        """Three seconds at ``sample_rate_hz``, scoring every class 0."""
        session = MagicMock()
        session.get_inputs.return_value = [SimpleNamespace(name="audio")]
        super().__init__(session, sample_rate_hz, 3 * sample_rate_hz)
        self.windows: list[np.ndarray] = []
        self.n_classes = n_classes
        self._score_fn = score_fn

    def scores(self, window: np.ndarray, sensitivity: float) -> np.ndarray:
        if self._score_fn is not None:
            return self._score_fn(window, sensitivity)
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
class TestLivenessDuringAnalysis:
    """The watchdog holds while windows return, and lapses when one never does."""

    @staticmethod
    def _clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
        """The health monitor's monotonic clock, advanced by the test."""
        now = [1000.0]
        monkeypatch.setattr(
            "silvasonic.core.health.time", SimpleNamespace(monotonic=lambda: now[0])
        )
        return now

    async def test_an_analysis_longer_than_the_limit_stays_live(
        self, service: BirdNETService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Four windows of 40 s each: 160 s in all, never 60 s without a touch."""
        now = self._clock(monkeypatch)
        path = tmp_path / "quiet.wav"
        sf.write(str(path), np.zeros(10 * INPUT_SR, dtype=np.float32), INPUT_SR)
        live: list[bool] = []

        def scores(window: np.ndarray, sensitivity: float) -> np.ndarray:
            now[0] += 40.0
            live.append(service.health.is_live())
            return np.zeros(1, dtype=np.float32)

        engine = RecordingEngine(INPUT_SR, score_fn=scores)
        recording = MagicMock()
        recording.started_at = datetime(2026, 6, 15, 6, 0, 0, tzinfo=UTC)

        with patch(
            "silvasonic.birdnet.service.asyncio.get_running_loop", return_value=_inline_loop()
        ):
            await service._process_recording(
                recording, path, engine, ["A_a"], np.array([True]), False
            )

        assert live == [True] * 4
        assert service.health.is_live()

    async def test_each_model_load_touches_the_watchdog_first(
        self, service: BirdNETService, model_runtime: SimpleNamespace
    ) -> None:
        """A switch loads up to two models in a row; each starts the interval afresh."""
        order: list[str] = []
        model_runtime.load_engine.side_effect = lambda *_a, **_k: order.append("load")

        with patch.object(service.health, "touch", side_effect=lambda: order.append("touch")):
            await service._activate_model("birdnet-plus-3.0-12k")
            await service._activate_model("birdnet-plus-3.0-10k-bnl")

        assert order == ["touch", "load", "touch", "load"]

    async def test_an_inference_that_does_not_return_lapses_the_watchdog(
        self, service: BirdNETService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No touch comes from the executor thread: the Controller sees the stuck worker."""
        now = self._clock(monkeypatch)
        path = tmp_path / "quiet.wav"
        sf.write(str(path), np.zeros(10 * INPUT_SR, dtype=np.float32), INPUT_SR)
        seen: dict[str, Any] = {}

        def scores(window: np.ndarray, sensitivity: float) -> np.ndarray:
            now[0] += 61.0  # still inside the first window
            seen["status"] = service.health.get_status()
            raise RuntimeError("stands for an inference that never returns")

        engine = RecordingEngine(INPUT_SR, score_fn=scores)
        recording = MagicMock()
        recording.started_at = datetime(2026, 6, 15, 6, 0, 0, tzinfo=UTC)

        with (
            patch(
                "silvasonic.birdnet.service.asyncio.get_running_loop",
                return_value=_inline_loop(),
            ),
            pytest.raises(RuntimeError),
        ):
            await service._process_recording(
                recording, path, engine, ["A_a"], np.array([True]), False
            )

        assert (seen["status"]["live"], seen["status"]["status"]) == (False, "error")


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
        hit_at = {2}  # third window
        seen: list[np.ndarray] = []

        def scores(window: np.ndarray, sensitivity: float) -> np.ndarray:
            seen.append(window)
            return np.array([0.9 if len(seen) - 1 in hit_at else 0.0])

        engine = RecordingEngine(32_000, score_fn=scores)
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
    service: BirdNETService,
    switch_to: str,
    recordings: int = 2,
    process: Any = None,
    finish: AsyncMock | None = None,
) -> tuple[Any, MagicMock]:
    """Run the loop over ``recordings`` recordings; the setting changes after the first.

    Returns:
        The mocks that stood in for ``_process_recording`` and
        ``_get_allowed_species_mask``.
    """
    recording = MagicMock()
    recording.id = "rec"
    recording.started_at = datetime(2026, 6, 15, 6, 0, 0, tzinfo=UTC)
    recording.processed_path = "mic/data/processed/seg.wav"
    recording.analysis_state = {}
    claims = 0

    async def claim() -> Any:
        nonlocal claims
        claims += 1
        if claims == recordings:
            service._shutdown_event.set()
        return recording

    refreshes = 0

    async def refresh() -> None:
        nonlocal refreshes
        refreshes += 1
        if refreshes == 2:
            assert service.birdnet_config is not None
            service.birdnet_config = service.birdnet_config.model_copy(update={"model": switch_to})

    process = process or AsyncMock(return_value=[])
    with (
        patch("silvasonic.birdnet.service.get_session", return_value=FakeSessionCtx()),
        patch.object(service, "_refresh_config", side_effect=refresh),
        # Budgeted: a loop that lost its sleep fails at once instead of spinning
        patch.object(service, "_claim_next_recording", new=AsyncMock(side_effect=budgeted(claim))),
        patch.object(service, "_finish_recording", new=finish or AsyncMock()),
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
        service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-10k-bnl")
        service._shutdown_event.set()

        await service.run()

        model = model_runtime.load_engine.call_args.args[0]
        assert model is BIRDNET_PLUS_V3_0_10K_BNL
        model_runtime.read_label_table.assert_called_once()
        assert model_runtime.read_label_table.call_args.args[0] is BIRDNET_PLUS_V3_0_10K_BNL
        model_registration.assert_awaited_once_with(BIRDNET_PLUS_V3_0_10K_BNL)
        assert service.model is BIRDNET_PLUS_V3_0_10K_BNL
        assert service.model_id == BIRDNET_PLUS_V3_0_10K_BNL.acoustic.id
        assert service.geo_model_id == BIRDNET_PLUS_V3_0_10K_BNL.geo.id

    async def test_a_changed_setting_loads_the_other_model(
        self, service: BirdNETService, model_runtime: SimpleNamespace, model_registration: AsyncMock
    ) -> None:
        """The next recording runs on the new model, with species masks built anew."""
        old, new = MagicMock(name="12k"), MagicMock(name="bnl")
        model_runtime.load_engine.side_effect = [old, new]

        process, mask = await _run_two_recordings(service, "birdnet-plus-3.0-10k-bnl")

        assert [c.args[2] for c in process.call_args_list] == [old, new]
        assert service.model is BIRDNET_PLUS_V3_0_10K_BNL
        assert [c.args[0] for c in model_registration.await_args_list] == [
            BIRDNET_PLUS_V3_0_12K,
            BIRDNET_PLUS_V3_0_10K_BNL,
        ]
        # Same week both times: only a cleared cache builds the mask again
        assert mask.call_count == 2

    async def test_a_model_that_fails_to_load_brings_the_old_one_back(
        self, service: BirdNETService, model_runtime: SimpleNamespace, model_registration: AsyncMock
    ) -> None:
        """The old model was released for the new one: the chain reloads it, analysis goes on."""
        service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-10k-bnl")
        old, again = MagicMock(name="bnl"), MagicMock(name="bnl again")
        model_runtime.load_engine.side_effect = [old, RuntimeError("no such file"), again]

        process, mask = await _run_two_recordings(service, "birdnet-plus-3.0-12k-fp16")

        assert [c.args[2] for c in process.call_args_list] == [old, again]
        assert service.model is BIRDNET_PLUS_V3_0_10K_BNL
        assert service.model_id == BIRDNET_PLUS_V3_0_10K_BNL.acoustic.id
        assert service.failed_model == "birdnet-plus-3.0-12k-fp16"
        assert [c.args[0] for c in model_registration.await_args_list] == [
            BIRDNET_PLUS_V3_0_10K_BNL,
            BIRDNET_PLUS_V3_0_10K_BNL,
        ]
        # The masks went with the released model and are built again
        assert mask.call_count == 2

    async def test_a_failed_value_is_not_tried_again_until_the_setting_changes(
        self, service: BirdNETService, model_runtime: SimpleNamespace
    ) -> None:
        """Every try reads and hashes hundreds of megabytes: one try per value of the setting."""
        service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-10k-bnl")
        model_runtime.load_engine.side_effect = [
            MagicMock(name="bnl"),
            RuntimeError("no such file"),
            MagicMock(name="bnl again"),
        ]

        await _run_two_recordings(service, "birdnet-plus-3.0-12k-fp16", recordings=4)

        assert model_runtime.load_engine.call_count == 3
        assert service.model is BIRDNET_PLUS_V3_0_10K_BNL

    async def test_a_changed_setting_clears_the_failed_value(
        self, service: BirdNETService, model_runtime: SimpleNamespace
    ) -> None:
        """Set to the running model, the failed value is forgotten; set back, it is tried again."""
        service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-10k-bnl")
        service.failed_model = "birdnet-plus-3.0-12k-fp16"
        new = MagicMock(name="fp16")
        model_runtime.load_engine.side_effect = [MagicMock(name="bnl"), new]

        process, _ = await _run_two_recordings(service, "birdnet-plus-3.0-12k-fp16")

        # The start (setting birdnet-plus-3.0-10k-bnl) cleared it, so the change loads FP16
        assert process.call_args_list[-1].args[2] is new
        assert service.failed_model is None

    async def test_the_old_model_is_released_before_the_new_one_loads(
        self, service: BirdNETService, model_runtime: SimpleNamespace
    ) -> None:
        """Old and new together would exceed the worker's memory limit: one model at a time."""

        class Engine:
            """An engine nothing else refers to."""

        engines: list[weakref.ref[Engine]] = []
        held_at_load: list[tuple[bool, bool, bool]] = []

        def load(*_args: Any) -> Engine:
            gc.collect()
            held_at_load.append(
                (
                    any(ref() is not None for ref in engines),
                    service.label_table is not None,
                    service.range_model is not None,
                )
            )
            engine = Engine()
            engines.append(weakref.ref(engine))
            return engine

        model_runtime.load_engine.side_effect = load

        async def process(*_args: Any) -> list[Any]:
            service.range_model = MagicMock(name="range model of the model in use")
            return []

        await _run_two_recordings(service, "birdnet-plus-3.0-10k-bnl", process=process)

        assert held_at_load == [(False, False, False), (False, False, False)]
        assert service.model is BIRDNET_PLUS_V3_0_10K_BNL


@pytest.mark.unit
@pytest.mark.asyncio
class TestFallbackAtStart:
    """A value the settings accept but the worker cannot load does not stop the analysis."""

    async def test_falls_back_to_bnl_and_says_so(
        self, service: BirdNETService, model_runtime: SimpleNamespace, model_registration: AsyncMock
    ) -> None:
        """No crash loop: BNL runs, the error is logged once, the value waits for a change."""
        service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-12k-fp16")
        model_runtime.load_engine.side_effect = [RuntimeError("not in the image"), MagicMock()]
        service._shutdown_event.set()

        with patch("silvasonic.birdnet.service.log") as log:
            await service.run()

        assert service.model is BIRDNET_PLUS_V3_0_10K_BNL
        assert service.failed_model == "birdnet-plus-3.0-12k-fp16"
        model_registration.assert_awaited_once_with(BIRDNET_PLUS_V3_0_10K_BNL)
        [fallback] = [c for c in log.error.call_args_list if c.args[0] == "birdnet.model_fallback"]
        assert fallback.kwargs["model"] == "birdnet-plus-3.0-12k-fp16"
        assert fallback.kwargs["running_on"] == "birdnet-plus-3.0-10k-bnl"
        assert fallback.kwargs["error"] == "not in the image"
        assert service.health.get_status()["components"]["birdnet"]["healthy"] is True

    async def test_the_failed_model_is_collected_before_bnl_loads(
        self, service: BirdNETService, model_runtime: SimpleNamespace
    ) -> None:
        """A half-loaded model in a reference cycle must not sit beside BNL."""
        steps: list[str] = []

        def load(*_args: Any) -> MagicMock:
            steps.append("load")
            if len(steps) == 1:
                raise RuntimeError("row differs")
            return MagicMock()

        model_runtime.load_engine.side_effect = load
        service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-12k-fp16")
        service._shutdown_event.set()

        with patch("silvasonic.birdnet.service.gc.collect", side_effect=lambda: steps.append("gc")):
            await service.run()

        assert steps == ["load", "gc", "load"]

    async def test_holds_only_when_bnl_itself_does_not_load(
        self,
        service: BirdNETService,
        model_runtime: SimpleNamespace,
        stop_soon: Callable[[BirdNETService], None],
    ) -> None:
        """Without any model there is nothing to run: the worker holds and says why.

        It does not end: systemd would restart the worker within seconds, and
        every start reads and hashes the model files.
        """
        service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-10k-bnl")
        model_runtime.load_engine.side_effect = RuntimeError("no model files")
        stop_soon(service)

        await service.run()

        assert service._shutdown_event.is_set(), "run() returned before it was stopped"
        assert model_runtime.load_engine.call_count == 1
        birdnet = service.health.get_status()["components"]["birdnet"]
        assert birdnet["healthy"] is False
        assert "no model files" in birdnet["details"]
        assert "unbounded" in birdnet["details"]
        assert f"{memory_of(SMALLEST).peak_mib} MiB" in birdnet["details"]

    async def test_ends_when_neither_the_new_nor_the_old_model_loads(
        self, service: BirdNETService, model_runtime: SimpleNamespace
    ) -> None:
        """The old model ran minutes ago: end for a fresh process instead of holding for good.

        A fresh process steps down the chain from the start, or holds when even
        BNL does not load.
        """
        service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-10k-bnl")
        model_runtime.load_engine.side_effect = [
            MagicMock(name="bnl"),
            RuntimeError("no such file"),
            RuntimeError("out of memory"),
        ]

        process, _ = await _run_two_recordings(service, "birdnet-plus-3.0-12k-fp16", recordings=3)

        assert not service._shutdown_event.is_set(), "run() should end on its own"
        process.assert_awaited_once()
        birdnet = service.health.get_status()["components"]["birdnet"]
        assert birdnet["healthy"] is False
        assert birdnet["details"] == "no model could be loaded"


@pytest.mark.unit
@pytest.mark.asyncio
class TestTheModelsOwnClasses:
    """Range filter and species rows follow the label table of the model in use."""

    async def test_another_model_gets_its_own_range_model(self, service: BirdNETService) -> None:
        """The range model of the old model is dropped; the next mask loads the new one."""
        service.range_model = MagicMock(name="old range model")
        await service._activate_model("birdnet-plus-3.0-10k-bnl")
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

    async def test_unknown_label_raises_instead_of_falling_back(
        self, service: BirdNETService
    ) -> None:
        """A label absent from the loaded V3.0 table is a mismatch, not filed as 'other'."""
        service.label_table = read_label_table(BIRDNET_PLUS_V3_0_12K, LABEL_FIXTURES)

        with pytest.raises(KeyError):
            service._model_labels(["Unknown species_Unknown"])

    async def test_model_labels_requires_loaded_label_table(self, service: BirdNETService) -> None:
        """Calling _model_labels before a label table is loaded raises instead of guessing."""
        service.label_table = None

        with pytest.raises(RuntimeError):
            service._model_labels(["Turdus merula_Common Blackbird"])

    async def test_the_range_model_is_released_once_the_mask_is_built(
        self, service: BirdNETService
    ) -> None:
        """Masks are cached per week: the range model must not stay resident between weeks."""
        service.label_table = read_label_table(BIRDNET_PLUS_V3_0_12K, LABEL_FIXTURES)

        class Range:
            """A range model nothing else refers to."""

            def probabilities(self, *_args: Any) -> np.ndarray:
                return np.array([0.5, 0.5, 0.5])

        built: list[weakref.ref[Range]] = []

        def load(*_args: Any) -> Range:
            model = Range()
            built.append(weakref.ref(model))
            return model

        with patch("silvasonic.birdnet.service.load_range_model", side_effect=load):
            _, active = service._get_allowed_species_mask(service.label_table.names, 20)
            gc.collect()

        assert active is True
        assert service.range_model is None
        assert [ref() for ref in built] == [None]


@pytest.mark.unit
@pytest.mark.asyncio
class TestNonFiniteScores:
    """NaN or infinity from the model never ends a recording as analysed."""

    async def test_a_nan_window_raises(self, service: BirdNETService, tmp_path: Path) -> None:
        """``NaN >= min_confidence`` is false: unchecked, it would read as no detection."""
        path = tmp_path / "quiet.wav"
        sf.write(str(path), np.zeros(4 * INPUT_SR, dtype=np.float32), INPUT_SR)
        engine = RecordingEngine(
            INPUT_SR, n_classes=2, score_fn=lambda window, sensitivity: np.array([0.1, np.nan])
        )
        recording = MagicMock()
        recording.started_at = datetime(2026, 6, 15, 6, 0, 0, tzinfo=UTC)

        with (
            patch(
                "silvasonic.birdnet.service.asyncio.get_running_loop",
                return_value=_inline_loop(),
            ),
            pytest.raises(NonFiniteScoresError, match=r"window at 0\.0 s"),
        ):
            await service._process_recording(
                recording, path, engine, ["A_a", "B_b"], np.array([True, True]), False
            )

    async def test_the_recording_stays_claimed_for_another_try(
        self, service: BirdNETService
    ) -> None:
        """Not ``done``, not ``failed``: the claim stays ``running`` and is taken over later."""
        finish = AsyncMock()
        process = AsyncMock(side_effect=NonFiniteScoresError("NaN"))

        await _run_two_recordings(service, "auto", recordings=1, process=process, finish=finish)

        process.assert_awaited_once()
        finish.assert_not_awaited()
        assert service.stats.total_errors == 1


#: What aiosqlite raises through SQLAlchemy while another writer holds the lock.
LOCKED = OperationalError("INSERT INTO analysis_models", {}, Exception("database is locked"))


@pytest.mark.unit
@pytest.mark.asyncio
class TestLockedDatabaseAtRegistration:
    """A database that cannot take the model's row is waited out; the model is not failed."""

    async def test_at_the_start_the_model_waits_for_the_database(
        self,
        service: BirdNETService,
        model_runtime: SimpleNamespace,
        model_registration: AsyncMock,
        loop_wait: Callable[..., AsyncMock],
    ) -> None:
        """No fallback, no hold: the same model is registered once the database answers."""
        service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-10k-bnl")
        model_registration.side_effect = [LOCKED, None]

        # Wait #1 is the registration retry; wait #2 (the idle poll) ends the loop
        wait = loop_wait(service, shutdown_after=2)
        with patch.object(service, "_claim_next_recording", new=AsyncMock(side_effect=budgeted())):
            await service.run()

        assert model_runtime.load_engine.call_count == 1
        assert service.model is BIRDNET_PLUS_V3_0_10K_BNL
        assert service.failed_model is None
        assert [c.args[0] for c in model_registration.await_args_list] == [
            BIRDNET_PLUS_V3_0_10K_BNL,
            BIRDNET_PLUS_V3_0_10K_BNL,
        ]
        assert wait.await_args_list[0].args == (
            service._shutdown_event,
            service.env_settings.DB_RETRY_INTERVAL_S,
        )

    async def test_a_switch_is_not_failed_by_a_locked_database(
        self,
        service: BirdNETService,
        model_runtime: SimpleNamespace,
        model_registration: AsyncMock,
        loop_wait: Callable[..., AsyncMock],
    ) -> None:
        """The new model is registered after the wait and runs; nothing is marked failed."""
        old, new = MagicMock(name="12k"), MagicMock(name="bnl")
        model_runtime.load_engine.side_effect = [old, new]
        model_registration.side_effect = [None, LOCKED, None]

        # The second recording's claim ends the loop; the wait must not
        wait = loop_wait(service, shutdown_after=2)
        process, _ = await _run_two_recordings(service, "birdnet-plus-3.0-10k-bnl")

        assert [c.args[2] for c in process.call_args_list] == [old, new]
        assert service.model is BIRDNET_PLUS_V3_0_10K_BNL
        assert service.failed_model is None
        wait.assert_awaited_once_with(
            service._shutdown_event, service.env_settings.DB_RETRY_INTERVAL_S
        )

    async def test_shutdown_during_switch_registration_retry_exits_cleanly(
        self,
        service: BirdNETService,
        model_runtime: SimpleNamespace,
        model_registration: AsyncMock,
    ) -> None:
        """Shutdown during a switch's DB retry wait ends run() without failing the model."""
        service.env_settings.DB_RETRY_INTERVAL_S = 30.0
        switch_locked = asyncio.Event()
        calls = 0

        async def register(_model: Any) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                switch_locked.set()
                raise LOCKED

        model_registration.side_effect = register

        async def run_switch() -> None:
            await _run_two_recordings(service, "birdnet-plus-3.0-10k-bnl")

        with patch("silvasonic.birdnet.service.log") as log:
            task = asyncio.create_task(run_switch())
            try:
                await asyncio.wait_for(switch_locked.wait(), timeout=2.0)
                await asyncio.sleep(0.02)
                assert not task.done(), "run() should wait to retry the switch registration"
                service._shutdown_event.set()
                await asyncio.wait_for(task, timeout=0.5)
            finally:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

        assert service.failed_model is None
        error_events = [call.args[0] for call in log.error.call_args_list]
        assert "birdnet.model_change_failed" not in error_events
        birdnet = service.health.get_status()["components"]["birdnet"]
        assert birdnet["healthy"] is False
        assert birdnet["details"] == "database_unavailable"

    async def test_a_fault_of_the_code_is_not_retried(
        self,
        service: BirdNETService,
        model_runtime: SimpleNamespace,
        model_registration: AsyncMock,
        loop_wait: Callable[..., AsyncMock],
    ) -> None:
        """A TypeError is no locked database: the model counts as failed, BNL runs."""
        service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-12k-fp16")
        model_registration.side_effect = [TypeError("model_row() got 3 arguments"), None]

        loop_wait(service)
        with patch.object(service, "_claim_next_recording", new=AsyncMock(side_effect=budgeted())):
            await service.run()

        assert service.model is BIRDNET_PLUS_V3_0_10K_BNL
        assert [c.args[0] for c in model_registration.await_args_list] == [
            BIRDNET_PLUS_V3_0_12K_FP16,
            BIRDNET_PLUS_V3_0_10K_BNL,
        ]

    async def test_a_conflicting_row_is_still_final(
        self,
        service: BirdNETService,
        model_registration: AsyncMock,
        stop_soon: Callable[[BirdNETService], None],
    ) -> None:
        """A row that describes the model differently is not retried: the worker holds."""
        from silvasonic.core.database.analysis_models import AnalysisModelConflictError

        service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-10k-bnl")
        model_registration.side_effect = AnalysisModelConflictError("different license")
        stop_soon(service)

        await service.run()

        model_registration.assert_awaited_once()
        assert service.health.get_status()["components"]["birdnet"]["healthy"] is False


@pytest.mark.unit
@pytest.mark.asyncio
class TestCommonNamesOnLoad:
    """A load adds missing languages to the species rows; a failure costs only the names."""

    @staticmethod
    def _table() -> Any:
        return SimpleNamespace(labels=())

    async def test_the_rows_of_the_models_classes(self, service: BirdNETService) -> None:
        with (
            patch(
                "silvasonic.birdnet.service.add_missing_common_names",
                new=AsyncMock(return_value=3),
            ) as add,
            capture_logs() as logs,
        ):
            await service._add_missing_common_names(BIRDNET_PLUS_V3_0_12K, self._table())

        assert add.await_args is not None
        assert add.await_args.args == ((),)
        (event,) = [e for e in logs if e["event"] == "birdnet.common_names_added"]
        assert event["species"] == 3
        assert event["label_set"] == BIRDNET_PLUS_V3_0_12K.acoustic.label_set

    async def test_a_database_error_is_logged_and_the_load_goes_on(
        self, service: BirdNETService
    ) -> None:
        with (
            patch(
                "silvasonic.birdnet.service.add_missing_common_names",
                side_effect=OperationalError("UPDATE", {}, Exception("database is locked")),
            ),
            capture_logs() as logs,
        ):
            await service._add_missing_common_names(BIRDNET_PLUS_V3_0_12K, self._table())

        (event,) = [e for e in logs if e["event"] == "birdnet.common_names_not_added"]
        assert event["log_level"] == "warning"
        assert event["error_type"] == "OperationalError"


@pytest.mark.unit
@pytest.mark.asyncio
class TestNoSwitchForAFixedChoice:
    """The loop loads another model only when the value it was loaded for changes."""

    async def test_the_controllers_choice_holds_for_the_containers_life(
        self, tmp_path: Path, model_runtime: SimpleNamespace
    ) -> None:
        """The Controller recreates the worker for another choice; loading here would be twice."""
        with patch.dict("os.environ", {MODEL_VARIABLE: BIRDNET_PLUS_V3_0_10K_BNL.key}):
            service = _fresh_service(tmp_path)

        await _run_two_recordings(service, BIRDNET_PLUS_V3_0_12K.key, recordings=3)

        loaded = [c.args[0] for c in model_runtime.load_engine.call_args_list]
        assert loaded == [BIRDNET_PLUS_V3_0_10K_BNL]

    async def test_auto_is_not_loaded_again_in_every_cycle(
        self, tmp_path: Path, model_runtime: SimpleNamespace
    ) -> None:
        """``auto`` is no model's key: the loop compares the setting, not the model."""
        service = _fresh_service(tmp_path)
        service.birdnet_config = BirdnetSettings(model="auto")

        await _run_two_recordings(service, "auto", recordings=3)

        loaded = [c.args[0] for c in model_runtime.load_engine.call_args_list]
        assert loaded == [BIRDNET_PLUS_V3_0_12K]


def _fresh_service(tmp_path: Path) -> BirdNETService:
    with patch.dict(
        "os.environ",
        {"SILVASONIC_INSTANCE_ID": "birdnet-test", "SILVASONIC_WORKSPACE_DIR": str(tmp_path)},
    ):
        service = BirdNETService()
    service.birdnet_config = BirdnetSettings()
    service.station_config = StationSettings(latitude=53.5, longitude=10.0)
    return service
