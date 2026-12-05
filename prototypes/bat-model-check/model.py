"""The ONNX side: sessions for the six BSG-BAT checkpoints."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import onnxruntime as ort

MEMBERS = tuple(f"bsgbat_v0.21_r{i}.onnx" for i in range(1, 7))

LABELS = (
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
BACKGROUND = LABELS.index("Background")


def open_session(path: Path, threads: int = 1) -> ort.InferenceSession:
    """One checkpoint on the CPU, with a fixed thread count and no spinning.

    Spinning keeps idle inference threads busy-waiting; beside a Recorder the
    worker must give the CPU back between windows.
    """
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    return ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])


def logits(session: ort.InferenceSession, segments: np.ndarray, batch: int = 4) -> np.ndarray:
    """Logits ``(n, 22)`` for segments ``(n, 512, 128)``, run in small batches."""
    out = np.empty((len(segments), len(LABELS)), dtype=np.float32)
    for start in range(0, len(segments), batch):
        x = segments[start : start + batch, None, :, :].astype(np.float32)
        out[start : start + len(x)] = session.run(["logits"], {"spectrogram": x})[0]
    return out


def sigmoid(x: np.ndarray) -> np.ndarray:
    """Per-class probability of a multi-label logit."""
    return 1.0 / (1.0 + np.exp(-x))
