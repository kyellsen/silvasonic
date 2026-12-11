"""System tests: Processor Lifecycle — full Recorder → Processor pipeline.

Tests the complete data flow from Recorder (mock audio source) through the
Processor Indexer into the PostgreSQL ``recordings`` table.

Requires:
- Running Podman socket on the host.
- Built images: ``silvasonic_recorder:latest``, ``silvasonic_processor:latest``,
  ``silvasonic_database:latest``.
- No production stack running (``just stop`` first).

Usage::

    just test-system

Architecture:
- PostgreSQL (``silvasonic_database`` image) on an isolated test network with alias ``database``.
- Redis on the same isolated network with alias ``redis``.
- Recorder container (mock source) writes WAV segments to a shared workspace.
- Processor container indexes those WAV files into the ``recordings`` table.
- Assertions read the shared database file from the host (``db_query``).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import cast

import pytest
from redis import Redis

from ._system_helpers import (
    PROCESSOR_IMAGE,
    db_query,
    list_audio_segments,
    make_processor_env,
    make_recorder_env,
    podman_logs,
    podman_run,
    podman_stop_rm,
    require_processor_image,
    wait_for_db_rows,
    wait_for_log_pattern,
    wait_for_segments,
    wait_until,
)
from .conftest import (
    PODMAN_SOCKET,
    SOCKET_AVAILABLE,
    require_recorder_image,
)

pytestmark = [
    pytest.mark.system,
    pytest.mark.skipif(
        not SOCKET_AVAILABLE,
        reason=f"Podman socket not found at {PODMAN_SOCKET}",
    ),
]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestProcessorLifecycle:
    """Verify Processor integration with Recorder in system-level tests.

    Each test spins up ephemeral DB + Redis + Recorder + Processor containers
    on an isolated Podman network and validates end-to-end data flow.
    """

    @pytest.mark.timeout(120)
    def test_recorder_to_processor_pipeline(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
    ) -> None:
        """Recorder (mock source) → WAV → Processor Indexer → recordings in DB.

        This is the critical pipeline test that validates the full data flow
        from audio capture to database registration.
        """
        require_recorder_image()
        require_processor_image()

        db_container, _ = system_db

        # Workspace layout mirrors production:
        # {recordings_root}/{device_id}/data/processed/*.wav
        recordings_root = tmp_path / "recorder"
        device_workspace = recordings_root / "test-device"
        recordings_root.mkdir(parents=True, exist_ok=True)
        device_workspace.mkdir(parents=True, exist_ok=True)
        recordings_root.chmod(0o777)
        device_workspace.chmod(0o777)

        recorder_name = f"silvasonic-recorder-systest-{run_id}"
        processor_name = f"silvasonic-processor-systest-{run_id}"

        try:
            # Start Recorder with mock source — writes to {device_workspace}
            podman_run(
                recorder_name,
                "localhost/silvasonic_recorder:latest",
                env=make_recorder_env(),
                volumes=[f"{device_workspace}:/app/workspace:z"],
                network=system_network,
            )

            # Wait for Recorder to produce at least 1 promoted segment
            data_dir = device_workspace / "data" / "processed"
            seg_files = wait_for_segments(data_dir, min_count=1, timeout=30)

            # Start Processor — recordings_root contains device subdirectories
            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{recordings_root}:/data/recorder:z"],
                network=system_network,
            )

            # Wait for Processor to index the files
            count = wait_for_db_rows(
                db_container,
                "SELECT COUNT(*) FROM recordings",
                min_count=1,
                timeout=30,
            )

            # Verify recording metadata
            rows_str = db_query(
                db_container,
                "SELECT microphone_id, processed_path, duration_s, sample_rate_hz FROM recordings",
            )
            for line in rows_str.splitlines():
                parts = line.split("|")
                assert len(parts) >= 4, f"Unexpected row format: {line}"
                microphone_id, processed_path = parts[0], parts[1]
                duration_s, sample_rate_hz = float(parts[2]), int(parts[3])
                assert microphone_id, "microphone_id must not be empty"
                assert processed_path, "processed_path must not be empty"
                assert duration_s > 0, f"duration_s must be > 0, got {duration_s}"
                assert sample_rate_hz > 0, f"sample_rate_hz must be > 0, got {sample_rate_hz}"

            print(
                f"\n  ✅ Pipeline verified: {count} recording(s) indexed from "
                f"{len(seg_files)} audio segment(s)"
            )
        finally:
            podman_stop_rm(processor_name)
            podman_stop_rm(recorder_name)

    @pytest.mark.timeout(90)
    def test_heartbeat_has_processor_metrics(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
    ) -> None:
        """Processor heartbeat in Redis contains indexer and janitor metrics."""
        require_processor_image()

        redis_host, redis_port, _redis_container = system_redis

        workspace = tmp_path / "recorder"
        workspace.mkdir(parents=True, exist_ok=True)
        workspace.chmod(0o777)

        processor_name = f"silvasonic-processor-hb-{run_id}"

        try:
            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{workspace}:/data/recorder:z"],
                network=system_network,
            )

            # Redis polling will serve as the timeout loop

            # Check Redis for heartbeat
            r = Redis(host=redis_host, port=redis_port, decode_responses=True)
            heartbeat_raw: str | None = None

            for _ in range(30):
                keys = cast("list[str]", r.keys("silvasonic:status:*"))
                for key in keys:
                    val = r.get(key)
                    if val is not None:
                        try:
                            data = json.loads(str(val))
                            if data.get("service") == "processor":
                                heartbeat_raw = str(val)
                                break
                        except json.JSONDecodeError, TypeError:
                            continue
                if heartbeat_raw:
                    break
                time.sleep(1)

            r.close()

            if heartbeat_raw is None:
                print(f"\n--- PROCESSOR LOGS ---\n{podman_logs(processor_name)}")

            assert heartbeat_raw is not None, "No processor heartbeat found in Redis after 20s"

            payload = json.loads(heartbeat_raw)
            if payload.get("health", {}).get("status") != "ok":
                print(f"Health was not OK! Payload: {json.dumps(payload, indent=2)}")
                print(f"\n--- PROCESSOR LOGS ---\n{podman_logs(processor_name)}")
            assert payload["service"] == "processor"
            assert "health" in payload
            assert payload["health"]["status"] == "ok"

            meta = payload.get("meta", {})
            assert "indexer" in meta, f"Missing 'indexer' in heartbeat meta: {meta.keys()}"
            assert "janitor" in meta, f"Missing 'janitor' in heartbeat meta: {meta.keys()}"

            indexer_meta = meta["indexer"]
            assert "total_indexed" in indexer_meta
            assert "last_indexed_at" in indexer_meta

            janitor_meta = meta["janitor"]
            assert "disk_usage_percent" in janitor_meta
            assert "current_mode" in janitor_meta
            assert "files_deleted_total" in janitor_meta

            print(
                f"\n  ✅ Heartbeat verified: "
                f"indexed={indexer_meta['total_indexed']}, "
                f"disk={janitor_meta['disk_usage_percent']}%, "
                f"mode={janitor_meta['current_mode']}"
            )
        finally:
            podman_stop_rm(processor_name)

    @pytest.mark.timeout(90)
    def test_upload_worker_starts_with_processor(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
    ) -> None:
        """Upload worker initializes successfully when Processor starts."""
        require_processor_image()

        workspace = tmp_path / "recorder"
        workspace.mkdir(parents=True, exist_ok=True)
        workspace.chmod(0o777)

        processor_name = f"silvasonic-processor-uw-start-{run_id}"

        try:
            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{workspace}:/data/recorder:z"],
                network=system_network,
            )

            redis_host, redis_port, _ = system_redis
            r = Redis(host=redis_host, port=redis_port, decode_responses=True)

            def is_upload_worker_registered() -> bool:
                keys = cast("list[str]", r.keys("silvasonic:status:*"))
                for key in keys:
                    val = r.get(key)
                    if val:
                        try:
                            data = json.loads(str(val))
                            if data.get("service") == "processor":
                                comp = data.get("health", {}).get("components", {})
                                if "upload_worker" in comp:
                                    return True
                        except Exception:
                            continue
                return False

            wait_until(
                "Upload worker reported in Processor heartbeat",
                is_upload_worker_registered,
                timeout=25,
            )
            r.close()

            print("\n  ✅ Upload worker start verified.")
        finally:
            podman_stop_rm(processor_name)

    @pytest.mark.timeout(90)
    def test_upload_disabled_no_rclone(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
    ) -> None:
        """A switched-off cloud_sync module skips upload worker processing safely."""
        require_processor_image()

        workspace = tmp_path / "recorder"
        workspace.mkdir(parents=True, exist_ok=True)
        workspace.chmod(0o777)

        processor_name = f"silvasonic-processor-uw-dis-{run_id}"

        try:
            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{workspace}:/data/recorder:z"],
                network=system_network,
            )

            redis_host, redis_port, _ = system_redis
            r = Redis(host=redis_host, port=redis_port, decode_responses=True)

            def is_upload_worker_disabled() -> bool:
                keys = cast("list[str]", r.keys("silvasonic:status:*"))
                for key in keys:
                    val = r.get(key)
                    if val:
                        try:
                            data = json.loads(str(val))
                            if data.get("service") == "processor":
                                comp = data.get("health", {}).get("components", {})
                                uw = comp.get("upload_worker", {})
                                if uw.get("details") == "state: disabled":
                                    return True
                        except Exception:
                            continue
                return False

            wait_until(
                "Upload worker reports disabled state in heartbeat",
                is_upload_worker_disabled,
                timeout=25,
            )
            r.close()

            logs = podman_logs(processor_name)
            assert "rclone" not in logs.lower(), (
                f"Upload worker should not spawn rclone when disabled:\n{logs}"
            )

            print("\n  ✅ Upload worker handles disabled state.")
        finally:
            podman_stop_rm(processor_name)

    @pytest.mark.timeout(120)
    def test_processor_restart_idempotent(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
    ) -> None:
        """Stop and restart Processor → no duplicate recordings rows."""
        require_recorder_image()
        require_processor_image()

        db_container, _ = system_db

        recordings_root = tmp_path / "recorder"
        device_workspace = recordings_root / "test-device"
        recordings_root.mkdir(parents=True, exist_ok=True)
        device_workspace.mkdir(parents=True, exist_ok=True)
        recordings_root.chmod(0o777)
        device_workspace.chmod(0o777)

        recorder_name = f"silvasonic-recorder-restart-{run_id}"
        processor_name = f"silvasonic-processor-restart-{run_id}"

        processor_env = make_processor_env()

        try:
            # Start Recorder
            podman_run(
                recorder_name,
                "localhost/silvasonic_recorder:latest",
                env=make_recorder_env(),
                volumes=[f"{device_workspace}:/app/workspace:z"],
                network=system_network,
            )

            # Wait for Recorder to produce WAV files
            data_dir = device_workspace / "data" / "processed"
            wait_for_segments(data_dir, min_count=1, timeout=30)

            # Start Processor (first run)
            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=processor_env,
                volumes=[f"{recordings_root}:/data/recorder:z"],
                network=system_network,
            )
            # Wait for recordings
            count_first = wait_for_db_rows(
                db_container,
                "SELECT COUNT(*) FROM recordings",
                min_count=1,
                timeout=30,
            )

            # Stop Processor
            podman_stop_rm(processor_name)
            time.sleep(2)

            # Restart Processor (second run)
            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=processor_env,
                volumes=[f"{recordings_root}:/data/recorder:z"],
                network=system_network,
            )
            # Wait for reconciliation to complete (ensures indexer ran)
            wait_for_log_pattern(
                processor_name,
                "reconciliation.completed",
                timeout=30,
            )
            count_str = db_query(db_container, "SELECT COUNT(*) FROM recordings")
            count_second = int(count_str) if count_str else 0

            # Check for duplicates: each processed_path must be unique
            dup_str = db_query(
                db_container,
                """SELECT processed_path, COUNT(*) as cnt
                   FROM recordings
                   GROUP BY processed_path
                   HAVING COUNT(*) > 1""",
            )
            duplicate_rows = [line for line in dup_str.splitlines() if line.strip()]

            assert len(duplicate_rows) == 0, (
                f"Duplicate recordings found after restart: {duplicate_rows}"
            )
            assert count_second >= count_first, (
                f"Recordings should not decrease after restart: {count_first} → {count_second}"
            )

            print(
                f"\n  ✅ Restart idempotent: {count_first} → {count_second} recordings, "
                f"0 duplicates"
            )
        finally:
            podman_stop_rm(processor_name)
            podman_stop_rm(recorder_name)

    @pytest.mark.timeout(120)
    def test_concurrent_recorders_indexed(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
    ) -> None:
        """Two Recorder containers produce WAV files → both indexed correctly."""
        require_recorder_image()
        require_processor_image()

        db_container, _ = system_db

        # Separate workspace directories per recorder
        workspace_a = tmp_path / "recorder" / "mic-aaa"
        workspace_b = tmp_path / "recorder" / "mic-bbb"
        workspace_root = tmp_path / "recorder"
        workspace_a.mkdir(parents=True, exist_ok=True)
        workspace_b.mkdir(parents=True, exist_ok=True)
        workspace_root.chmod(0o777)
        workspace_a.chmod(0o777)
        workspace_b.chmod(0o777)

        recorder_a = f"silvasonic-recorder-conc-a-{run_id}"
        recorder_b = f"silvasonic-recorder-conc-b-{run_id}"
        processor_name = f"silvasonic-processor-conc-{run_id}"

        try:
            # Start two Recorders writing to separate subdirectories
            for rec_name, ws in [
                (recorder_a, workspace_a),
                (recorder_b, workspace_b),
            ]:
                podman_run(
                    rec_name,
                    "localhost/silvasonic_recorder:latest",
                    env=make_recorder_env(),
                    volumes=[f"{ws}:/app/workspace:z"],
                    network=system_network,
                )

            # Wait for both to produce segments
            wait_until(
                "audio segments from both recorders",
                lambda: list_audio_segments(workspace_a) and list_audio_segments(workspace_b),
                timeout=30,
            )

            # Start Processor pointing to parent directory
            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{workspace_root}:/data/recorder:z"],
                network=system_network,
            )

            # Wait for Processor to index from both recorders
            count = wait_for_db_rows(
                db_container,
                "SELECT COUNT(*) FROM recordings",
                min_count=2,
                timeout=30,
            )

            hardware_str = db_query(
                db_container,
                "SELECT DISTINCT m.hardware_id FROM recordings r "
                "JOIN microphones m ON m.id = r.microphone_id",
            )
            hardware_ids = {line.strip() for line in hardware_str.splitlines() if line.strip()}

            if count == 0:
                print(f"\n--- PROCESSOR LOGS ---\n{podman_logs(processor_name)}")
                print(f"\n--- RECORDER A LOGS ---\n{podman_logs(recorder_a)}")
                print(f"\n--- RECORDER B LOGS ---\n{podman_logs(recorder_b)}")
                print(f"\n--- WORKSPACE ---\n{list_audio_segments(workspace_root)}")

            assert count >= 2, f"Expected recordings from both recorders, got {count}"
            assert len(hardware_ids) == 2, f"Expected 2 distinct microphones, got {hardware_ids}"
            assert "mic-aaa" in hardware_ids, f"mic-aaa not in hardware_ids: {hardware_ids}"
            assert "mic-bbb" in hardware_ids, f"mic-bbb not in hardware_ids: {hardware_ids}"

            print(
                f"\n  ✅ Concurrent indexing verified: {count} recordings "
                f"from hardware_ids={hardware_ids}"
            )
        finally:
            podman_stop_rm(processor_name)
            podman_stop_rm(recorder_a)
            podman_stop_rm(recorder_b)
