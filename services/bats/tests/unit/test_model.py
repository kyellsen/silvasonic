"""Unit tests for the model wrapper; the ONNX session itself is faked."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
from silvasonic.bats import model as model_module
from silvasonic.bats.model import (
    BACKGROUND,
    BATCH_WINDOWS,
    LABELS,
    MODEL_FILE,
    MODEL_INFO,
    MODEL_LICENCE,
    MODEL_NAME,
    MODEL_SHA256,
    MODEL_SIZE_BYTES,
    MODEL_VERSION,
    BsgBatModel,
    ModelFileError,
    file_sha256,
    sigmoid,
)
from silvasonic.bats.spectrogram import N_MELS, WINDOW_FRAMES


class FakeSession:
    """Stands in for ``onnxruntime.InferenceSession``."""

    def __init__(self) -> None:
        """Remember the shape of every batch."""
        self.batches: list[tuple[int, ...]] = []

    def run(self, outputs: list[str], feeds: dict[str, np.ndarray]) -> list[np.ndarray]:
        assert outputs == ["logits"]
        batch = feeds["spectrogram"]
        assert batch.dtype == np.float32
        assert batch.flags["C_CONTIGUOUS"]
        self.batches.append(batch.shape)
        logits = np.full((len(batch), len(LABELS)), -4.0, dtype=np.float32)
        # The logit of class 3 carries the segment's first value, to tell rows apart
        logits[:, 3] = batch[:, 0, 0, 0]
        return [logits]


@pytest.fixture
def model_dir(tmp_path: Path) -> Path:
    """A model directory with a stand-in weights file."""
    (tmp_path / MODEL_FILE).write_bytes(b"not the real weights")
    return tmp_path


@pytest.mark.unit
class TestConstants:
    """What the worker records about its model."""

    def test_labels(self) -> None:
        assert len(LABELS) == 22
        assert LABELS[BACKGROUND] == "Background"
        assert LABELS[-1] == "Background"
        assert len(set(LABELS)) == 22

    def test_provenance_constants(self) -> None:
        assert MODEL_NAME == "BSG-BAT"
        assert MODEL_VERSION == "0.21"
        assert MODEL_LICENCE == "CC-BY-4.0"
        assert MODEL_VERSION in MODEL_FILE
        assert re.fullmatch(r"[0-9a-f]{64}", MODEL_SHA256)

    def test_analysis_models_row(self) -> None:
        """The row the detections name describes the file the worker checks (ADR-0046)."""
        assert MODEL_INFO.id == "bsg-bat-0-21-42f209d0"
        assert MODEL_INFO.analyzer == "bats"
        assert (MODEL_INFO.name, MODEL_INFO.version) == (MODEL_NAME, MODEL_VERSION)
        assert MODEL_INFO.weights_sha256 == MODEL_SHA256
        assert MODEL_INFO.license == MODEL_LICENCE
        assert MODEL_INFO.label_set == "bsg-bat-0-21"
        assert MODEL_INFO.source_url is not None
        assert MODEL_INFO.source_url.endswith(f"/{MODEL_FILE}")
        (weights,) = MODEL_INFO.files
        assert (weights.role, weights.name, weights.sha256) == ("weights", MODEL_FILE, MODEL_SHA256)
        assert weights.size_bytes == MODEL_SIZE_BYTES


@pytest.mark.unit
class TestHelpers:
    """Hashing and the sigmoid."""

    def test_file_sha256(self, tmp_path: Path) -> None:
        path = tmp_path / "blob"
        data = bytes(range(256)) * 5000
        path.write_bytes(data)
        assert file_sha256(path) == hashlib.sha256(data).hexdigest()

    def test_sigmoid(self) -> None:
        logits = np.array([[-20.0, 0.0, 20.0]], dtype=np.float32)
        probabilities = sigmoid(logits)
        assert probabilities.dtype == np.float32
        assert probabilities[0] == pytest.approx([0.0, 0.5, 1.0], abs=1e-6)

    def test_logit_zero_is_the_models_threshold(self) -> None:
        """The original reports a class at a logit above 0: probability 0.5."""
        assert sigmoid(np.array([0.0], dtype=np.float32))[0] == pytest.approx(0.5)


@pytest.mark.unit
class TestWeightsAreVerified:
    """The worker runs only the file it records as provenance."""

    def test_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(ModelFileError, match="not found"):
            BsgBatModel(tmp_path)

    def test_wrong_file_is_refused(self, model_dir: Path) -> None:
        with (
            patch.object(model_module, "_open_session") as open_session,
            pytest.raises(ModelFileError, match="expected"),
        ):
            BsgBatModel(model_dir)
        open_session.assert_not_called()

    def test_right_file_is_opened(self, model_dir: Path) -> None:
        digest = file_sha256(model_dir / MODEL_FILE)
        with (
            patch.object(model_module, "MODEL_SHA256", digest),
            patch.object(model_module, "_open_session", return_value=FakeSession()) as open_session,
        ):
            model = BsgBatModel(model_dir, threads=2)

        open_session.assert_called_once_with(model_dir / MODEL_FILE, 2)
        assert model.provenance == MODEL_INFO


@pytest.mark.unit
class TestProbabilities:
    """Segments in, probabilities out."""

    @pytest.fixture
    def model(self, model_dir: Path) -> tuple[Any, FakeSession]:
        session = FakeSession()
        digest = file_sha256(model_dir / MODEL_FILE)
        with (
            patch.object(model_module, "MODEL_SHA256", digest),
            patch.object(model_module, "_open_session", return_value=session),
        ):
            return BsgBatModel(model_dir), session

    def test_shape_and_values(self, model: tuple[Any, FakeSession]) -> None:
        bsgbat, _ = model
        segments = np.zeros((3, WINDOW_FRAMES, N_MELS), dtype=np.float32)
        segments[:, 0, 0] = [-2.0, 0.0, 2.0]
        probabilities = bsgbat.probabilities(segments)

        assert probabilities.shape == (3, len(LABELS))
        assert probabilities.dtype == np.float32
        assert probabilities[:, 3] == pytest.approx(sigmoid(np.array([-2.0, 0.0, 2.0])))
        assert probabilities[:, 0] == pytest.approx(sigmoid(np.array([-4.0] * 3)))

    def test_input_has_a_channel_axis(self, model: tuple[Any, FakeSession]) -> None:
        bsgbat, session = model
        bsgbat.probabilities(np.zeros((1, WINDOW_FRAMES, N_MELS), dtype=np.float32))
        assert session.batches == [(1, 1, WINDOW_FRAMES, N_MELS)]

    def test_batches_are_bounded(self, model: tuple[Any, FakeSession]) -> None:
        """Memory per inference does not grow with the recording."""
        bsgbat, session = model
        n = 2 * BATCH_WINDOWS + 1
        segments = np.zeros((n, WINDOW_FRAMES, N_MELS), dtype=np.float32)
        segments[:, 0, 0] = np.arange(n)
        probabilities = bsgbat.probabilities(segments)

        assert [shape[0] for shape in session.batches] == [BATCH_WINDOWS, BATCH_WINDOWS, 1]
        # Rows keep their order across batches
        assert probabilities[:, 3] == pytest.approx(sigmoid(np.arange(n, dtype=np.float32)))

    def test_no_segments(self, model: tuple[Any, FakeSession]) -> None:
        bsgbat, session = model
        empty = np.zeros((0, WINDOW_FRAMES, N_MELS), dtype=np.float32)
        assert bsgbat.probabilities(empty).shape == (0, len(LABELS))
        assert session.batches == []
