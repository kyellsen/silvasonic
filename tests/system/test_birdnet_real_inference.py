"""Golden recordings: every pinned bird model, run for real on known calls.

Each model the ``model`` setting offers analyses the three reference
recordings in ``tests/fixtures/audio/`` with its own runtime, label table and
range model, as the worker does.  The test pins, per model and recording, the
species with the highest score and that score, within a tolerance: a model
file, a runtime or a resampler that changes the result shows here.

The tolerance covers the difference between machines: the FP16 BNL build
runs in another precision on the Pi's arm64 than on x86_64.

The models' files are looked up in ``SILVASONIC_BIRDNET_MODEL_DIR``; where
missing, they are copied out of the built image.  A model whose files are not
there is skipped, so the test runs wherever the files are.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from silvasonic.birdnet.engine import load_engine
from silvasonic.birdnet.labels import read_label_table
from silvasonic.birdnet.models import BIRDNET_PLUS_V3_0_12K, PINNED, BirdnetModel, verify_files
from silvasonic.birdnet.service import BirdNETService, birdnet_week
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.schemas.settings import BirdnetSettings, StationSettings

# Default image name as built by podman-compose / just build
_BIRDNET_IMAGE = "localhost/silvasonic_birdnet:latest"

FIXTURES = Path(__file__).parent.parent / "fixtures" / "audio"
ROBIN = "XC521936 - European Robin - Erithacus rubecula.wav"
BLACKBIRD = "XC589788 - Common Blackbird - Turdus merula.wav"
SPARROW = "XC808026 - House Sparrow - Passer domesticus.wav"

#: How far a score may lie from the golden one.
SCORE_TOLERANCE = 0.05

#: Per model and recording: the species with the highest score, and that score.
#: Recorded on x86_64 at sensitivity 1, overlap 0, in Hamburg on 1 May.
GOLDEN: dict[str, dict[str, tuple[str, float]]] = {
    "birdnet-plus-3.0-12k": {
        ROBIN: ("Erithacus rubecula", 0.89),
        BLACKBIRD: ("Turdus merula", 0.84),
        SPARROW: ("Passer domesticus", 0.83),
    },
    #: Measured beside FP32 on 2026-12-07: within 0.001 of it.
    "birdnet-plus-3.0-12k-fp16": {
        ROBIN: ("Erithacus rubecula", 0.89),
        BLACKBIRD: ("Turdus merula", 0.84),
        SPARROW: ("Passer domesticus", 0.83),
    },
    "birdnet-plus-3.0-10k-bnl": {
        ROBIN: ("Erithacus rubecula", 0.93),
        BLACKBIRD: ("Turdus merula", 0.88),
        SPARROW: ("Passer domesticus", 0.85),
    },
}


@pytest.fixture(scope="session")
def birdnet_model_dir() -> Path:
    """The directory with the models' files, copied out of the image if missing.

    On CI the models only exist inside the previously built container image.
    This fixture copies them to a host-local directory via ``podman cp`` so
    that the pytest process can access them directly.
    """
    model_dir = Path(
        os.environ.get("SILVASONIC_BIRDNET_MODEL_DIR", "/tmp/birdnet_models"),
    )
    sentinels = [
        model_dir / BIRDNET_PLUS_V3_0_12K.acoustic.weights.name,
        model_dir / BIRDNET_PLUS_V3_0_12K.acoustic.labels.name,
    ]

    if all(sentinel.exists() for sentinel in sentinels):
        return model_dir

    # Models missing on host — extract from the built container image.
    model_dir.mkdir(parents=True, exist_ok=True)
    image = os.environ.get("SILVASONIC_BIRDNET_IMAGE", _BIRDNET_IMAGE)
    container = f"tmp_model_extract_{os.getpid()}"

    try:
        # Clean up any leftover container from a previous aborted run
        subprocess.run(
            ["podman", "rm", "-f", "--ignore", container],
            capture_output=True,
        )
        subprocess.run(
            ["podman", "create", "--name", container, image],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["podman", "cp", f"{container}:/app/models/.", str(model_dir)],
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        pytest.skip(
            f"Cannot extract BirdNET models from image '{image}': {exc}. "
            "Run 'just build birdnet' first.",
        )
    finally:
        subprocess.run(
            ["podman", "rm", "-f", container],
            capture_output=True,
        )

    return model_dir


async def best_detection(
    model: BirdnetModel, model_dir: Path, recording_file: Path, workspace: Path
) -> tuple[str, float]:
    """Analyse one recording as the worker does; the top species and its score.

    Runs the model's own engine, label table and range model, with the
    location filter on for Hamburg on 1 May.
    """
    verify_files(model, model_dir)
    table = read_label_table(model, model_dir)
    engine = load_engine(model, model_dir, 1)

    with patch.dict(
        "os.environ",
        {"SILVASONIC_INSTANCE_ID": "sys-w", "SILVASONIC_WORKSPACE_DIR": str(workspace)},
    ):
        worker = BirdNETService()
    # The model is set on the worker below, not through the setting or the
    # Controller's variable: the test runs the engine, not the model choice.
    worker.birdnet_config = BirdnetSettings(
        min_confidence=0.1,
        sensitivity=1.0,
        overlap_s=0.0,
        thread_count=1,
    )
    worker.station_config = StationSettings(latitude=53.55, longitude=9.99)
    worker.model = model
    worker.model_id = model.acoustic.id
    worker.geo_model_id = model.geo.id
    worker.label_table = table

    recording = Recording(id=uuid.uuid4(), started_at=datetime(2024, 5, 1, tzinfo=UTC))
    week = birdnet_week(recording.started_at)
    with patch("silvasonic.birdnet.service.MODEL_DIR", model_dir):
        allowed_mask, location_filter = worker._get_allowed_species_mask(table.names, week)
    assert location_filter is True, "the range model did not load"

    detections = await worker._process_recording(
        recording=recording,
        audio_path=recording_file,
        engine=engine,
        labels=table.names,
        allowed_mask=allowed_mask,
        loc_filter_active=location_filter,
        week=week,
    )
    assert detections, f"{model.key} found nothing in {recording_file.name}"
    best = max(detections, key=lambda d: d.confidence)
    return best.label.split("_")[0], best.confidence


@pytest.mark.system
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_key", "recording_name", "species", "score"),
    [
        pytest.param(key, name, species, score, id=f"{key}-{species}")
        for key, recordings in GOLDEN.items()
        for name, (species, score) in recordings.items()
    ],
)
async def test_golden_recording(
    birdnet_model_dir: Path,
    tmp_path: Path,
    model_key: str,
    recording_name: str,
    species: str,
    score: float,
) -> None:
    """The model hears the reference species, with the golden score."""
    model = PINNED[model_key]
    missing = [
        f.name
        for p in model.models
        for f in p.info.files
        if not (birdnet_model_dir / f.name).exists()
    ]
    if missing:
        pytest.skip(f"{model_key}: not in {birdnet_model_dir}: {', '.join(missing)}")

    found, confidence = await best_detection(
        model, birdnet_model_dir, FIXTURES / recording_name, tmp_path
    )

    assert found == species
    assert confidence == pytest.approx(score, abs=SCORE_TOLERANCE)


@pytest.mark.system
def test_every_pinned_model_has_golden_recordings() -> None:
    """A pinned model cannot ship without its golden results, selectable or not."""
    assert set(GOLDEN) == set(PINNED)


@pytest.mark.system
def test_v3_label_csv_gives_common_names(birdnet_model_dir: Path) -> None:
    """V3.0's label CSV carries English and German common names for its species."""
    table = read_label_table(BIRDNET_PLUS_V3_0_12K, birdnet_model_dir)
    names = {label.scientific_name: label.common_names for label in table.labels}
    assert {species: names[species]["de"] for species in GERMAN} == GERMAN
    assert names["Turdus merula"]["en"] == "Common Blackbird"
    assert sum("de" in by_tag for by_tag in names.values()) > 6000


#: Scientific name and German name in BirdNET+ V3.0's label CSV.
GERMAN = {
    "Turdus merula": "Amsel",
    "Erithacus rubecula": "Rotkehlchen",
    "Strix aluco": "Waldkauz",
    "Coloeus monedula": "Dohle",
}
