"""ONNX Runtime inference behind BirdNET+ V3.0: scores, sensitivity, resampling, range filter."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
from silvasonic.birdnet import engine as engine_module
from silvasonic.birdnet.engine import (
    RANGE_THRESHOLD,
    OnnxEngine,
    OnnxRangeModel,
    adjusted_sensitivity,
    allowed_classes,
    flat_sigmoid,
    load_engine,
    load_range_model,
    resample,
    rescale_probabilities,
)
from silvasonic.birdnet.models import (
    BIRDNET_PLUS_V3_0_10K_BNL,
    BIRDNET_PLUS_V3_0_12K,
    BIRDNET_PLUS_V3_0_12K_FP16,
)


class FakeSession:
    """An ONNX Runtime session that returns fixed outputs and records each run."""

    def __init__(self, output: np.ndarray, input_name: str = "input") -> None:
        """Return ``output`` from every run; the one input is called ``input_name``."""
        self.output = output
        self.input_name = input_name
        self.runs: list[tuple[list[str], dict[str, np.ndarray]]] = []

    def get_inputs(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=self.input_name)]

    def run(self, names: list[str], feed: dict[str, np.ndarray]) -> list[np.ndarray]:
        self.runs.append((names, feed))
        return [self.output]


@pytest.mark.unit
class TestSensitivity:
    """BirdNET's sensitivity is a slope on the logit."""

    @pytest.mark.parametrize(
        ("sensitivity", "slope"),
        [(1.0, 1.0), (0.75, 1.25), (1.25, 0.75), (0.5, 1.5), (1.5, 0.5), (0.0, 1.5), (2.0, 0.5)],
    )
    def test_slope_of_a_sensitivity(self, sensitivity: float, slope: float) -> None:
        """Higher sensitivity flattens the curve; the slope stays between 0.5 and 1.5."""
        assert adjusted_sensitivity(sensitivity) == pytest.approx(slope)

    def test_flat_sigmoid_clips_logits(self) -> None:
        """A logit beyond ±15 counts as ±15."""
        assert flat_sigmoid(np.array([100.0]), 1.0) == pytest.approx(
            flat_sigmoid(np.array([15.0]), 1.0)
        )
        assert flat_sigmoid(np.array([-100.0]), 1.0) == pytest.approx(
            flat_sigmoid(np.array([-15.0]), 1.0)
        )

    def test_default_slope_leaves_probabilities_alone(self) -> None:
        """At sensitivity 1 V3.0's probabilities are its scores, unchanged."""
        probabilities = np.array([0.0, 0.2, 0.999], dtype=np.float32)
        assert rescale_probabilities(probabilities, 1.0) is probabilities

    @pytest.mark.parametrize("sensitivity", [0.5, 0.8, 1.0, 1.3, 1.5])
    def test_rescaling_probabilities_matches_logit_sigmoid(self, sensitivity: float) -> None:
        """Probabilities rescaled equal the flat sigmoid applied to the same logits."""
        logits = np.linspace(-12, 12, 49)
        slope = adjusted_sensitivity(sensitivity)
        probabilities = 1.0 / (1.0 + np.exp(-logits))
        np.testing.assert_allclose(
            rescale_probabilities(probabilities, slope), flat_sigmoid(logits, slope), atol=1e-6
        )

    def test_certain_probabilities_stay_finite(self) -> None:
        """0 and 1 have no logit: they are kept a hair inside before rescaling."""
        scores = rescale_probabilities(np.array([0.0, 1.0]), 1.5)
        assert np.all(np.isfinite(scores))
        assert scores[0] < 1e-6
        assert scores[1] > 1 - 1e-6


@pytest.mark.unit
class TestResample:
    """The worker hears 48 kHz and hands V3.0 audio at 32 kHz."""

    def test_same_rate_is_the_same_array(self) -> None:
        """Matching rates compute and copy nothing."""
        audio = np.zeros(32_000, dtype=np.float32)
        assert resample(audio, 32_000, 32_000) is audio

    def test_48k_to_32k_keeps_duration_and_pitch(self) -> None:
        """One second stays one second, a 1 kHz tone stays at 1 kHz, as float32."""
        t = np.arange(48_000) / 48_000
        tone = np.sin(2 * np.pi * 1_000 * t).astype(np.float32)
        heard = resample(tone, 48_000, 32_000)
        assert heard.dtype == np.float32
        assert len(heard) == 32_000
        spectrum = np.abs(np.fft.rfft(heard))
        assert np.argmax(spectrum) == 1_000  # bins are 1 Hz apart for 1 s


