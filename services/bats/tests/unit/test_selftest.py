"""The self-test against classifiers that answer the golden logits, or not."""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
from silvasonic.bats import selftest
from silvasonic.bats.model import LABELS
from silvasonic.bats.selftest import (
    GOLDEN_DIR,
    LOGIT_ATOL,
    SelfTestError,
    blas_core,
    load_golden,
    self_test,
)
from silvasonic.bats.spectrogram import FloatArray, mel_power

GOLDEN = load_golden()


class GoldenClassifier:
    """Answers the golden logits, shifted by ``offset`` in one class."""

    provenance: Any = None

    def __init__(self, offset: float = 0.0, label_index: int = 0) -> None:
        """Shift the golden logit of ``label_index`` by ``offset``."""
        self.logits = np.array(GOLDEN["logits_r1_onnx_on_original_segment"], dtype=np.float64)
        self.logits[label_index] += offset
        self.segments: list[FloatArray] = []

    def probabilities(self, segments: FloatArray) -> FloatArray:
        self.segments.append(segments)
        probabilities = 1.0 / (1.0 + np.exp(-self.logits))
        return np.tile(probabilities.astype(np.float32), (len(segments), 1))


class NanClassifier(GoldenClassifier):
    """Answers NaN, as the model does on NaN input."""

    def probabilities(self, segments: FloatArray) -> FloatArray:
        return np.full((len(segments), len(LABELS)), np.nan, dtype=np.float32)


@pytest.mark.unit
class TestSelfTest:
    """The worker refuses a machine that misses the golden values."""

    def test_the_golden_values_pass(self) -> None:
        model = GoldenClassifier()
        result = self_test(model)
        assert result.segment_deviation < 1e-5
        assert result.logit_deviation < 1e-4

    def test_the_model_sees_one_window_of_the_excerpt(self) -> None:
        model = GoldenClassifier()
        self_test(model)
        assert len(model.segments) == 1
        assert model.segments[0].shape == (1, 512, 128)

    def test_a_logit_off_by_more_than_the_tolerance_fails(self) -> None:
        with pytest.raises(SelfTestError, match="logits deviate"):
            self_test(GoldenClassifier(offset=3 * LOGIT_ATOL, label_index=12))

    def test_a_logit_within_the_tolerance_passes(self) -> None:
        self_test(GoldenClassifier(offset=LOGIT_ATOL / 3, label_index=12))

    def test_a_model_answering_nan_fails(self) -> None:
        with pytest.raises(SelfTestError, match=r"model output .* not finite"):
            self_test(NanClassifier())

    def test_a_spectrogram_with_nan_fails_before_the_model_runs(self) -> None:
        """What the wrong SGEMM kernel did under arm64 emulation."""

        def broken(samples: FloatArray) -> FloatArray:
            mel = mel_power(samples)
            mel[100, 7] = np.nan
            return mel

        model = GoldenClassifier()
        with (
            patch.object(selftest, "mel_power", side_effect=broken),
            pytest.raises(SelfTestError, match=r"spectrogram .* not finite"),
        ):
            self_test(model)
        assert model.segments == []

    def test_a_deviating_spectrogram_fails_before_the_model_runs(self) -> None:
        model = GoldenClassifier()
        with (
            # Finite, but the mel bins in reverse order
            patch.object(selftest, "mel_power", side_effect=lambda s: mel_power(s)[:, ::-1].copy()),
            pytest.raises(SelfTestError, match="spectrogram deviates"),
        ):
            self_test(model)
        assert model.segments == []


@pytest.mark.unit
class TestBlasCore:
    """The result names the kernel OpenBLAS chose, the value to compare across machines."""

    def test_the_result_names_the_kernel(self) -> None:
        result = self_test(GoldenClassifier())
        assert result.blas_core == blas_core()
        if sys.platform == "linux":
            # numpy's Linux wheels carry OpenBLAS
            assert result.blas_core

    @pytest.mark.skipif(platform.machine() != "x86_64", reason="an x86-64 kernel is forced")
    def test_the_name_is_the_kernel_in_use(self) -> None:
        """``OPENBLAS_CORETYPE`` forces another kernel, and the name follows it."""
        code = "from silvasonic.bats.selftest import blas_core; print(blas_core())"
        result = subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "OPENBLAS_CORETYPE": "Sandybridge"},
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        assert result.stdout.strip() == "Sandybridge"

    def test_without_openblas_the_kernel_is_unknown(self, tmp_path: Path) -> None:
        not_a_library = tmp_path / "libscipy_openblas64_.so"
        not_a_library.write_bytes(b"no ELF")
        assert blas_core([]) is None
        assert blas_core([str(not_a_library)]) is None

    def test_a_failure_names_the_kernel(self) -> None:
        with (
            patch.object(selftest, "blas_core", return_value="ARMV8SVE"),
            pytest.raises(SelfTestError, match="OpenBLAS kernel ARMV8SVE"),
        ):
            self_test(NanClassifier())

    def test_a_failure_without_openblas_says_so(self) -> None:
        with (
            patch.object(selftest, "blas_core", return_value=None),
            pytest.raises(SelfTestError, match="OpenBLAS kernel unknown"),
        ):
            self_test(GoldenClassifier(offset=3 * LOGIT_ATOL, label_index=12))


@pytest.mark.unit
class TestGoldenData:
    """The golden data travel with the package, so they are in the image."""

    def test_the_excerpt_lies_in_the_package(self) -> None:
        assert (GOLDEN_DIR / GOLDEN["audio"]["file"]).is_file()
        assert GOLDEN_DIR.parent.name == "bats"

    def test_the_excerpt_is_small(self) -> None:
        """The self-test reads it at every start; it stays well below 1 MB."""
        size = sum(path.stat().st_size for path in GOLDEN_DIR.iterdir())
        assert size < 1_000_000
