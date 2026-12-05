"""Compare the worker's own path with the logits the authors published.

The Zenodo archive holds three example recordings (``data/example*.wav``)
and the logits the authors' ``classify.py`` wrote for them with checkpoint
``r1`` (``out/example*.wav.logits``, two decimals). This script runs the
recordings through ``silvasonic.bats`` itself, not through ``frontend.py``,
so it needs the repository's environment rather than this folder's:

    uv run --project ../.. python check_examples.py <bsgbat dir> <onnx dir> results/examples.json

The worker adds a window aligned to the recording's end that the original
does not have; the comparison covers the windows both have.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
from silvasonic.bats.analysis import read_mono
from silvasonic.bats.model import BsgBatModel
from silvasonic.bats.spectrogram import mel_power, segment, window_starts


def main() -> None:
    """Compare and write the result."""
    bsg, onnx_dir, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    model = BsgBatModel(onnx_dir, 1)
    files = []
    for i in (1, 2, 3):
        published = np.loadtxt(bsg / "out" / f"example{i}.wav.logits", ndmin=2)
        mel = mel_power(read_mono(bsg / "data" / f"example{i}.wav"))
        segments = np.stack([segment(mel, start) for start in window_starts(len(mel))])
        probabilities = model.probabilities(segments)
        ours = np.log(probabilities / (1.0 - probabilities))
        n = min(len(published), len(ours))
        files.append(
            {
                "file": f"example{i}.wav",
                "windows_published": len(published),
                "windows_worker": len(ours),
                "max_abs_logit_diff": round(float(np.abs(ours[:n] - published[:n]).max()), 4),
                "decisions_equal": bool(((ours[:n] > 0) == (published[:n] > 0)).all()),
            }
        )
    result = {
        "published_decimals": 2,
        "files": files,
        "max_abs_logit_diff_overall": max(f["max_abs_logit_diff"] for f in files),
        "decisions_equal_overall": all(f["decisions_equal"] for f in files),
    }
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
