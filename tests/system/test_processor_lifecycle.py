"""System tests: Processor Lifecycle — native Recorder → Processor Indexer pipeline.

Covers:
1. ``TestControllerBinaryIndexerChain`` (no Podman required): full stack chain
   where the Controller's ``ReconciliationLoop`` enrolls a microphone and writes
   ``<data_root>/config/recorder/<id>.json`` (cross-checked against
   ``silvasonic-recorder udev-identify``), the native Rust binary records real
   ``.flac`` segments from its mock source, both the Controller's
   ``RecorderHealthMonitor`` and the API's ``FileStatusSource`` read its typed
   status file, and the real Processor ``index_recordings()`` writes
   ``recordings`` rows from ``.flac`` into the SQLite station database.
2. ``TestProcessorLifecycle`` (Podman required): full container Processor tests
   fed by the native Rust Recorder binary (pipeline, heartbeats, upload worker,
   restart idempotency, concurrent native Recorders).
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest
from redis import Redis
from silvasonic.api.heartbeats import FileStatusSource
from silvasonic.controller.device_scanner import DeviceScanner, UsbInfo
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.reconciler import ReconciliationLoop
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.recorder_health import RecorderHealthMonitor
from silvasonic.controller.seeder import ConfigSeeder, ProfileBootstrapper
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.session import (
    create_station_engine,
    override_engine,
    reset_engine,
)
from silvasonic.processor.indexer import index_recordings
from silvasonic.test_utils.recorder_binary import (
    NativeRecorderProcess,
    create_test_sysfs_usb_card,
    require_recorder_binary,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._hw_helpers import verify_flac_integrity
from ._system_helpers import (
    PROCESSOR_IMAGE,
    db_query,
    list_audio_segments,
    make_processor_env,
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
    require_primary_mic,
    seed_primary_profile,
    seed_test_defaults,
)

pytestmark = [
    pytest.mark.system,
]


class TestControllerBinaryIndexerChain:
    """Full stack chain without Podman: Controller → native binary → Indexer → DB."""

    @pytest.mark.timeout(90)
    async def test_controller_config_to_native_recorder_to_indexer_flac_rows(
        self,
        tmp_path: Path,
        run_id: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Controller writes config → binary records FLAC → Indexer inserts recordings rows."""
        binary = require_recorder_binary()
        mic = require_primary_mic()

        data_root = tmp_path / "data"
        runtime_root = tmp_path / "runtime"
        sysfs_root = tmp_path / "sysfs"
        (data_root / "database").mkdir(parents=True)

        card_index = 4
        serial = f"CHAIN{run_id.upper()}"
        bus_path = "1-4"
        expected_id = f"{mic.vid}-{mic.pid}-{serial}"

        # 1. Build synthetic sysfs and verify Rust `udev-identify` agrees with Controller id.
        create_test_sysfs_usb_card(
            sysfs_root,
            card_index=card_index,
            vendor_id=mic.vid,
            product_id=mic.pid,
            serial=serial,
            bus_path=bus_path,
        )
        udev_proc = subprocess.run(
            [
                str(binary),
                "udev-identify",
                "--sysfs-root",
                str(sysfs_root),
                "--devpath",
                f"/class/sound/card{card_index}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert udev_proc.returncode == 0, udev_proc.stderr
        assert udev_proc.stdout.strip() == f"SILVASONIC_DEVICE_ID={expected_id}"

        # 2. Seed real SQLite station database and run Controller reconciliation.
        engine = create_station_engine(data_root / "database" / "silvasonic.db")
        override_engine(engine)
        try:
            factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
            async with factory() as session:
                await ConfigSeeder(defaults_path=seed_test_defaults(tmp_path)).seed(session)
                await ProfileBootstrapper(profiles_dir=seed_primary_profile(tmp_path)).seed(session)
                await session.commit()

            cards_file = tmp_path / "cards"
            cards_file.write_text(
                f" {card_index} [chain          ]: USB-Audio - {mic.alsa_contains} chain card\n"
                f"                      {mic.name} at usb-0000:00:14.0-4, high speed\n",
                encoding="utf-8",
            )
            usb = UsbInfo(
                vendor_id=mic.vid,
                product_id=mic.pid,
                serial=serial,
                bus_path=bus_path,
            )
            monkeypatch.setattr(
                "silvasonic.controller.device_scanner._get_usb_info_for_card",
                lambda _idx: usb,
            )

            scanner = DeviceScanner(cards_path=cards_file)
            scanned = scanner.scan_all()
            assert len(scanned) == 1
            assert scanned[0].stable_device_id == expected_id

            mgr = Mock()
            mgr.list_managed.return_value = []
            mgr.sync_state.return_value = set()

            config_store = RecorderConfigStore(data_root / "config" / "recorder")
            health_monitor = RecorderHealthMonitor(runtime_root)
            loop = ReconciliationLoop(
                mgr,
                recorder_config_store=config_store,
                recorder_health=health_monitor,
                device_scanner=scanner,
                profile_matcher=ProfileMatcher(),
                interval=1.0,
            )

            await loop._reconcile_once()
            mgr.sync_state.assert_called_once()
            desired_specs, actual_containers = mgr.sync_state.call_args.args
            assert all(
                spec.labels.get("io.silvasonic.service") != "recorder" for spec in desired_specs
            )
            assert actual_containers == []
            mgr.stop_and_remove.assert_not_called()

            cfg_path = data_root / "config" / "recorder" / f"{expected_id}.json"
            assert cfg_path.is_file(), "Controller did not write Recorder config file"
            written_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            assert written_cfg["instance_id"] == expected_id
            assert written_cfg["output_format"] == "flac"
            workspace_name = str(written_cfg["workspace_name"])

            # 3. Run the native Rust Recorder binary driven strictly by Controller's file.
            proc = NativeRecorderProcess(
                binary=binary,
                instance_id=expected_id,
                data_root=data_root,
                runtime_root=runtime_root,
                config_path=cfg_path,
                workspace_name=workspace_name,
                sysfs_root=sysfs_root,
                mock_source=True,
                fast_mock=True,
                oneshot_segments=2,
            )
            with proc:
                beat = proc.wait_for_state("recording", timeout=15.0)
                assert beat.recorder is not None
                assert beat.recorder.state == "recording"

                # Observe typed status via both Controller monitor and API reader while live.
                obs = health_monitor.check([expected_id])[expected_id]
                assert obs.healthy is True
                assert obs.status == "recording"
                api_beats = await FileStatusSource(runtime_root).read()
                assert api_beats.available
                assert expected_id in api_beats.by_instance

                wait_for_segments(proc.processed_dir, min_count=2, timeout=20.0, poll_interval=0.1)
                rc = proc.stop(timeout=15.0)
                assert rc == 0, proc.logs()

            promoted_raw = sorted(proc.raw_dir.glob("*.flac"))
            promoted_proc = sorted(proc.processed_dir.glob("*.flac"))
            assert len(promoted_raw) >= 2
            assert len(promoted_proc) >= 2
            for seg in (*promoted_raw, *promoted_proc):
                verify_flac_integrity(seg)

            # 4. Run real Processor Indexer against data_root/recorder -> recordings rows in DB.
            async with factory() as session:
                result = await index_recordings(session, data_root / "recorder")
                assert result.new >= 2, f"Expected >= 2 indexed recordings, got {result}"

                mic_row = (
                    await session.execute(
                        select(Microphone).where(Microphone.hardware_id == expected_id)
                    )
                ).scalar_one()
                rows = (
                    (
                        await session.execute(
                            select(Recording).where(Recording.microphone_id == mic_row.id)
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(rows) >= 2
                for rec in rows:
                    assert rec.raw_path is not None and rec.raw_path.endswith(".flac")
                    assert rec.processed_path is not None and rec.processed_path.endswith(".flac")
                    assert rec.sample_rate_hz == mic.sample_rate_hz
                    assert rec.duration_s > 0
        finally:
            reset_engine()
            await engine.dispose()


@pytest.mark.skipif(
    not SOCKET_AVAILABLE,
    reason=f"Podman socket not found at {PODMAN_SOCKET}",
)
class TestProcessorLifecycle:
    """Verify Processor container integration fed by the native Rust Recorder binary."""

    @pytest.mark.timeout(120)
    def test_recorder_to_processor_pipeline(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
        native_recorder: Callable[..., NativeRecorderProcess],
    ) -> None:
        """Native Recorder (mock source) → FLAC → Processor Indexer → recordings in DB."""
        require_processor_image()

        db_container, _ = system_db
        data_root = tmp_path / "data"
        recordings_root = data_root / "recorder"
        processor_name = f"silvasonic-processor-systest-{run_id}"

        recorder = native_recorder(
            instance_id=f"0869-0389-PROC{run_id.upper()}",
            workspace_name="test-device",
            data_root=data_root,
            serial=f"PROC{run_id.upper()}",
            sample_rate_hz=48_000,
            channels=1,
            processed_enabled=True,
            segment_duration_s=2,
            output_format="flac",
        )

        try:
            seg_files = wait_for_segments(recorder.processed_dir, min_count=1, timeout=30)

            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{recordings_root}:/data/recorder:z"],
                network=system_network,
            )

            count = wait_for_db_rows(
                db_container,
                "SELECT COUNT(*) FROM recordings",
                min_count=1,
                timeout=30,
            )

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
                assert processed_path.endswith(".flac"), processed_path
                assert duration_s > 0, f"duration_s must be > 0, got {duration_s}"
                assert sample_rate_hz > 0, f"sample_rate_hz must be > 0, got {sample_rate_hz}"

            print(
                f"\n  ✅ Pipeline verified: {count} recording(s) indexed from "
                f"{len(seg_files)} audio segment(s)"
            )
        finally:
            podman_stop_rm(processor_name)
            recorder.stop(timeout=15.0)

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

            assert heartbeat_raw is not None, "No processor heartbeat found in Redis after 30s"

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
        native_recorder: Callable[..., NativeRecorderProcess],
    ) -> None:
        """Stop and restart Processor → no duplicate recordings rows."""
        require_processor_image()

        db_container, _ = system_db
        data_root = tmp_path / "data"
        recordings_root = data_root / "recorder"
        processor_name = f"silvasonic-processor-restart-{run_id}"
        processor_env = make_processor_env()

        recorder = native_recorder(
            instance_id=f"0869-0389-RST{run_id.upper()}",
            workspace_name="test-device",
            data_root=data_root,
            serial=f"RST{run_id.upper()}",
            sample_rate_hz=48_000,
            channels=1,
            processed_enabled=True,
            segment_duration_s=2,
            output_format="flac",
        )

        try:
            wait_for_segments(recorder.processed_dir, min_count=1, timeout=30)

            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=processor_env,
                volumes=[f"{recordings_root}:/data/recorder:z"],
                network=system_network,
            )
            count_first = wait_for_db_rows(
                db_container,
                "SELECT COUNT(*) FROM recordings",
                min_count=1,
                timeout=30,
            )

            podman_stop_rm(processor_name)
            time.sleep(2)

            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=processor_env,
                volumes=[f"{recordings_root}:/data/recorder:z"],
                network=system_network,
            )
            wait_for_log_pattern(
                processor_name,
                "reconciliation.completed",
                timeout=30,
            )
            count_str = db_query(db_container, "SELECT COUNT(*) FROM recordings")
            count_second = int(count_str) if count_str else 0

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
                "0 duplicates"
            )
        finally:
            podman_stop_rm(processor_name)
            recorder.stop(timeout=15.0)

    @pytest.mark.timeout(120)
    def test_concurrent_recorders_indexed(
        self,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
        native_recorder: Callable[..., NativeRecorderProcess],
    ) -> None:
        """Two native Recorder binaries produce FLAC files → both indexed correctly."""
        require_processor_image()

        db_container, _ = system_db
        data_root = tmp_path / "data"
        workspace_root = data_root / "recorder"
        processor_name = f"silvasonic-processor-conc-{run_id}"

        rec_a = native_recorder(
            instance_id=f"0869-0389-CONA{run_id.upper()}",
            workspace_name="mic-aaa",
            data_root=data_root,
            runtime_root=tmp_path / "runtime",
            sysfs_root=tmp_path / "sysfs-a",
            card_index=1,
            serial=f"CONA{run_id.upper()}",
            bus_path="1-1",
            sample_rate_hz=48_000,
            channels=1,
            processed_enabled=True,
            segment_duration_s=2,
            output_format="flac",
        )
        rec_b = native_recorder(
            instance_id=f"0869-0389-CONB{run_id.upper()}",
            workspace_name="mic-bbb",
            data_root=data_root,
            runtime_root=tmp_path / "runtime",
            sysfs_root=tmp_path / "sysfs-b",
            card_index=2,
            serial=f"CONB{run_id.upper()}",
            bus_path="1-2",
            sample_rate_hz=48_000,
            channels=1,
            processed_enabled=True,
            segment_duration_s=2,
            output_format="flac",
        )

        try:
            wait_until(
                "audio segments from both native Recorders",
                lambda: (
                    list_audio_segments(rec_a.processed_dir)
                    and list_audio_segments(rec_b.processed_dir)
                ),
                timeout=30,
            )

            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env=make_processor_env(),
                volumes=[f"{workspace_root}:/data/recorder:z"],
                network=system_network,
            )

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
            rec_a.stop(timeout=15.0)
            rec_b.stop(timeout=15.0)
