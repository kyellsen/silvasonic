"""The runtimes that run a model's files: LiteRT for V2.4, ONNX Runtime for V3.0.

The worker sees two things of a model: an :class:`AcousticEngine`, which
turns one window of audio into a score per class, and a :class:`RangeModel`,
which says how plausible each species is at a place and week.  What differs
between the runtimes stays here: V2.4 returns logits, V3.0 probabilities with
the sigmoid in its graph; V2.4 hears 48 kHz, V3.0 32 kHz.

The Recorder delivers 48 kHz (ADR-0011) and is not touched for a model that
needs another rate: the worker resamples (:func:`resample`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

import numpy as np
import soxr
from silvasonic.birdnet.models import BirdnetModel

#: BirdNET's threshold for a species to be expected at a place and week.
RANGE_THRESHOLD = 0.03

#: Probabilities are kept this far from 0 and 1 before taking their logit.
_EPSILON = 1e-7


def adjusted_sensitivity(sensitivity: float) -> float:
    """The slope BirdNET applies to a logit for a ``sensitivity`` setting, 0.5 to 1.5."""
    return max(0.5, min(1.0 - (sensitivity - 1.0), 1.5))


def flat_sigmoid(logits: np.ndarray, slope: float) -> np.ndarray:
    """BirdNET's sigmoid of logits with the slope of :func:`adjusted_sensitivity`."""
    return 1.0 / (1.0 + np.exp(-slope * np.clip(logits, -15, 15)))


def rescale_probabilities(probabilities: np.ndarray, slope: float) -> np.ndarray:
    """The sensitivity applied to probabilities: back to logits, then :func:`flat_sigmoid`.

    At the default slope of 1 the probabilities are returned as they are.
    """
    if slope == 1.0:
        return probabilities
    clipped = np.clip(probabilities, _EPSILON, 1.0 - _EPSILON)
    return flat_sigmoid(np.log(clipped / (1.0 - clipped)), slope)


def resample(audio: np.ndarray, from_hz: int, to_hz: int) -> np.ndarray:
    """``audio`` at ``to_hz``, as float32; the same array if the rates agree."""
    if from_hz == to_hz:
        return audio
    return soxr.resample(audio, from_hz, to_hz, quality="HQ").astype(np.float32, copy=False)


class AcousticEngine(Protocol):
    """One acoustic model, ready to score windows."""

    #: The rate of the audio it takes.
    sample_rate_hz: int
    #: The length of one window at that rate.
    window_samples: int

    def scores(self, window: np.ndarray, sensitivity: float) -> np.ndarray:
        """A score from 0 to 1 per class for one window of ``window_samples``."""
        ...


class RangeModel(Protocol):
    """A model of which species occur where and when."""

    def probabilities(self, latitude: float, longitude: float, week: int) -> np.ndarray:
        """One value per class of the range model, for a place and a BirdNET week (1 to 48)."""
        ...


class LiteRtEngine:
    """A LiteRT interpreter whose output is logits (BirdNET V2.4)."""

    def __init__(self, interpreter: Any, sample_rate_hz: int, window_samples: int) -> None:
        """Wrap an interpreter whose tensors are allocated."""
        self.interpreter = interpreter
        self.sample_rate_hz = sample_rate_hz
        self.window_samples = window_samples
        self._input = interpreter.get_input_details()[0]["index"]
        self._output = interpreter.get_output_details()[0]["index"]

    def scores(self, window: np.ndarray, sensitivity: float) -> np.ndarray:
        """Run the window and apply the sensitivity to the logits."""
        self.interpreter.set_tensor(self._input, window.reshape(1, self.window_samples))
        self.interpreter.invoke()
        logits = self.interpreter.get_tensor(self._output)[0]
        return flat_sigmoid(logits, adjusted_sensitivity(sensitivity))


class OnnxEngine:
    """An ONNX Runtime session whose output is probabilities (BirdNET+ V3.0)."""

    def __init__(self, session: Any, sample_rate_hz: int, window_samples: int) -> None:
        """Wrap a session with one audio input and a ``predictions`` output."""
        self.session = session
        self.sample_rate_hz = sample_rate_hz
        self.window_samples = window_samples
        self._input = session.get_inputs()[0].name

    def scores(self, window: np.ndarray, sensitivity: float) -> np.ndarray:
        """Run the window and apply the sensitivity to the probabilities."""
        batch = window.reshape(1, self.window_samples).astype(np.float32, copy=False)
        probabilities = self.session.run(["predictions"], {self._input: batch})[0][0]
        return rescale_probabilities(probabilities, adjusted_sensitivity(sensitivity))


class LiteRtRangeModel:
    """BirdNET V2.4's meta model."""

    def __init__(self, interpreter: Any) -> None:
        """Wrap an interpreter whose tensors are allocated."""
        self.interpreter = interpreter
        self._input = interpreter.get_input_details()[0]["index"]
        self._output = interpreter.get_output_details()[0]["index"]

    def probabilities(self, latitude: float, longitude: float, week: int) -> np.ndarray:
        """Run the place and week."""
        self.interpreter.set_tensor(
            self._input, np.array([[latitude, longitude, week]], dtype=np.float32)
        )
        self.interpreter.invoke()
        return self.interpreter.get_tensor(self._output)[0]


class OnnxRangeModel:
    """BirdNET+ V3.0's geo-model."""

    def __init__(self, session: Any) -> None:
        """Wrap a session with one ``[batch, 3]`` input and a ``probabilities`` output."""
        self.session = session
        self._input = session.get_inputs()[0].name

    def probabilities(self, latitude: float, longitude: float, week: int) -> np.ndarray:
        """Run the place and week."""
        place = np.array([[latitude, longitude, week]], dtype=np.float32)
        return self.session.run(["probabilities"], {self._input: place})[0][0]


def allowed_classes(
    probabilities: np.ndarray, geo_index: np.ndarray, threshold: float = RANGE_THRESHOLD
) -> np.ndarray:
    """Which classes of the acoustic model are plausible: a boolean per class.

    ``geo_index`` gives each class its position in ``probabilities``; a class
    without one (a sound class) is always allowed.
    """
    known = geo_index >= 0
    allowed = np.ones(len(geo_index), dtype=bool)
    allowed[known] = probabilities[geo_index[known]] >= threshold
    return allowed


def _onnx_session(path: Path, threads: int) -> Any:
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    return ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])


def _litert_interpreter(path: Path, threads: int) -> Any:
    from ai_edge_litert.interpreter import Interpreter

    interpreter = Interpreter(model_path=str(path), num_threads=threads)
    interpreter.allocate_tensors()
    return interpreter


def load_engine(model: BirdnetModel, model_dir: Path, threads: int) -> AcousticEngine:
    """Load the acoustic model of ``model`` from its pinned weights in ``model_dir``."""
    path = model_dir / model.acoustic.weights.name
    window = int(model.window_s * model.sample_rate_hz)
    if model.runtime == "onnx":
        return OnnxEngine(_onnx_session(path, threads), model.sample_rate_hz, window)
    return LiteRtEngine(_litert_interpreter(path, threads), model.sample_rate_hz, window)


def load_range_model(model: BirdnetModel, model_dir: Path) -> RangeModel:
    """Load the range model of ``model``, on one thread: it runs once per week and place."""
    path = model_dir / model.geo.weights.name
    if model.runtime == "onnx":
        return OnnxRangeModel(_onnx_session(path, 1))
    return LiteRtRangeModel(_litert_interpreter(path, 1))
