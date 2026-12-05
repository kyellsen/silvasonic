"""Load the original BSG-BAT code and checkpoints, unchanged, as the reference.

The two modules are imported from the directory they were fetched into
(``original_code/`` of ``tphakala/BSG-BAT``, the same files as ``code/`` in the
Zenodo archive), and only if their SHA-256 is the one this check was written
against: both files were read in full before they were ever run.
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
import types
from pathlib import Path
from typing import Any

#: SHA-256 of the files as listed in ``SHA256SUMS`` of tphakala/BSG-BAT
#: (commit 1be47684af77f1d3e65d14e70bfb3377a93641bd).
EXPECTED_SHA256 = {
    "data384.py": "a1c810dd3990cbf79d167c1a805cea0e6ff9aeabf4adb715f7ad4f39168462e5",
    "supervised.py": "2a3c21abb8f1303ac2813c584ebc631d70bd4a9c14e69b81ffbfe575be3cad27",
}

N_CLASSES = 22


def sha256(path: Path) -> str:
    """SHA-256 of a file, read in blocks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _load(code_dir: Path, name: str) -> types.ModuleType:
    path = code_dir / f"{name}.py"
    actual = sha256(path)
    if actual != EXPECTED_SHA256[path.name]:
        raise RuntimeError(f"{path} is not the file this check was written against ({actual})")
    spec = importlib.util.spec_from_file_location(f"bsgbat_original_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_data384(code_dir: Path) -> types.ModuleType:
    """The original ``data384`` module (``wav2spectrograms``, ``normalize``).

    It imports matplotlib for its plotting helpers, which this check never
    calls; an empty stand-in keeps matplotlib out of the environment.
    """
    if "matplotlib" not in sys.modules:
        stub = types.ModuleType("matplotlib")
        pyplot = types.ModuleType("matplotlib.pyplot")
        stub.pyplot = pyplot  # type: ignore[attr-defined]
        sys.modules["matplotlib"] = stub
        sys.modules["matplotlib.pyplot"] = pyplot
    return _load(code_dir, "data384")


def load_net(code_dir: Path, checkpoint: Path) -> Any:
    """The original ``Net`` with one checkpoint's weights, in eval mode.

    ``weights_only=True``: a checkpoint is a pickle, and only tensors are
    accepted from it.
    """
    import torch

    supervised = _load(code_dir, "supervised")
    net = supervised.Net(nclasses=N_CLASSES)
    state = torch.load(checkpoint, map_location=torch.device("cpu"), weights_only=True)
    net.load_state_dict(state)
    net.eval()
    return net