@pytest.mark.unit
class TestEngines:
    """ONNX Runtime engines give a score from 0 to 1 per class."""

    def test_onnx_takes_probabilities_as_they_are(self) -> None:
        """V3.0's sigmoid is in its graph: at sensitivity 1 the output is the score."""
        session = FakeSession(np.array([[0.1, 0.8, 0.95]], dtype=np.float32), input_name="audio")
        engine = OnnxEngine(session, 32_000, 96_000)

        scores = engine.scores(np.zeros(96_000, dtype=np.float64), 1.0)

        np.testing.assert_allclose(scores, [0.1, 0.8, 0.95])
        (names, feed), *_ = session.runs
        assert names == ["predictions"]  # the embeddings are not computed into the result
        assert feed["audio"].shape == (1, 96_000)
        assert feed["audio"].dtype == np.float32

    def test_onnx_applies_the_sensitivity(self) -> None:
        """Another sensitivity rescales the probabilities via the logit slope."""
        session = FakeSession(np.array([[0.1, 0.8]], dtype=np.float32))
        engine = OnnxEngine(session, 32_000, 96_000)
        scores = engine.scores(np.zeros(96_000, dtype=np.float32), 0.5)
        np.testing.assert_allclose(
            scores, rescale_probabilities(np.array([0.1, 0.8]), 1.5), rtol=1e-5
        )

    def test_onnx_range_model_takes_place_and_week(self) -> None:
        """One row: latitude, longitude, BirdNET week."""
        session = FakeSession(np.array([[0.5, 0.01]], dtype=np.float32))
        probabilities = OnnxRangeModel(session).probabilities(53.5, 10.0, 21)
        np.testing.assert_allclose(probabilities, [0.5, 0.01])
        (names, feed), *_ = session.runs
        assert names == ["probabilities"]
        np.testing.assert_allclose(feed["input"], [[53.5, 10.0, 21.0]])


@pytest.mark.unit
class TestAllowedClasses:
    """The range model decides by each class's own position in its output."""

    def test_by_position_with_sound_classes_always_allowed(self) -> None:
        """Class i is judged by ``probabilities[geo_index[i]]``; -1 is never filtered."""
        probabilities = np.array([0.02, 0.5, RANGE_THRESHOLD])
        geo_index = np.array([1, 0, 2, -1])
        assert allowed_classes(probabilities, geo_index).tolist() == [True, False, True, True]

    def test_threshold_is_birdnets(self) -> None:
        """0.03, as BirdNET's own analyzer uses it."""
        assert RANGE_THRESHOLD == 0.03


@pytest.mark.unit
class TestLoading:
    """Every V3.0 build loads on ONNX Runtime with a 3 s 32 kHz window."""

    @pytest.mark.parametrize(
        "model",
        [BIRDNET_PLUS_V3_0_12K, BIRDNET_PLUS_V3_0_12K_FP16, BIRDNET_PLUS_V3_0_10K_BNL],
    )
    def test_engine_loads_on_onnx(self, tmp_path: Path, model: Any) -> None:
        with patch.object(
            engine_module, "_onnx_session", return_value=FakeSession(np.zeros(1))
        ) as onnx:
            loaded = load_engine(model, tmp_path, 3)

        assert isinstance(loaded, OnnxEngine)
        assert loaded.window_samples == 96_000
        assert loaded.sample_rate_hz == 32_000
        onnx.assert_called_once_with(tmp_path / model.acoustic.weights.name, 3)

    @pytest.mark.parametrize(
        "model",
        [BIRDNET_PLUS_V3_0_12K, BIRDNET_PLUS_V3_0_10K_BNL],
    )
    def test_range_model_on_one_thread(self, tmp_path: Path, model: Any) -> None:
        """The range model runs once per week and place: one thread is enough."""
        with patch.object(
            engine_module, "_onnx_session", return_value=FakeSession(np.zeros(1))
        ) as onnx:
            loaded = load_range_model(model, tmp_path)

        assert isinstance(loaded, OnnxRangeModel)
        onnx.assert_called_once_with(tmp_path / model.geo.weights.name, 1)
