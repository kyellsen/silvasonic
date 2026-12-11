"""Automated System Test for BirdNET Pipeline.

Tests the deterministic full internal pipeline without hardware triggers:
- Starts DB and Redis.
- Starts native Rust Recorder binary in mock mode (looping a bird-song fixture).
- Starts Processor container.
- Starts BirdNET container.
- Mounts recordings_root and birdnet_workspace appropriately.
- Waits for BirdNET detections and FLAC clip generation.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from silvasonic.test_utils.recorder_binary import NativeRecorderProcess

from ._system_helpers import (
    BIRDNET_IMAGE,
    DB_PATH_IN_CONTAINER,
    PROCESSOR_IMAGE,
    db_query,
    make_processor_env,
    podman_run,
    podman_stop_rm,
    require_birdnet_image,
    require_processor_image,
    seed_storage_settings,
    wait_for_db_rows,
    wait_for_detection,
    wait_for_segments,
)
from .conftest import PODMAN_SOCKET, SOCKET_AVAILABLE


@pytest.mark.system
@pytest.mark.skipif(
    not SOCKET_AVAILABLE,
    reason=f"Podman socket not found at {PODMAN_SOCKET}",
)
@pytest.mark.timeout(180)
class TestBirdNETFullPipeline:
    def test_mock_recorder_to_processor_to_birdnet_creates_detection_clip(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        native_recorder: Callable[..., NativeRecorderProcess],
    ) -> None:
        """Full data pipeline verification using a mock audio file."""
        require_processor_image()
        require_birdnet_image()

        db_name, run_id = system_db
        _, _, redis_name = system_redis

        fixture_path = Path.cwd() / "tests" / "fixtures" / "audio"
        fixture_wav = "XC521936 - European Robin - Erithacus rubecula.wav"
        fixture_file = fixture_path / fixture_wav
        assert fixture_file.exists(), f"Fixture missing: {fixture_wav}"

        seed_storage_settings(db_name)

        birdnet_cfg = {
            "processing_order": "newest_first",
            "overlap_s": 0.0,
            "min_confidence": 0.1,
        }
        cfg_json = json.dumps(birdnet_cfg)
        db_query(
            db_name,
            f"""INSERT INTO settings (section, value)
               VALUES ('birdnet', '{cfg_json}')
               ON CONFLICT (section) DO UPDATE SET value = EXCLUDED.value""",
        )

        test_device = "mic-aaa"
        data_root = tmp_path / "data"
        recordings_root = data_root / "recorder"

        birdnet_workspace = tmp_path / "birdnet_workspace"
        birdnet_workspace.mkdir(parents=True, exist_ok=True)
        (birdnet_workspace / "clips").mkdir(parents=True, exist_ok=True)

        processor_name = f"silvasonic-processor-{run_id}"
        birdnet_name = f"silvasonic-birdnet-{run_id}"

        recorder = native_recorder(
            instance_id=f"0869-0389-BNT{run_id.upper()}",
            workspace_name=test_device,
            data_root=data_root,
            serial=f"BNT{run_id.upper()}",
            sample_rate_hz=48_000,
            channels=1,
            gain_db=0.0,
            processed_enabled=True,
            segment_duration_s=5,
            output_format="flac",
            mock_file=fixture_file,
            fast_mock=True,
            oneshot_segments=4,
        )

        try:
            # 1. Wait for native Recorder to promote 4 FLAC segments
            wait_for_segments(recorder.processed_dir, min_count=4, timeout=80)
            recorder.stop(timeout=15.0)

            # 2. Start Processor
            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{recordings_root.resolve()}:/data/recorder:z"],
                network=system_network,
            )
            wait_for_db_rows(db_name, "SELECT COUNT(*) FROM recordings", min_count=4, timeout=60)

            # 3. Start BirdNET
            podman_run(
                birdnet_name,
                BIRDNET_IMAGE,
                env={
                    "SILVASONIC_DB_PATH": DB_PATH_IN_CONTAINER,
                    "SILVASONIC_REDIS_URL": f"redis://{redis_name}:6379/0",
                    "SILVASONIC_RECORDINGS_DIR": "/data/recorder",
                    "SILVASONIC_WORKSPACE_DIR": "/data/birdnet",
                },
                volumes=[
                    f"{birdnet_workspace.resolve()}:/data/birdnet:z",
                    f"{recordings_root.resolve()}:/data/recorder:ro,z",
                ],
                network=system_network,
            )

            # 4. Wait for BirdNET detection & verify physical clip
            detection = wait_for_detection(db_name, prefix_taxon="", timeout=90)
            assert detection["clip_path"].startswith("clips/")
            clip_file = birdnet_workspace / detection["clip_path"]
            assert clip_file.exists(), f"Physical clip missing at {clip_file}"
            assert clip_file.stat().st_size > 1000, "Clip is unusually small/empty"

        except BaseException as exc:
            print("\n--- BIRDNET DETECTIONS ---")
            print(
                db_query(
                    db_name,
                    "SELECT id, label, confidence FROM detections "
                    "ORDER BY confidence DESC LIMIT 20",
                )
            )
            raise exc
        finally:
            recorder.stop(timeout=15.0)
            podman_stop_rm(processor_name)
            podman_stop_rm(birdnet_name)
