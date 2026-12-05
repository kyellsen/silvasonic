"""The bat worker's image against the golden values of the original model.

The worker's own tests check the front end against the golden fixtures in
every run, and the model only where its file is at hand. Here the model runs
inside the built image, with the ONNX Runtime and NumPy the image installs,
on the excerpt of the golden fixtures: the logits must be those of the
authors' PyTorch checkpoint, and the analysis must name the species.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from ._system_helpers import BATS_IMAGE, require_bats_image

GOLDEN_DIR = Path(__file__).resolve().parents[2] / "services/bats/src/silvasonic/bats/golden"
GOLDEN: dict[str, Any] = json.loads((GOLDEN_DIR / "golden_bsgbat_r1.json").read_text())

#: Runs inside the image: the logits of the golden segment and the analysis.
_IN_IMAGE = """
import json, sys
from pathlib import Path
import numpy as np
from silvasonic.bats.analysis import analyse_file, read_mono
from silvasonic.bats.model import LABELS, MODEL_FILE, BsgBatModel, file_sha256
from silvasonic.bats.spectrogram import mel_power, segment
from silvasonic.core.schemas.bats import BatsSettings
audio, start = Path(sys.argv[1]), int(sys.argv[2])
model = BsgBatModel(Path("/app/models"), 1)
p = model.probabilities(segment(mel_power(read_mono(audio)), start)[None])[0]
analysis = analyse_file(audio, model, BatsSettings())
print(json.dumps({
    "sha256": file_sha256(Path("/app/models") / MODEL_FILE),
    "logits": np.log(p / (1.0 - p)).tolist(),
    "windows": analysis.windows,
    "windows_active": analysis.windows_active,
    "labels": sorted({LABELS[b.label_index] for b in analysis.passes}),
}))
"""


@pytest.fixture(scope="module")
def in_image() -> dict[str, Any]:
    """Run the golden excerpt through the model inside the image, without network."""
    require_bats_image()
    result = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "--network",
            "none",
            "-v",
            f"{GOLDEN_DIR}:/fixtures:ro,z",
            BATS_IMAGE,
            "python",
            "-c",
            _IN_IMAGE,
            f"/fixtures/{GOLDEN['audio']['file']}",
            str(GOLDEN["segment_start_frame"]),
        ],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, f"stdout: {result.stdout}\nstderr: {result.stderr}"
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.system
class TestBatsImageInference:
    """The image's model gives the original's results."""

    def test_the_image_holds_the_checked_model_file(self, in_image: dict[str, Any]) -> None:
        assert in_image["sha256"] == GOLDEN["original"]["onnx_sha256"]

    def test_logits_of_the_original_checkpoint(self, in_image: dict[str, Any]) -> None:
        np.testing.assert_allclose(in_image["logits"], GOLDEN["logits_r1_pytorch"], atol=1e-3)

    def test_analysis_names_the_species(self, in_image: dict[str, Any]) -> None:
        assert in_image["windows_active"] == in_image["windows"] == 2
        assert in_image["labels"] == [GOLDEN["audio"]["species"]]
