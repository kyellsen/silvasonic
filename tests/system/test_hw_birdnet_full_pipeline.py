"""Hardware System Test for BirdNET Pipeline.

Tests the actual acoustic end-to-end pipeline:
- Starts DB and Redis.
- Starts native Rust ``silvasonic-recorder`` binary capturing from the real USB mic.
- Uses ``ffplay`` to emit sound from the host.
- The USB microphone records the sound into lossless ``.flac`` segments.
- Starts Processor container.
- Starts BirdNET container.
- Waits for BirdNET detections and clip generation.

NOTE: This requires the host machine's output sound to be unmuted and a real
USB microphone to be plugged in.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.schemas.recorder import AlsaDeviceSelector
from silvasonic.test_utils.recorder_binary import (
    NativeRecorderProcess,
    make_test_recorder_config,
    write_recorder_config,
)

from ._hw_helpers import require_recorder_binary
from ._system_helpers import (
    BIRDNET_IMAGE,
    DB_PATH_IN_CONTAINER,
    PROCESSOR_IMAGE,
    db_query,
    make_processor_env,
    podman_logs,
    podman_run,
    podman_stop_rm,
    require_birdnet_image,
    require_processor_image,
    seed_storage_settings,
    seed_test_microphones,
    wait_for_db_rows,
    wait_for_detection,
    wait_for_segments,
)
from .conftest import PODMAN_SOCKET, SOCKET_AVAILABLE, require_primary_mic


def has_ffplay() -> bool:
    """Check if ffplay is installed on the host."""
    try:
        result = subprocess.run(["ffplay", "-version"], capture_output=True, timeout=2)
        return result.returncode == 0
    except OSError:
        return False


@pytest.mark.system_hw_manual
@pytest.mark.skipif(not SOCKET_AVAILABLE, reason=f"Podman socket not found at {PODMAN_SOCKET}")
@pytest.mark.timeout(120)
class TestHardwareBirdNETFullPipeline:
    def test_room_playback_to_microphone_to_birdnet_creates_detection_clip(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        primary_device: Any,
    ) -> None:
        """Physical data pipeline verification using live playback and native Recorder."""
        if not has_ffplay():
            pytest.skip("ffplay is not installed on the dev host")

        recorder_bin = require_recorder_binary()
        require_processor_image()
        require_birdnet_image()

        target_alsa_device = primary_device.alsa_device
        mic = require_primary_mic()

        db_name, run_id = system_db
        _, _, redis_name = system_redis

        fixture_path = Path.cwd() / "tests" / "fixtures" / "audio"
        fixture_wav = "XC521936 - European Robin - Erithacus rubecula.wav"
        fixture_full_path = fixture_path / fixture_wav
        assert fixture_full_path.exists(), f"Fixture missing: {fixture_wav}"

        seed_storage_settings(db_name)

        birdnet_cfg = {
            "processing_order": "newest_first",
            "overlap_s": 0.0,
            "min_confidence": 0.01,
        }
        cfg_json = json.dumps(birdnet_cfg)
        db_query(
            db_name,
            f"""INSERT INTO settings (section, value)
               VALUES ('birdnet', '{cfg_json}')
               ON CONFLICT (section) DO UPDATE SET value = EXCLUDED.value""",
        )

        test_device = "mic-aaa"
        seed_test_microphones(db_name, [test_device])

        data_root = tmp_path / "data"
        runtime_root = tmp_path / "runtime"
        recordings_root = data_root / "recorder"

        birdnet_workspace = tmp_path / "birdnet_workspace"
        birdnet_workspace.mkdir(parents=True, exist_ok=True)
        (birdnet_workspace / "clips").mkdir(parents=True, exist_ok=True)

        processor_name = f"silvasonic-processor-{run_id}"
        birdnet_name = f"silvasonic-birdnet-{run_id}"
        ffplay_proc = None

        cfg = make_test_recorder_config(
            instance_id=primary_device.stable_device_id,
            workspace_name=test_device,
            profile_slug=mic.slug,
            device=AlsaDeviceSelector(kind="alsa", alsa_device=target_alsa_device),
            sample_rate_hz=mic.sample_rate_hz,
            channels=mic.capture_channels,
            gain_db=0.0,
            processed_enabled=True,
            segment_duration_s=3,
            output_format="flac",
        )
        cfg_path = write_recorder_config(data_root, cfg)
        recorder = NativeRecorderProcess(
            binary=recorder_bin,
            instance_id=cfg.instance_id,
            data_root=data_root,
            runtime_root=runtime_root,
            config_path=cfg_path,
            workspace_name=test_device,
            mock_source=False,
        )

        try:
            recorder.start()
            recorder.wait_for_state("recording", timeout=15.0)

            ffplay_proc = subprocess.Popen(
                [
                    "ffplay",
                    "-nodisp",
                    "-autoexit",
                    "-v",
                    "quiet",
                    "-loop",
                    "5",
                    str(fixture_full_path),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            wait_for_segments(recorder.processed_dir, min_count=2, timeout=25)

            recorder.stop(timeout=15.0)
            if ffplay_proc:
                ffplay_proc.terminate()
                ffplay_proc.wait()
                ffplay_proc = None

            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{recordings_root.resolve()}:/data/recorder:z"],
                network=system_network,
            )
            wait_for_db_rows(db_name, "SELECT COUNT(*) FROM recordings", min_count=2, timeout=30)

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

            detection = wait_for_detection(db_name, prefix_taxon="", timeout=40)
            assert detection["clip_path"].startswith("clips/")
            clip_file = birdnet_workspace / detection["clip_path"]
            assert clip_file.exists(), f"Physical clip missing at {clip_file}"
            assert clip_file.stat().st_size > 1000, "Clip is unusually small/empty"

        except BaseException as exc:
            print("\n--- NATIVE RECORDER LOGS ---")
            print(recorder.logs())
            print(f"\n--- {processor_name} LOGS ---")
            print(podman_logs(processor_name))
            print(f"\n--- {birdnet_name} LOGS ---")
            print(podman_logs(birdnet_name))
            raise exc
        finally:
            recorder.stop(timeout=15.0)
            podman_stop_rm(processor_name)
            podman_stop_rm(birdnet_name)
            if ffplay_proc:
                ffplay_proc.terminate()
