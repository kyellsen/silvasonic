"""The real model against the golden logits of the original PyTorch checkpoint.

Needs ``bsgbat_v0.21_r1.onnx``, which is not in the repository: the tests run
when ``SILVASONIC_BATS_TEST_MODEL_DIR`` names a directory that holds it (the
catalogue entry ``HUGGINGFACE/BSGBAT_ONNX``) and are skipped otherwise.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from silvasonic.bats.analysis import analyse_file, read_mono
from silvasonic.bats.model import LABELS, BsgBatModel
from silvasonic.bats.selftest import GOLDEN_DIR, load_golden, self_test
from silvasonic.bats.spectrogram import mel_power, segment
from silvasonic.core.schemas.bats import BatsSettings

GOLDEN: dict[str, Any] = load_golden()
AUDIO = GOLDEN_DIR / GOLDEN["audio"]["file"]
MODEL_DIR = os.environ.get("SILVASONIC_BATS_TEST_MODEL_DIR")

pytestmark = pytest.mark.skipif(
    not MODEL_DIR, reason="SILVASONIC_BATS_TEST_MODEL_DIR is not set: no model file"
)


@pytest.fixture(scope="module")
def model() -> BsgBatModel:
    assert MODEL_DIR is not None
    return BsgBatModel(Path(MODEL_DIR), 1)


@pytest.mark.integration
class TestGoldenModel:
    """The worker's front end and model give the original's logits."""

    def test_logits_of_the_original_checkpoint(self, model: BsgBatModel) -> None:
        mel = mel_power(read_mono(AUDIO))
        probabilities = model.probabilities(segment(mel, GOLDEN["segment_start_frame"])[None])[0]
        logits = np.log(probabilities / (1.0 - probabilities))
        np.testing.assert_allclose(logits, GOLDEN["logits_r1_pytorch"], atol=1e-3)

    def test_self_test_passes_with_the_real_weights(self, model: BsgBatModel) -> None:
        result = self_test(model)
        assert result.logit_deviation < 1e-4
        assert result.segment_deviation < 1e-5

    def test_provenance_is_the_checked_file(self, model: BsgBatModel) -> None:
        assert model.provenance.weights_sha256 == GOLDEN["original"]["onnx_sha256"]

    def test_analysis_names_the_species(self, model: BsgBatModel) -> None:
        analysis = analyse_file(AUDIO, model, BatsSettings())
        assert analysis.windows_active == analysis.windows == 2
        labels = {LABELS[bat_pass.label_index] for bat_pass in analysis.passes}
        assert labels == {GOLDEN["audio"]["species"]}
