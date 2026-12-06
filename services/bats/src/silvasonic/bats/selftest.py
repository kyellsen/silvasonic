"""The worker's self-test: the golden excerpt through spectrogram and model.

The SHA-256 of the weights proves the file, not the arithmetic that runs it.
A wrong BLAS kernel on foreign hardware does not raise: the emulated arm64
CPU with SVE and SME, for one, got NaN out of the float32 product in
:func:`~silvasonic.bats.spectrogram.mel_power` (OpenBLAS 0.3.34, SGEMM), and
the worker found another species. Before it claims a recording the worker
therefore runs the golden excerpt once and compares what it gets with what the
authors' code produced for it (``golden/``, written by
``prototypes/bat-model-check/make_golden.py``). A deviation stops it as a
wrong weights file does.

Whether a machine passes depends on the kernels OpenBLAS picks for its CPU
at run time (``DYNAMIC_ARCH``; ``OPENBLAS_CORETYPE`` overrides the choice),
so the result names the kernel beside the deviations.
"""

from __future__ import annotations

import ctypes
import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from silvasonic.bats.analysis import read_mono
from silvasonic.bats.model import Classifier
from silvasonic.bats.spectrogram import mel_power, segment

#: The golden excerpt and the values the original code produced for it.
GOLDEN_DIR = Path(__file__).parent / "golden"
GOLDEN_FILE = GOLDEN_DIR / "golden_bsgbat_r1.json"
#: Largest difference allowed to the original segment's bin and frame means.
#: The worker's own path differs by at most 3.6e-6 (model check, 19 recordings).
SEGMENT_ATOL = 1e-4
#: Largest difference allowed to the original logits. Measured: 5.4e-6 on the
#: workstation, 6.5e-6 on emulated arm64 with the Cortex-A76 kernel.
LOGIT_ATOL = 1e-3
#: How OpenBLAS names the function that tells its kernel: numpy's wheels carry
#: it with the prefix and the suffix of ``scipy-openblas64``.
_CORENAME_SYMBOLS = (
    "scipy_openblas_get_corename64_",
    "scipy_openblas_get_corename",
    "openblas_get_corename64_",
    "openblas_get_corename",
)


class SelfTestError(RuntimeError):
    """Spectrogram or model do not give the golden values on this machine."""


@dataclass(frozen=True)
class SelfTestResult:
    """How far this machine's result lies from the golden values."""

    segment_deviation: float
    logit_deviation: float
    #: The kernel OpenBLAS chose on this machine, e.g. ``Haswell`` or
    #: ``CORTEXA76``; ``None`` where numpy runs on another BLAS.
    blas_core: str | None


def blas_core(libraries: Iterable[str] | None = None) -> str | None:
    """Return the name of the kernel OpenBLAS chose for this CPU.

    Args:
        libraries: Paths of the OpenBLAS libraries to ask; by default those
            this process has loaded.

    Returns:
        The name OpenBLAS reports, or ``None`` if no loaded library answers.
    """
    for path in _loaded_openblas() if libraries is None else libraries:
        try:
            library = ctypes.CDLL(path)
        except OSError:
            continue
        for symbol in _CORENAME_SYMBOLS:
            corename = getattr(library, symbol, None)
            if corename is None:
                continue
            corename.restype = ctypes.c_char_p
            name = corename()
            return name.decode("ascii", "replace") if name else None
    return None


def _loaded_openblas() -> list[str]:
    """Paths of the OpenBLAS libraries mapped into this process (Linux)."""
    try:
        with open("/proc/self/maps", encoding="utf-8") as maps:
            # address, permissions, offset, device, inode, then the file if any
            fields = [line.split(maxsplit=5) for line in maps]
    except OSError:
        return []
    paths = {entry[5].strip() for entry in fields if len(entry) == 6}
    return sorted(path for path in paths if "openblas" in Path(path).name)


def load_golden() -> dict[str, Any]:
    """Return the golden values; the excerpt is ``GOLDEN_DIR / [audio][file]``."""
    golden: dict[str, Any] = json.loads(GOLDEN_FILE.read_text(encoding="utf-8"))
    return golden


def self_test(model: Classifier) -> SelfTestResult:
    """Run the golden excerpt through spectrogram and model and compare.

    Args:
        model: The classifier with the real weights.

    Returns:
        The largest deviations found, within the tolerances.

    Raises:
        SelfTestError: If the spectrogram or the model output is not finite or
            lies outside ``SEGMENT_ATOL`` or ``LOGIT_ATOL``.
    """
    golden = load_golden()
    core = blas_core()
    on = f"OpenBLAS kernel {core or 'unknown'}"
    mel = mel_power(read_mono(GOLDEN_DIR / golden["audio"]["file"]))
    if not np.isfinite(mel).all():
        raise SelfTestError(
            f"self-test: the spectrogram of the golden excerpt is not finite ({on})"
        )

    window = segment(mel, golden["segment_start_frame"])
    segment_deviation = max(
        _deviation(window.mean(axis=0), golden["segment_bin_mean"]),
        _deviation(window.mean(axis=1), golden["segment_frame_mean"]),
    )
    if not segment_deviation <= SEGMENT_ATOL:
        raise SelfTestError(
            f"self-test: the spectrogram deviates by {segment_deviation:.3g} from the golden "
            f"segment (allowed {SEGMENT_ATOL:g}, {on})"
        )

    probabilities = model.probabilities(window[None])[0].astype(np.float64)
    if not np.isfinite(probabilities).all():
        raise SelfTestError(
            f"self-test: the model output for the golden excerpt is not finite ({on})"
        )
    logits = np.log(probabilities) - np.log1p(-probabilities)
    logit_deviation = _deviation(logits, golden["logits_r1_onnx_on_original_segment"])
    if not logit_deviation <= LOGIT_ATOL:
        raise SelfTestError(
            f"self-test: the model's logits deviate by {logit_deviation:.3g} from the golden "
            f"logits (allowed {LOGIT_ATOL:g}, {on})"
        )
    return SelfTestResult(
        segment_deviation=segment_deviation, logit_deviation=logit_deviation, blas_core=core
    )


def _deviation(ours: Any, expected: Any) -> float:
    """Largest absolute difference; not finite when either side is not."""
    return float(np.max(np.abs(np.asarray(ours, dtype=np.float64) - np.asarray(expected))))
