"""System test of the bat worker's pipeline, from a recording on disk to a detection.

- Three Raw recordings lie in two recorder workspaces: the golden excerpt of
  a common pipistrelle and white noise, both at 384 kHz, and a 48 kHz
  recording of a bird microphone.
- The Processor container indexes them into the station database.
- The bats container analyses what is at 384 kHz with the model in its
  image, and marks the rest as skipped.

The worker's settings are the defaults: no ``bats`` section is seeded.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from ._system_helpers import (
    BATS_IMAGE,
    DB_PATH_IN_CONTAINER,
    PROCESSOR_IMAGE,
    db_query,
    make_processor_env,
    podman_logs,
    podman_run,
    podman_stop_rm,
    require_bats_image,
    require_processor_image,
    seed_storage_settings,
    wait_for_db_rows,
    wait_until,
)

GOLDEN_DIR = Path(__file__).resolve().parents[2] / "services/bats/src/silvasonic/bats/golden"
PIPISTRELLE = GOLDEN_DIR / "pipistrellus_pipistrellus_xc1195920_1100ms.flac"

#: Names as the Recorder writes them (ADR-0011); the Indexer parses them.
BAT_NAME = "2026-12-05T21-00-00Z_1s_1a2b3c4d_00000000.wav"
NOISE_NAME = "2026-12-05T21-00-10Z_2s_1a2b3c4d_00000001.wav"
BIRD_NAME = "2026-12-05T21-00-00Z_2s_5e6f7a8b_00000000.wav"


def _write_raw(workspace: Path, name: str, samples: np.ndarray, rate: int) -> None:
    """Write a 16-bit Raw segment into a raw-only recorder workspace."""
    raw = workspace / "data" / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    sf.write(raw / name, samples, rate, subtype="PCM_16")


def _state(db_dir: str, name: str) -> dict[str, object]:
    """Return the ``bats`` entry of the recording whose Raw file is ``name``."""
    out = db_query(
        db_dir,
        "SELECT json_extract(analysis_state, '$.bats') FROM recordings "
        f"WHERE raw_path LIKE '%/{name}'",
    )
    return json.loads(out) if out else {}


def _finished(db_dir: str, name: str) -> dict[str, object]:
    """Return the entry once it is no longer a claim."""
    entry = _state(db_dir, name)
    return entry if entry.get("state") in {"done", "failed", "skipped"} else {}


@pytest.mark.system
@pytest.mark.timeout(180)
class TestBatsFullPipeline:
    def test_processor_to_bats_creates_a_detection_and_records_the_trigger(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
    ) -> None:
        """A bat is detected with its clip, noise is analysed without one, 48 kHz is skipped."""
        require_processor_image()
        require_bats_image()

        db_dir, run_id = system_db
        _, _, redis_name = system_redis
        seed_storage_settings(db_dir)

        # Raw-only workspaces, named after microphones the fixture seeded.
        recordings_root = tmp_path / "recordings"
        ultrasonic = recordings_root / "mic-aaa"
        bird = recordings_root / "mic-bbb"
        samples, rate = sf.read(PIPISTRELLE, dtype="int16")
        assert rate == 384_000
        _write_raw(ultrasonic, BAT_NAME, samples, rate)
        # Seeded white noise: its strongest window is 13.7 dB above its own
        # floor, below the default threshold of 16 dB.
        noise = np.random.default_rng(0).normal(0.0, 300.0, 2 * 384_000).astype(np.int16)
        _write_raw(ultrasonic, NOISE_NAME, noise, 384_000)
        _write_raw(bird, BIRD_NAME, np.zeros(2 * 48_000, dtype=np.int16), 48_000)

        bats_workspace = tmp_path / "bats_workspace"
        (bats_workspace / "clips").mkdir(parents=True)

        processor_name = f"silvasonic-processor-{run_id}"
        bats_name = f"silvasonic-bats-{run_id}"
        try:
            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{recordings_root.resolve()}:/data/recorder:z"],
                network=system_network,
            )
            wait_for_db_rows(db_dir, "SELECT COUNT(*) FROM recordings", min_count=3, timeout=60)

            podman_run(
                bats_name,
                BATS_IMAGE,
                env={
                    "SILVASONIC_DB_PATH": DB_PATH_IN_CONTAINER,
                    "SILVASONIC_REDIS_URL": f"redis://{redis_name}:6379/0",
                    "SILVASONIC_RECORDINGS_DIR": "/data/recorder",
                    "SILVASONIC_WORKSPACE_DIR": "/data/bats",
                },
                volumes=[
                    f"{bats_workspace.resolve()}:/data/bats:z",
                    f"{recordings_root.resolve()}:/data/recorder:ro,z",
                ],
                network=system_network,
            )

            bat = wait_until(
                "bats entry of the pipistrelle recording",
                lambda: _finished(db_dir, BAT_NAME),
                timeout=90,
            )
            noise_entry = wait_until(
                "bats entry of the noise recording",
                lambda: _finished(db_dir, NOISE_NAME),
                timeout=60,
            )
            bird_entry = wait_until(
                "bats entry of the 48 kHz recording",
                lambda: _finished(db_dir, BIRD_NAME),
                timeout=60,
            )

            # The bat: the trigger fired and the model named the species.
            assert bat["state"] == "done", bat
            assert bat["ultrasonic_activity"] is True
            assert bat["windows"] == bat["windows_active"] == 2
            assert bat["trigger_min_frequency_hz"] == 15000.0
            assert bat["detection_count"] == 1

            row = db_query(
                db_dir,
                "SELECT d.label, d.clip_path, d.model_id, m.weights_sha256 "
                "FROM detections d JOIN analysis_models m ON m.id = d.model_id "
                "WHERE d.analyzer = 'bats'",
            )
            label, clip_path, model_id, weights_sha256 = row.split("|")
            assert label == "Pipistrellus pipistrellus"
            assert model_id == "bsg-bat-0-21-42f209d0"
            assert weights_sha256 == (
                "42f209d0e023785df31c12a4af3ff9fb4470fde5e25d42cd8d2ecc0f2505e0e6"
            )
            assert clip_path.startswith("clips/")
            clip = bats_workspace / clip_path
            assert clip.exists(), f"clip missing at {clip}"
            assert sf.info(str(clip)).samplerate == 384_000

            # Noise: analysed, nothing to keep, no inference needed.
            assert noise_entry["state"] == "done", noise_entry
            assert noise_entry["ultrasonic_activity"] is False
            assert noise_entry["windows_active"] == 0
            assert noise_entry["detection_count"] == 0

            # A bird microphone's recording is never opened.
            assert bird_entry["state"] == "skipped", bird_entry
            assert bird_entry["reason"] == "sample_rate_unsupported"

        except BaseException:
            print("\n--- BATS LOGS ---")
            print(podman_logs(bats_name))
            print("\n--- RECORDINGS ---")
            print(
                db_query(db_dir, "SELECT raw_path, sample_rate_hz, analysis_state FROM recordings")
            )
            raise

        finally:
            podman_stop_rm(processor_name)
            podman_stop_rm(bats_name)
