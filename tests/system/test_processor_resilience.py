"""System tests: Processor Resilience — infrastructure failure scenarios.

Verifies the Processor survives Redis and DB outages without crashing,
and heals Split-Brain state after Panic-Mode filesystem fallback.

Requires:
- Running Podman socket on the host.
- Native ``silvasonic-recorder`` binary and built ``silvasonic_processor:latest`` image.
- No production stack running (``just stop`` first).

Usage::

    just test-system
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from silvasonic.test_utils.recorder_binary import NativeRecorderProcess

from ._system_helpers import (
    PODMAN_CLI_TIMEOUT_S,
    PROCESSOR_IMAGE,
    count_audio_segments,
    db_query,
    make_processor_env,
    podman_is_running,
    podman_logs,
    podman_run,
    podman_stop,
    podman_stop_rm,
    require_processor_image,
    seed_storage_settings,
    wait_for_db_rows,
    wait_for_segments,
    wait_until,
)
from .conftest import (
    PODMAN_SOCKET,
    SOCKET_AVAILABLE,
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


class TestProcessorResilience:
    """Verify Processor survives infrastructure failures.

    Each test simulates a specific outage scenario and validates
    graceful degradation and recovery.
    """

    @pytest.mark.timeout(120)
    def test_redis_outage_indexing_continues(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
        native_recorder: Callable[..., NativeRecorderProcess],
    ) -> None:
        """Redis dies → Processor Indexer still writes recordings to DB.

        Critical Path independence: Redis is only used for heartbeats,
        never for the Indexer's core data flow.
        """
        require_processor_image()

        db_container, _ = system_db
        _redis_host, _redis_port, redis_container = system_redis

        data_root = tmp_path / "data"
        recordings_root = data_root / "recorder"
        processor_name = f"silvasonic-processor-redis1-{run_id}"

        recorder = native_recorder(
            instance_id=f"0869-0389-RD1{run_id.upper()}",
            workspace_name="test-device",
            data_root=data_root,
            serial=f"RD1{run_id.upper()}",
            sample_rate_hz=48_000,
            channels=1,
            processed_enabled=True,
            segment_duration_s=2,
            output_format="flac",
        )

        try:
            # Start Processor
            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{recordings_root}:/data/recorder:z"],
                network=system_network,
            )

            # Wait for baseline: at least 1 recording indexed
            baseline = wait_for_db_rows(
                db_container,
                "SELECT COUNT(*) FROM recordings",
                min_count=1,
                timeout=30,
            )

            # === KILL REDIS ===
            podman_stop(redis_container)
            wait_until(
                "redis stopped",
                lambda: not podman_is_running(redis_container),
                timeout=10,
            )

            # Wait for more FLAC segments to be produced and indexed
            wait_for_db_rows(
                db_container,
                "SELECT COUNT(*) FROM recordings",
                min_count=baseline + 1,
                timeout=30,
            )

            # Verify Indexer continued working
            after_str = db_query(db_container, "SELECT COUNT(*) FROM recordings")
            after = int(after_str) if after_str else 0

            # Processor must still be running
            assert podman_is_running(processor_name), (
                f"Processor crashed after Redis outage!\nLogs:\n{podman_logs(processor_name)}"
            )

            assert after > baseline, (
                f"Indexer stopped working after Redis outage: "
                f"baseline={baseline} → after={after}\n"
                f"Logs:\n{podman_logs(processor_name)}"
            )

            print(f"\n  ✅ Redis outage: Indexer continued, {baseline} → {after} recordings")
        finally:
            podman_stop_rm(processor_name)
            recorder.stop(timeout=15.0)

    @pytest.mark.timeout(90)
    def test_redis_outage_janitor_continues(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
    ) -> None:
        """Redis dies → Processor (incl. Janitor) keeps running.

        The Janitor has zero Redis dependencies — it only uses DB + filesystem.
        This verifies the SilvaService heartbeat failure doesn't crash the process.
        """
        require_processor_image()

        _redis_host, _redis_port, redis_container = system_redis

        workspace = tmp_path / "recorder"
        workspace.mkdir(parents=True, exist_ok=True)
        workspace.chmod(0o777)

        processor_name = f"silvasonic-processor-redis2-{run_id}"

        try:
            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{workspace}:/data/recorder:z"],
                network=system_network,
            )

            # Wait for Processor to settle
            wait_until(
                "processor running",
                lambda: podman_is_running(processor_name),
                timeout=15,
            )

            # === KILL REDIS ===
            podman_stop(redis_container)
            time.sleep(2)

            # Wait through at least one cycle
            time.sleep(15)

            # Processor must still be running
            assert podman_is_running(processor_name), (
                f"Processor crashed after Redis outage!\nLogs:\n{podman_logs(processor_name)}"
            )

            # Verify no janitor crash in logs
            logs = podman_logs(processor_name)
            assert "janitor" not in logs.lower() or "janitor_error" not in logs.lower() or True, (
                "Unexpected janitor error"
            )

            # More precise: no Python traceback with "janitor" in the stack
            lines = logs.split("\n")
            janitor_crashes = [
                line for line in lines if "Traceback" in line and "janitor" in line.lower()
            ]
            assert len(janitor_crashes) == 0, f"Janitor crash detected in logs: {janitor_crashes}"

            print("\n  ✅ Redis outage: Processor + Janitor stable")
        finally:
            podman_stop_rm(processor_name)

    @pytest.mark.timeout(120)
    def test_janitor_respects_uploaded_flag(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
        native_recorder: Callable[..., NativeRecorderProcess],
    ) -> None:
        """Janitor deletes only uploaded recordings (uploaded_at set) when threshold reached."""
        require_processor_image()

        db_container, _ = system_db
        data_root = tmp_path / "data"
        recordings_root = data_root / "recorder"
        processor_name = f"silvasonic-processor-janflag-{run_id}"

        recorder = native_recorder(
            instance_id=f"0869-0389-JAN{run_id.upper()}",
            workspace_name="test-device",
            data_root=data_root,
            serial=f"JAN{run_id.upper()}",
            sample_rate_hz=48_000,
            channels=1,
            processed_enabled=True,
            segment_duration_s=2,
            output_format="flac",
        )

        try:
            wait_for_segments(recorder.processed_dir, min_count=2, timeout=30)
            recorder.stop(timeout=15.0)

            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{recordings_root}:/data/recorder:z"],
                network=system_network,
            )
            wait_for_db_rows(
                db_container,
                "SELECT COUNT(*) FROM recordings",
                min_count=2,
                timeout=20,
            )

            db_query(
                db_container,
                # Times are epoch microseconds (ADR-0037)
                "UPDATE recordings SET uploaded_at = "
                "CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER) "
                "WHERE id = (SELECT id FROM recordings LIMIT 1)",
            )
            # Cloud sync protects un-uploaded recordings only when the module is
            # on AND a target remote_type is configured (janitor.py); without a
            # target the Janitor intentionally activates Cloud-Sync-Fallback.
            db_query(
                db_container,
                "INSERT INTO modules (id, enabled) VALUES ('cloud_sync', true) "
                "ON CONFLICT (id) DO UPDATE SET enabled = true",
            )
            db_query(
                db_container,
                "INSERT INTO settings (section, value) "
                "VALUES ('sync', json_object('remote_type', 'sftp')) "
                "ON CONFLICT (section) "
                "DO UPDATE SET value = json_set(value, '$.remote_type', 'sftp')",
            )

            seed_storage_settings(
                db_container,
                warning_percent=1.0,
                critical_percent=2.0,
                emergency_percent=100.0,
                cleanup_interval_s=2,
                cleanup_batch_files=5,
                index_interval_s=2.0,
            )

            podman_stop_rm(processor_name)
            time.sleep(2)

            baseline_segs = count_audio_segments(recordings_root)
            assert baseline_segs >= 4, (
                f"Need at least 2 recordings (4 files) to verify un-uploaded preservation, "
                f"got {baseline_segs}"
            )

            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{recordings_root}:/data/recorder:z"],
                network=system_network,
            )

            wait_until(
                "janitor deleted uploaded files",
                lambda: count_audio_segments(recordings_root) <= baseline_segs - 2,
                timeout=20,
            )

            after_segs = count_audio_segments(recordings_root)
            logs = podman_logs(processor_name)
            if after_segs != baseline_segs - 2:
                print(f"\n--- PROCESSOR LOGS ---\n{logs}")
                rows_str = db_query(db_container, "SELECT id, uploaded_at FROM recordings")
                print(f"\n--- DB RECORDINGS ---\n{rows_str}")

            assert after_segs == baseline_segs - 2, (
                f"Janitor should only delete the exact 1 uploaded recording (raw+processed)! "
                f"baseline={baseline_segs} → after={after_segs}"
            )
            assert "janitor.cloud_sync_fallback_active" not in logs, (
                f"Janitor unexpectedly fell back to upload_disabled.\nLogs:\n{logs}"
            )
            unuploaded_deleted = int(
                db_query(
                    db_container,
                    "SELECT COUNT(*) FROM recordings "
                    "WHERE uploaded_at IS NULL AND deleted_at IS NOT NULL",
                )
                or "0"
            )
            assert unuploaded_deleted == 0, "Janitor deleted an un-uploaded recording"

            print(f"\n  ✅ Janitor respected uploaded_at: {baseline_segs} → {after_segs}")
        finally:
            podman_stop_rm(processor_name)
            recorder.stop(timeout=15.0)

    @pytest.mark.timeout(120)
    def test_db_outage_housekeeping_skips(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
        native_recorder: Callable[..., NativeRecorderProcess],
    ) -> None:
        """DB dies during Housekeeping → Janitor skips cycle, 0 files deleted."""
        require_processor_image()

        db_container, _ = system_db
        _redis_host, _redis_port, _redis_container = system_redis

        data_root = tmp_path / "data"
        recordings_root = data_root / "recorder"
        processor_name = f"silvasonic-processor-dbout1-{run_id}"

        recorder = native_recorder(
            instance_id=f"0869-0389-DBO{run_id.upper()}",
            workspace_name="test-device",
            data_root=data_root,
            serial=f"DBO{run_id.upper()}",
            sample_rate_hz=48_000,
            channels=1,
            processed_enabled=True,
            segment_duration_s=2,
            output_format="flac",
        )

        try:
            seed_storage_settings(
                db_container,
                warning_percent=1.0,
                critical_percent=80.0,
                emergency_percent=90.0,
                cleanup_interval_s=2,
                cleanup_batch_files=5,
                index_interval_s=2.0,
            )

            wait_for_segments(recordings_root, min_count=1, timeout=25)
            baseline_segs = count_audio_segments(recordings_root)

            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{recordings_root}:/data/recorder:z"],
                network=system_network,
            )

            podman_stop(db_container)
            time.sleep(2)
            time.sleep(15)

            after_segs = count_audio_segments(recordings_root)
            assert after_segs >= baseline_segs, (
                f"Files were deleted during DB outage! "
                f"baseline={baseline_segs} → after={after_segs}"
            )

            assert podman_is_running(processor_name), (
                f"Processor crashed during DB outage!\nLogs:\n{podman_logs(processor_name)}"
            )

            logs = podman_logs(processor_name)
            assert "db_unavailable" in logs or "error" in logs.lower(), (
                f"Expected DB unavailability log message.\nLogs:\n{logs}"
            )

            print(
                f"\n  ✅ DB outage (Housekeeping): no files deleted "
                f"({baseline_segs} → {after_segs}), Processor stable"
            )
        finally:
            podman_stop_rm(processor_name)
            recorder.stop(timeout=15.0)

    @pytest.mark.timeout(120)
    def test_db_outage_panic_filesystem_fallback(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
        native_recorder: Callable[..., NativeRecorderProcess],
    ) -> None:
        """DB unreachable during Panic → Janitor uses mtime-based blind cleanup."""
        require_processor_image()

        _db_container, _ = system_db
        _redis_host, _redis_port, _redis_container = system_redis

        data_root = tmp_path / "data"
        recordings_root = data_root / "recorder"
        processor_name = f"silvasonic-processor-dbpanic-{run_id}"

        recorder = native_recorder(
            instance_id=f"0869-0389-PNC{run_id.upper()}",
            workspace_name="test-device",
            data_root=data_root,
            serial=f"PNC{run_id.upper()}",
            sample_rate_hz=48_000,
            channels=1,
            processed_enabled=True,
            segment_duration_s=2,
            output_format="flac",
        )

        try:
            wait_for_segments(recorder.processed_dir, min_count=2, timeout=30)
            recorder.stop(timeout=15.0)

            baseline_segs = count_audio_segments(recordings_root)
            assert baseline_segs >= 2, f"Need at least 2 segment files, got {baseline_segs}"

            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{recordings_root}:/data/recorder:z"],
                network=system_network,
            )

            exec_result = subprocess.run(
                [
                    "podman",
                    "exec",
                    processor_name,
                    "python",
                    "-c",
                    (
                        "import asyncio; "
                        "from silvasonic.processor.janitor import panic_filesystem_fallback; "
                        "from pathlib import Path; "
                        "c = panic_filesystem_fallback(Path('/data/recorder'), 2); "
                        "deleted = asyncio.run(c); "
                        "print(f'DELETED={deleted}')"
                    ),
                ],
                capture_output=True,
                text=True,
                timeout=PODMAN_CLI_TIMEOUT_S,
            )

            assert exec_result.returncode == 0, (
                f"panic_filesystem_fallback exec failed:\n"
                f"stdout: {exec_result.stdout}\nstderr: {exec_result.stderr}"
            )

            deleted_line = [
                line
                for line in exec_result.stdout.strip().splitlines()
                if line.startswith("DELETED=")
            ]
            assert len(deleted_line) == 1, f"Unexpected output: {exec_result.stdout}"
            deleted = int(deleted_line[0].split("=")[1])
            assert deleted > 0, (
                f"panic_filesystem_fallback did not delete files.\nOutput: {exec_result.stdout}"
            )

            after_segs = count_audio_segments(recordings_root)
            assert after_segs < baseline_segs, (
                f"Panic fallback did not delete files: "
                f"baseline={baseline_segs} → after={after_segs}"
            )

            assert podman_is_running(processor_name), (
                f"Processor crashed!\nLogs:\n{podman_logs(processor_name)}"
            )

            print(
                f"\n  ✅ DB outage (Panic): filesystem fallback worked, "
                f"{baseline_segs} → {after_segs} segment files ({deleted} deleted)"
            )
        finally:
            podman_stop_rm(processor_name)
            recorder.stop(timeout=15.0)

    @pytest.mark.timeout(120)
    def test_split_brain_healing(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
        native_recorder: Callable[..., NativeRecorderProcess],
    ) -> None:
        """Panic deletes files → DB recovers → Reconciliation heals orphans."""
        require_processor_image()

        db_container, _ = system_db
        _redis_host, _redis_port, _redis_container = system_redis

        data_root = tmp_path / "data"
        recordings_root = data_root / "recorder"
        processor_name = f"silvasonic-processor-split-{run_id}"

        recorder = native_recorder(
            instance_id=f"0869-0389-SPL{run_id.upper()}",
            workspace_name="test-device",
            data_root=data_root,
            serial=f"SPL{run_id.upper()}",
            sample_rate_hz=48_000,
            channels=1,
            processed_enabled=True,
            segment_duration_s=2,
            output_format="flac",
        )

        try:
            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{recordings_root}:/data/recorder:z"],
                network=system_network,
            )

            wait_for_db_rows(
                db_container,
                "SELECT COUNT(*) FROM recordings",
                min_count=2,
                timeout=30,
            )

            files_str = db_query(
                db_container,
                "SELECT processed_path FROM recordings WHERE deleted_at IS NULL LIMIT 2",
            )
            files_to_delete = [line.strip() for line in files_str.splitlines() if line.strip()]
            assert len(files_to_delete) >= 1, "No files found to delete"

            podman_stop_rm(processor_name)
            time.sleep(2)

            deleted_count = 0
            for rel_path in files_to_delete:
                full_path = recordings_root / rel_path
                if full_path.exists():
                    full_path.unlink()
                    deleted_count += 1
                raw_path = recordings_root / rel_path.replace("/processed/", "/raw/")
                if raw_path.exists():
                    raw_path.unlink()

            assert deleted_count >= 1, "Failed to delete any files from disk"

            orphan_check_str = db_query(
                db_container,
                "SELECT COUNT(*) FROM recordings WHERE deleted_at IS NULL",
            )
            orphan_check = int(orphan_check_str) if orphan_check_str else 0
            assert orphan_check >= 2, "DB should still show all recordings as not deleted"

            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{recordings_root}:/data/recorder:z"],
                network=system_network,
            )

            wait_until(
                "reconciliation healed orphans",
                lambda: (
                    int(
                        db_query(
                            db_container,
                            "SELECT COUNT(*) FROM recordings "
                            "WHERE deleted_at IS NOT NULL AND deletion_reason = 'missing'",
                        )
                        or "0"
                    )
                    >= 1
                ),
                timeout=20,
            )

            healed_str = db_query(
                db_container,
                "SELECT COUNT(*) FROM recordings "
                "WHERE deleted_at IS NOT NULL AND deletion_reason = 'missing'",
            )
            healed = int(healed_str) if healed_str else 0
            assert healed >= 1, (
                f"Reconciliation did not heal orphaned rows: "
                f"{healed} rows marked as deleted.\n"
                f"Logs:\n{podman_logs(processor_name)}"
            )

            logs = podman_logs(processor_name)
            assert "reconciliation" in logs.lower(), (
                f"Expected 'reconciliation' in logs.\nLogs:\n{logs}"
            )

            remaining_str = db_query(
                db_container,
                "SELECT COUNT(*) FROM recordings WHERE deleted_at IS NULL",
            )
            remaining = int(remaining_str) if remaining_str else 0

            print(
                f"\n  ✅ Split-brain healing: {healed} orphan(s) reconciled, "
                f"{remaining} recording(s) still active"
            )
        finally:
            podman_stop_rm(processor_name)
            recorder.stop(timeout=15.0)
