"""The bat model: BSG-BAT v0.21 on ONNX Runtime (ADR-0046).

BSG-BAT (bsg-bat team, 2025, https://doi.org/10.5281/zenodo.15495676,
CC BY 4.0) classifies a 1.024 s log-mel spectrogram into 21 European bat
species and ``Background``. The worker runs the ONNX conversion
``tphakala/BSG-BAT`` (CC BY 4.0), checked against the original checkpoints in
``docs/development/research/bsg_bat_check_2026_12.md``.

The weights are not part of the repository. The image fetches them at build
time; the worker refuses a file whose SHA-256 is not the one named here, so
the provenance it records with every detection is true.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import numpy as np
from silvasonic.bats.spectrogram import FloatArray

MODEL_NAME = "BSG-BAT"
MODEL_VERSION = "0.21"
#: SPDX identifier of the licence of the weights and of their ONNX conversion.
MODEL_LICENCE = "CC-BY-4.0"
#: The checkpoint the worker runs: the first of the six the authors published.
MODEL_FILE = "bsgbat_v0.21_r1.onnx"
MODEL_SHA256 = "42f209d0e023785df31c12a4af3ff9fb4470fde5e25d42cd8d2ecc0f2505e0e6"

#: The model's classes in output order: scientific names, then ``Background``.
LABELS: tuple[str, ...] = (
    "Barbastella barbastellus",
    "Eptesicus nilssonii",
    "Eptesicus serotinus",
    "Hypsugo savii",
    "Miniopterus schreibersii",
    "Myotis alcathoe",
    "Myotis crypticus",
    "Myotis daubentonii",
    "Nyctalus leisleri",
    "Nyctalus noctula",
    "Pipistrellus kuhlii",
    "Pipistrellus nathusii",
    "Pipistrellus pipistrellus",
    "Pipistrellus pygmaeus",
    "Plecotus auritus",
    "Plecotus austriacus",
    "Rhinolophus euryale",
    "Rhinolophus ferrumequinum",
    "Rhinolophus hipposideros",
    "Tadarida teniotis",
    "Vespertilio murinus",
    "Background",
)
#: Index of the class that is no species.
BACKGROUND = LABELS.index("Background")

#: Windows sent to the model at once. Each holds about 20 MB of activations.
BATCH_WINDOWS = 4


@dataclass(frozen=True)
class ModelProvenance:
    """Which model produced a result: what ADR-0046 records with every detection."""

    name: str
    version: str
    sha256: str
    licence: str


class ModelFileError(RuntimeError):
    """The weights are missing or are not the file the worker was built for."""


class Classifier(Protocol):
    """What the worker needs from a model."""

    provenance: ModelProvenance

    def probabilities(self, segments: FloatArray) -> FloatArray:
        """Return per-class probabilities, shape ``(len(segments), len(LABELS))``."""
        ...


def file_sha256(path: Path) -> str:
    """Return the SHA-256 of a file as lowercase hex, read in blocks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def sigmoid(logits: FloatArray) -> FloatArray:
    """Turn the model's multi-label logits into per-class probabilities."""
    return (1.0 / (1.0 + np.exp(-logits))).astype(np.float32)


class BsgBatModel:
    """One BSG-BAT checkpoint in an ONNX Runtime session.

    Args:
        model_dir: Directory that holds ``MODEL_FILE``.
        threads: Threads the session may use for one inference.

    Raises:
        ModelFileError: If the file is missing or its SHA-256 is not
            ``MODEL_SHA256``.
    """

    def __init__(self, model_dir: Path, threads: int = 1) -> None:
        """Verify the weights and open the session."""
        path = model_dir / MODEL_FILE
        if not path.is_file():
            raise ModelFileError(f"model file not found: {path}")
        actual = file_sha256(path)
        if actual != MODEL_SHA256:
            raise ModelFileError(
                f"{path} has SHA-256 {actual}, expected {MODEL_SHA256}: not {MODEL_NAME} "
                f"{MODEL_VERSION}"
            )
        self.provenance = ModelProvenance(
            name=MODEL_NAME, version=MODEL_VERSION, sha256=actual, licence=MODEL_LICENCE
        )
        self._session = _open_session(path, threads)

    def probabilities(self, segments: FloatArray) -> FloatArray:
        """Run the model on spectrogram segments.

        Args:
            segments: Normalised log-mel segments, shape ``(n, 512, 128)``.

        Returns:
            Per-class probabilities, shape ``(n, len(LABELS))``.
        """
        out = np.empty((len(segments), len(LABELS)), dtype=np.float32)
        for start in range(0, len(segments), BATCH_WINDOWS):
            batch = np.ascontiguousarray(
                segments[start : start + BATCH_WINDOWS, None, :, :], dtype=np.float32
            )
            logits = self._session.run(["logits"], {"spectrogram": batch})[0]
            out[start : start + len(batch)] = sigmoid(logits)
        return out


def _open_session(path: Path, threads: int) -> Any:
    """Open a CPU session with a fixed thread count and no spinning.

    Spinning keeps idle inference threads busy-waiting between runs; beside a
    Recorder the worker gives the CPU back instead.
    """
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    return ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
