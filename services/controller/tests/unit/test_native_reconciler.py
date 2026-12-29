"""Unit tests for WorkerMarkerStore and NativeReconciliationLoop (ADR-0042, R2)."""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller.device_scanner import DeviceScanError, ScanResult
from silvasonic.controller.native_reconciler import (
    CycleAbortedError,
    MicrophoneStateEvaluator,
    NativeReconciliationLoop,
    StatusFilesMonitor,
)
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.recorder_health import RecorderHealthMonitor
from silvasonic.controller.worker_markers import WORKER_MODULES, WorkerMarkerStore
from silvasonic.core.database.models.system import Module, SettingsSection
from silvasonic.core.health import HealthMonitor
from silvasonic.core.runtime_status import STATUS_FILE, Freshness
from silvasonic.core.schemas.recorder import (
    AlsaDeviceSelector,
    RecorderAudioConfig,
    RecorderConfig,
)
from silvasonic.core.schemas.status import HeartbeatPayload, RecorderStatus
from silvasonic.core.worker_marker import is_marker_present, marker_path
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

DEVICE_ID = "0869-0389-TEST0001"
OTHER_ID = "0869-0389-TEST0002"


def _recorder_cfg(
    instance_id: str = DEVICE_ID, workspace_name: str = "ultramic-384-evo-0001"
) -> RecorderConfig:
    return RecorderConfig(
        contract_version=1,
        revision=1,
        instance_id=instance_id,
        profile_slug="ultramic_384_evo",
        workspace_name=workspace_name,
        device=AlsaDeviceSelector(kind="alsa", alsa_device="hw:2,0"),
        audio=RecorderAudioConfig(sample_rate_hz=384_000, channels=1, sample_format="S16LE"),
        output_format="flac",
    )


class _StaticRecorders(MicrophoneStateEvaluator):
    def __init__(
        self,
        configs: list[RecorderConfig],
        *,
        failed_ids: frozenset[str] = frozenset(),
        error: Exception | None = None,
    ) -> None:
        super().__init__()
        self._configs = configs
        self._failed_ids = failed_ids
        self._error = error

    async def evaluate(self, session: Any) -> list[RecorderConfig]:
        if self._error is not None:
            raise self._error
        self.failed_hardware_ids = self._failed_ids
        self.awaiting_workspace_ids = frozenset()
        return list(self._configs)


def _session_with_modules(
    enabled_modules: list[str] | None = None,
    *,
    modules_error: Exception | None = None,
    birdnet_model_setting: str | None = None,
) -> AsyncMock:
    session = AsyncMock()
    enabled_set = set(enabled_modules or [])

    async def fake_execute(stmt: Any) -> MagicMock:
        res = MagicMock()
        if "modules" in str(stmt):
            if modules_error is not None:
                raise modules_error
            res.scalars.return_value.all.return_value = [
                Module(id=w, enabled=(w in enabled_set)) for w in WORKER_MODULES
            ]
        else:
            res.scalars.return_value.all.return_value = []
        return res

    async def fake_get(model_cls: Any, key: Any) -> Any:
        if birdnet_model_setting is not None and model_cls is SettingsSection and key == "birdnet":
            return SettingsSection(section="birdnet", value={"model": birdnet_model_setting})
        return None

    session.execute = AsyncMock(side_effect=fake_execute)
    session.get = AsyncMock(side_effect=fake_get)
    return session


# ===================================================================
# WorkerMarkerStore (S8-3, Ruling E-1, Chief addendum #3)
# ===================================================================


@pytest.mark.unit
class TestWorkerMarkerStore:
    """Presence-only atomic worker activation markers under worker_markers_dir()."""

    def test_defaults_directory_to_core_paths_worker_markers_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        data_root = tmp_path / "station-data"
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(data_root))
        monkeypatch.delenv("SILVASONIC_WORKER_MARKERS_DIR", raising=False)

        store = WorkerMarkerStore()
        assert store.markers_dir == data_root / "config" / "modules"
        assert store.path_for("birdnet") == marker_path("birdnet")
        assert store.path_for("bats") == marker_path("bats")

    def test_enable_writes_atomically_once_and_idle_cycle_does_not_rewrite(
        self, tmp_path: Path
    ) -> None:
        markers_dir = tmp_path / "config" / "modules"
        store = WorkerMarkerStore(markers_dir)

        events: list[str] = []
        tmp_dirs: list[Path | None] = []
        real_fsync = os.fsync
        real_replace = os.replace
        real_ntf = tempfile.NamedTemporaryFile

        def spy_ntf(*args: Any, **kwargs: Any) -> Any:
            raw_dir = kwargs.get("dir")
            tmp_dirs.append(Path(raw_dir) if raw_dir is not None else None)
            return real_ntf(*args, **kwargs)

        def spy_fsync(fd: int) -> None:
            kind = "dir_fsync" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file_fsync"
            events.append(kind)
            real_fsync(fd)

        def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            src_name = Path(src).name
            assert src_name.startswith(".") and src_name.endswith(".tmp")
            events.append(f"replace:{Path(dst).name}")
            real_replace(src, dst)

        with (
            patch(
                "silvasonic.controller.worker_markers.tempfile.NamedTemporaryFile",
                side_effect=spy_ntf,
            ),
            patch("silvasonic.controller.worker_markers.os.fsync", side_effect=spy_fsync),
            patch("silvasonic.controller.worker_markers.os.replace", side_effect=spy_replace),
        ):
            result = store.sync(["birdnet"])

        assert result.created == frozenset({"birdnet"})
        assert result.removed == frozenset()
        assert result.failed == frozenset()
        assert events == ["file_fsync", "replace:birdnet.enabled", "dir_fsync"]
        assert tmp_dirs == [markers_dir]

        birdnet_file = markers_dir / "birdnet.enabled"
        bats_file = markers_dir / "bats.enabled"
        assert is_marker_present(birdnet_file) is True
        assert not bats_file.exists()
        assert stat.S_IMODE(birdnet_file.stat().st_mode) == 0o644

        # Exactly one compact JSON line with contract_version=1 and RFC 3339 updated_at.
        raw_text = birdnet_file.read_text(encoding="utf-8")
        assert raw_text.endswith("\n")
        assert len(raw_text.splitlines()) == 1
        parsed = json.loads(raw_text)
        assert set(parsed) == {"contract_version", "updated_at"}
        assert parsed["contract_version"] == 1
        assert "enabled" not in parsed
        datetime.fromisoformat(parsed["updated_at"].replace("Z", "+00:00"))

        # Idle cycle performs zero writes (inode and mtime unchanged).
        before_stat = birdnet_file.stat()
        with patch("silvasonic.controller.worker_markers.os.replace") as mock_replace:
            result2 = store.sync(["birdnet"])
            mock_replace.assert_not_called()
        assert result2.created == frozenset()
        assert result2.unchanged == frozenset({"birdnet", "bats"})
        after_stat = birdnet_file.stat()
        assert after_stat.st_ino == before_stat.st_ino
        assert after_stat.st_mtime_ns == before_stat.st_mtime_ns

    def test_disable_unlinks_marker_and_never_writes_disabled_file(self, tmp_path: Path) -> None:
        markers_dir = tmp_path / "config" / "modules"
        store = WorkerMarkerStore(markers_dir)
        store.sync(["birdnet", "bats"])
        assert (markers_dir / "birdnet.enabled").is_file()
        assert (markers_dir / "bats.enabled").is_file()

        result = store.sync(["bats"])
        assert result.removed == frozenset({"birdnet"})
        assert not (markers_dir / "birdnet.enabled").exists()
        assert (markers_dir / "bats.enabled").is_file()

        # Disabling both leaves zero marker files on disk (never a "disabled" file).
        result2 = store.sync([])
        assert result2.removed == frozenset({"bats"})
        assert [p.name for p in markers_dir.iterdir()] == []

    def test_non_worker_modules_like_cloud_sync_get_no_marker(self, tmp_path: Path) -> None:
        markers_dir = tmp_path / "config" / "modules"
        store = WorkerMarkerStore(markers_dir)
        assert set(WORKER_MODULES) == {"birdnet", "bats"}

        result = store.sync(["cloud_sync"])
        assert result.created == frozenset()
        assert not markers_dir.exists()

    def test_symlink_escape_refused_and_per_worker_error_isolated(self, tmp_path: Path) -> None:
        markers_dir = tmp_path / "config" / "modules"
        markers_dir.mkdir(parents=True)
        outside = tmp_path / "outside.txt"
        outside.write_text("keep", encoding="utf-8")
        (markers_dir / "birdnet.enabled").symlink_to(outside)

        store = WorkerMarkerStore(markers_dir)
        result = store.sync(["birdnet", "bats"])

        assert result.failed == frozenset({"birdnet"})
        assert result.created == frozenset({"bats"})
        assert (markers_dir / "bats.enabled").is_file()
        assert outside.read_text(encoding="utf-8") == "keep"

    def test_disk_full_on_one_worker_still_disables_other(self, tmp_path: Path) -> None:
        markers_dir = tmp_path / "config" / "modules"
        store = WorkerMarkerStore(markers_dir)
        store.sync(["birdnet"])

        with patch(
            "silvasonic.controller.worker_markers.tempfile.NamedTemporaryFile",
            side_effect=OSError(errno.ENOSPC, "No space left on device"),
        ):
            result = store.sync(["bats"])

        assert result.removed == frozenset({"birdnet"})
        assert result.failed == frozenset({"bats"})
        assert not (markers_dir / "birdnet.enabled").exists()

    def test_sync_cleans_up_stale_tmp_files_from_power_loss(self, tmp_path: Path) -> None:
        """L4: sync sweeps leftover .*.tmp regular files without touching markers or symlinks."""
        from structlog.testing import capture_logs

        markers_dir = tmp_path / "config" / "modules"
        store = WorkerMarkerStore(markers_dir)
        store.sync(["birdnet"])
        birdnet_file = markers_dir / "birdnet.enabled"
        before_ino = birdnet_file.stat().st_ino

        stale_a = markers_dir / ".birdnet.crash1.tmp"
        stale_b = markers_dir / ".bats.crash2.tmp"
        stale_a.write_text("partial", encoding="utf-8")
        stale_b.write_text("partial", encoding="utf-8")
        keep_hidden = markers_dir / ".keep"
        keep_hidden.write_text("keep", encoding="utf-8")
        outside = tmp_path / "outside.txt"
        outside.write_text("do-not-touch", encoding="utf-8")
        symlink_tmp = markers_dir / ".escape.tmp"
        symlink_tmp.symlink_to(outside)

        fsynced_dirs: list[Path] = []
        with (
            patch(
                "silvasonic.controller.worker_markers._fsync_dir",
                side_effect=lambda d: fsynced_dirs.append(d),
            ),
            capture_logs() as logs,
        ):
            result = store.sync(["birdnet"])

        assert result.failed == frozenset()
        assert not stale_a.exists()
        assert not stale_b.exists()
        assert birdnet_file.is_file()
        assert birdnet_file.stat().st_ino == before_ino
        assert keep_hidden.is_file()
        assert symlink_tmp.is_symlink()
        assert outside.read_text(encoding="utf-8") == "do-not-touch"
        assert fsynced_dirs == [markers_dir]
        removed_names = sorted(
            e["name"] for e in logs if e["event"] == "worker_markers.stale_tmp_removed"
        )
        assert removed_names == [".bats.crash2.tmp", ".birdnet.crash1.tmp"]

    def test_sync_preserve_workers_leaves_existing_marker_untouched(self, tmp_path: Path) -> None:
        """L3: preserve_workers keeps a worker's existing marker untouched while syncing others."""
        markers_dir = tmp_path / "config" / "modules"
        store = WorkerMarkerStore(markers_dir)
        store.sync(["birdnet", "bats"])
        birdnet_file = markers_dir / "birdnet.enabled"
        before_bytes = birdnet_file.read_bytes()
        before_ino = birdnet_file.stat().st_ino

        result = store.sync([], preserve_workers=["birdnet"])

        assert result.removed == frozenset({"bats"})
        assert result.unchanged == frozenset({"birdnet"})
        assert birdnet_file.is_file()
        assert birdnet_file.read_bytes() == before_bytes
        assert birdnet_file.stat().st_ino == before_ino
        assert not (markers_dir / "bats.enabled").exists()


# ===================================================================
# NativeReconciliationLoop (S8-4, R2)
# ===================================================================


def _stale_status(runtime: Path) -> None:
    (runtime / DEVICE_ID).mkdir()
    path = runtime / DEVICE_ID / STATUS_FILE
    old = time.time() - 3600.0
    beat = HeartbeatPayload(
        service="recorder",
        instance_id=DEVICE_ID,
        timestamp=old,
        health={"status": "ok", "live": True, "components": {}},
        activity="recording",
        meta={},
        interval_s=10.0,
        recorder=RecorderStatus(
            state="recording",
            start_count=1,
            frames_dropped=0,
            segments_promoted=1,
            config_revision=1,
            profile_slug="ultramic_384_evo",
            clock_synchronized=True,
        ),
    )
    path.write_text(beat.model_dump_json(), encoding="utf-8")
    os.utime(path, (old, old))


def _corrupt_status(runtime: Path) -> None:
    (runtime / DEVICE_ID).mkdir()
    (runtime / DEVICE_ID / STATUS_FILE).write_text("{broken json", encoding="utf-8")


def _missing_status(runtime: Path) -> None:
    (runtime / DEVICE_ID).mkdir()


def _runtime_missing(runtime: Path) -> None:
    runtime.rmdir()


def _runtime_unreadable(runtime: Path) -> None:
    runtime.chmod(0o000)


BROKEN_RUNTIME_CASES: dict[str, Callable[[Path], None]] = {
    "missing_status": _missing_status,
    "stale_status": _stale_status,
    "corrupt_status": _corrupt_status,
    "runtime_missing": _runtime_missing,
    "runtime_unreadable": _runtime_unreadable,
}


@pytest.mark.unit
class TestNativeReconciliationLoop:
    """Native reconciliation loop: configs, workspace dirs, worker markers, status observability."""

    async def test_failed_modules_db_read_leaves_existing_markers_untouched(
        self, tmp_path: Path
    ) -> None:
        """Chief addendum #3: failed DB read of modules table changes NO marker on disk."""
        config_dir = tmp_path / "config" / "recorder"
        recorder_dir = tmp_path / "recorder"
        markers_dir = tmp_path / "config" / "modules"
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()

        marker_store = WorkerMarkerStore(markers_dir)
        marker_store.sync(["birdnet"])
        birdnet_marker = markers_dir / "birdnet.enabled"
        before_stat = birdnet_marker.stat()

        health = HealthMonitor()
        loop = NativeReconciliationLoop(
            hardware_evaluator=_StaticRecorders([_recorder_cfg()]),
            recorder_config_store=RecorderConfigStore(config_dir, recorder_dir=recorder_dir),
            worker_marker_store=marker_store,
            runtime_path=runtime_dir,
            interval=1.0,
        )
        loop.set_health(health)

        bad_session = _session_with_modules(
            modules_error=OperationalError("SELECT id FROM modules", {}, Exception("db locked"))
        )
        with patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session:
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=bad_session)
            mock_get_session.return_value.__aexit__ = AsyncMock(return_value=False)
            with pytest.raises(CycleAbortedError):
                await loop._reconcile_once()

        # Marker file is untouched (same inode & mtime), bats still absent.
        assert birdnet_marker.is_file()
        assert birdnet_marker.stat().st_ino == before_stat.st_ino
        assert birdnet_marker.stat().st_mtime_ns == before_stat.st_mtime_ns
        assert not (markers_dir / "bats.enabled").exists()

        # Recorder config was still written (Data Capture Integrity takes precedence).
        assert (config_dir / f"{DEVICE_ID}.json").is_file()
        assert (recorder_dir / "ultramic-384-evo-0001").is_dir()

        wm_comp = health.get_status()["components"]["worker_markers"]
        assert wm_comp["healthy"] is False
        assert wm_comp["required"] is False

    async def test_unknown_cards_and_scan_error_never_remove_existing_recorder_configs(
        self, tmp_path: Path
    ) -> None:
        """K-01: DeviceScanError and non-empty unknown_cards keep every existing config file."""
        config_dir = tmp_path / "config" / "recorder"
        recorder_dir = tmp_path / "recorder"
        markers_dir = tmp_path / "config" / "modules"
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()

        store = RecorderConfigStore(config_dir, recorder_dir=recorder_dir)
        store.sync([_recorder_cfg(DEVICE_ID, "ws-a"), _recorder_cfg(OTHER_ID, "ws-b")])

        scanner = MagicMock()
        scanner.scan.side_effect = [
            DeviceScanError("/proc/asound/cards unreadable"),
            ScanResult(devices=[], unknown_cards=[2], errors={2: "card2: vanished"}),
        ]

        health = HealthMonitor()
        loop = NativeReconciliationLoop(
            device_scanner=scanner,
            hardware_evaluator=_StaticRecorders([_recorder_cfg(DEVICE_ID, "ws-a")]),
            recorder_config_store=store,
            worker_marker_store=WorkerMarkerStore(markers_dir),
            runtime_path=runtime_dir,
            interval=1.0,
        )
        loop.set_health(health)

        session = _session_with_modules(["birdnet"])
        with patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session:
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=session)
            mock_get_session.return_value.__aexit__ = AsyncMock(return_value=False)
            # Cycle 1: DeviceScanError -> OTHER_ID config kept on disk.
            await loop._run_cycle_once()
            assert (config_dir / f"{DEVICE_ID}.json").is_file()
            assert (config_dir / f"{OTHER_ID}.json").is_file()

            # Cycle 2: unknown_cards=[2] -> OTHER_ID config still kept on disk.
            await loop._run_cycle_once()
            assert (config_dir / f"{DEVICE_ID}.json").is_file()
            assert (config_dir / f"{OTHER_ID}.json").is_file()
            assert health.get_status()["components"]["device_scan"]["healthy"] is False
            rec_comp = health.get_status()["components"]["recorders"]
            assert rec_comp["healthy"] is False
            assert "changes held: unidentified card 2" in rec_comp["details"]

    async def test_disabled_mic_held_by_unknown_card_explains_hold_in_recorders_health(
        self, tmp_path: Path
    ) -> None:
        """L1: operator disables all mics during unknown_cards -> recorders names the hold."""
        config_dir = tmp_path / "config" / "recorder"
        recorder_dir = tmp_path / "recorder"
        markers_dir = tmp_path / "config" / "modules"
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()

        store = RecorderConfigStore(config_dir, recorder_dir=recorder_dir)
        store.sync([_recorder_cfg(DEVICE_ID, "ws-a")])

        scanner = MagicMock()
        scanner.scan.side_effect = [
            ScanResult(devices=[], unknown_cards=[2], errors={2: "card2: vanished"}),
            ScanResult(devices=[]),
        ]

        health = HealthMonitor()
        loop = NativeReconciliationLoop(
            device_scanner=scanner,
            hardware_evaluator=_StaticRecorders([]),
            recorder_config_store=store,
            worker_marker_store=WorkerMarkerStore(markers_dir),
            runtime_path=runtime_dir,
            interval=1.0,
        )
        loop.set_health(health)

        session = _session_with_modules([])
        with patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session:
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=session)
            mock_get_session.return_value.__aexit__ = AsyncMock(return_value=False)

            # Cycle 1: unknown card 2 holds removal -> recorders health explains why.
            await loop._run_cycle_once()
            assert (config_dir / f"{DEVICE_ID}.json").is_file()
            rec_held = health.get_status()["components"]["recorders"]
            assert rec_held["healthy"] is False
            assert "changes held: unidentified card 2" in rec_held["details"]

            # Cycle 2: card known again -> config removed and recorders recovers.
            await loop._run_cycle_once()
            assert not (config_dir / f"{DEVICE_ID}.json").exists()
            rec_ok = health.get_status()["components"]["recorders"]
            assert rec_ok["healthy"] is True
            assert rec_ok["details"] == "no desired recorders"

    @pytest.mark.parametrize("fault", ["scan_error", "unknown_cards"])
    async def test_scan_fault_never_overwrites_existing_recorder_config(
        self, fault: str, tmp_path: Path
    ) -> None:
        """K-01 (M1): existing config is not overwritten during DeviceScanError or unknown_cards."""
        config_dir = tmp_path / "config" / "recorder"
        recorder_dir = tmp_path / "recorder"
        markers_dir = tmp_path / "config" / "modules"
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()

        cfg_v1 = _recorder_cfg(DEVICE_ID, "ws-a")
        store = RecorderConfigStore(config_dir, recorder_dir=recorder_dir)
        store.sync([cfg_v1])
        cfg_path = config_dir / f"{DEVICE_ID}.json"
        before_bytes = cfg_path.read_bytes()
        before_ino = cfg_path.stat().st_ino
        assert json.loads(before_bytes)["revision"] == 1

        cfg_v2 = cfg_v1.model_copy(
            update={"processing": cfg_v1.processing.model_copy(update={"gain_db": 18.0})}
        )
        fault_outcome: DeviceScanError | ScanResult = (
            DeviceScanError("/proc/asound/cards unreadable")
            if fault == "scan_error"
            else ScanResult(devices=[], unknown_cards=[2], errors={2: "card2: vanished"})
        )
        scanner = MagicMock()
        scanner.scan.side_effect = [fault_outcome, ScanResult(devices=[])]

        loop = NativeReconciliationLoop(
            device_scanner=scanner,
            hardware_evaluator=_StaticRecorders([cfg_v2]),
            recorder_config_store=store,
            worker_marker_store=WorkerMarkerStore(markers_dir),
            runtime_path=runtime_dir,
            interval=1.0,
        )

        session = _session_with_modules([])
        with patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session:
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=session)
            mock_get_session.return_value.__aexit__ = AsyncMock(return_value=False)

            # Cycle 1 (fault): existing file must keep exact bytes, inode, and revision 1.
            await loop._run_cycle_once()
            assert cfg_path.read_bytes() == before_bytes
            assert cfg_path.stat().st_ino == before_ino
            assert json.loads(cfg_path.read_text(encoding="utf-8"))["revision"] == 1

            # Cycle 2 (clean scan): changed profile now writes revision 2.
            await loop._run_cycle_once()
            updated = json.loads(cfg_path.read_text(encoding="utf-8"))
            assert updated["revision"] == 2
            assert updated["processing"]["gain_db"] == 18.0

    async def test_hardware_eval_db_error_leaves_configs_and_markers_untouched(
        self, tmp_path: Path
    ) -> None:
        """K-01: failed microphone DB query aborts before touching configs or markers."""
        config_dir = tmp_path / "config" / "recorder"
        markers_dir = tmp_path / "config" / "modules"
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()

        cfg_store = RecorderConfigStore(config_dir)
        cfg_store.sync([_recorder_cfg()])
        marker_store = WorkerMarkerStore(markers_dir)
        marker_store.sync(["birdnet"])

        loop = NativeReconciliationLoop(
            hardware_evaluator=_StaticRecorders(
                [],
                error=OperationalError("SELECT * FROM microphones", {}, Exception("disk error")),
            ),
            recorder_config_store=cfg_store,
            worker_marker_store=marker_store,
            runtime_path=runtime_dir,
            interval=1.0,
        )

        with patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session:
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
            mock_get_session.return_value.__aexit__ = AsyncMock(return_value=False)
            with pytest.raises(CycleAbortedError):
                await loop._reconcile_once()

        assert (config_dir / f"{DEVICE_ID}.json").is_file()
        assert (markers_dir / "birdnet.enabled").is_file()

    @pytest.mark.parametrize("state", list(BROKEN_RUNTIME_CASES), ids=list(BROKEN_RUNTIME_CASES))
    async def test_broken_status_files_never_remove_configs_or_markers(
        self, state: str, tmp_path: Path
    ) -> None:
        """R2(c): broken/missing/corrupt/stale status.json never removes configs or markers."""
        runtime = tmp_path / "runtime"
        runtime.mkdir()
        BROKEN_RUNTIME_CASES[state](runtime)

        config_dir = tmp_path / "config" / "recorder"
        recorder_dir = tmp_path / "recorder"
        markers_dir = tmp_path / "config" / "modules"

        mono_now = 1_000.0
        health = HealthMonitor()
        loop = NativeReconciliationLoop(
            hardware_evaluator=_StaticRecorders([_recorder_cfg()]),
            recorder_config_store=RecorderConfigStore(config_dir, recorder_dir=recorder_dir),
            worker_marker_store=WorkerMarkerStore(markers_dir),
            recorder_health=RecorderHealthMonitor(
                runtime, freshness=Freshness(monotonic=lambda: mono_now)
            ),
            status_files_monitor=StatusFilesMonitor(
                runtime, freshness=Freshness(monotonic=lambda: mono_now)
            ),
            runtime_path=runtime,
            interval=1.0,
        )
        loop.set_health(health)

        session = _session_with_modules(["birdnet"])
        try:
            with patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session:
                mock_get_session.return_value.__aenter__ = AsyncMock(return_value=session)
                mock_get_session.return_value.__aexit__ = AsyncMock()
                for _ in range(2):
                    await loop._run_cycle_once()
                    assert (config_dir / f"{DEVICE_ID}.json").is_file()
                    assert (markers_dir / "birdnet.enabled").is_file()
                    components = health.get_status()["components"]
                    assert components["recorders"]["healthy"] is False, state
                    assert components["recorders"]["required"] is False, state
                    assert "status_files" in components
                    assert components["status_files"]["required"] is False
                    mono_now += 50.0
        finally:
            if runtime.is_dir():
                runtime.chmod(0o700)
                for p in runtime.rglob("*"):
                    p.chmod(0o700)

    def test_native_reconciler_and_worker_markers_import_zero_podman_or_redis(self) -> None:
        """Importing native_reconciler + worker_markers loads zero Podman or Redis modules."""
        code = (
            "import sys\n"
            "import silvasonic.controller.native_reconciler\n"
            "import silvasonic.controller.worker_markers\n"
            "forbidden = (\n"
            "    'podman', 'redis', 'silvasonic.core.redis',\n"
            "    'silvasonic.controller.podman_client',\n"
            "    'silvasonic.controller.container_manager',\n"
            "    'silvasonic.controller.container_spec',\n"
            "    'silvasonic.controller.log_forwarder',\n"
            "    'silvasonic.controller.nudge_subscriber',\n"
            "    'silvasonic.controller.start_backoff',\n"
            "    'silvasonic.controller.reconciler',\n"
            ")\n"
            "found = sorted(m for m in forbidden if m in sys.modules)\n"
            "print(found)\n"
        )
        root = Path(__file__).resolve().parents[4]
        env = {
            **os.environ,
            "PYTHONPATH": f"{root / 'packages/core/src'}:{root / 'services/controller/src'}",
        }
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        assert proc.stdout.strip() == "[]"


@pytest.mark.unit
@pytest.mark.asyncio
class TestNativeBirdnetModelBudget:
    """Controller runtime fault reporting for BirdNET model budget (A2, A5, M3, L1, L5)."""

    async def test_4gb_and_8gb_native_stations_fit_under_auto_without_fault(
        self, tmp_path: Path
    ) -> None:
        """Both 4 GB (768M -> BNL) and 8 GB (1152M -> 12K) fit under ``auto`` with zero errors."""
        runtime = tmp_path / "runtime"
        runtime.mkdir()

        health = HealthMonitor()
        loop = NativeReconciliationLoop(
            hardware_evaluator=_StaticRecorders([]),
            recorder_config_store=RecorderConfigStore(
                tmp_path / "config" / "recorder", recorder_dir=tmp_path / "recorder"
            ),
            worker_marker_store=WorkerMarkerStore(tmp_path / "config" / "modules"),
            runtime_path=runtime,
            interval=1.0,
        )
        loop.set_health(health)

        session = _session_with_modules(["birdnet", "bats"], birdnet_model_setting="auto")
        host_mib = 4030

        with (
            patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session,
            patch(
                "silvasonic.controller.birdnet_model.host_memory_mib",
                side_effect=lambda: host_mib,
            ),
            capture_logs() as logs,
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=session)
            mock_get_session.return_value.__aexit__ = AsyncMock(return_value=False)

            await loop._run_cycle_once()
            assert loop._last_birdnet_fault is None

            host_mib = 8062
            await loop._run_cycle_once()
            assert loop._last_birdnet_fault is None

            assert [e for e in logs if e["event"] == "birdnet.no_model_fits"] == []

    async def test_fault_is_damped_across_cycles_clears_on_recovery_and_idles_when_disabled(
        self,
        tmp_path: Path,
    ) -> None:
        """A limit below BNL's requirement faults once across cycles, clears, and idles off."""
        runtime = tmp_path / "runtime"
        runtime.mkdir()

        health = HealthMonitor()
        loop = NativeReconciliationLoop(
            hardware_evaluator=_StaticRecorders([]),
            recorder_config_store=RecorderConfigStore(
                tmp_path / "config" / "recorder", recorder_dir=tmp_path / "recorder"
            ),
            worker_marker_store=WorkerMarkerStore(tmp_path / "config" / "modules"),
            runtime_path=runtime,
            interval=1.0,
        )
        loop.set_health(health)

        enabled_session = _session_with_modules(["birdnet"], birdnet_model_setting="auto")
        disabled_session = _session_with_modules([], birdnet_model_setting="auto")

        unit_limit_mib = 512
        active_session = enabled_session

        with (
            patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session,
            patch("silvasonic.controller.birdnet_model.host_memory_mib", return_value=4030),
            patch(
                "silvasonic.controller.birdnet_model.native_unit_memory_limit_mib",
                side_effect=lambda _host: unit_limit_mib,
            ),
            capture_logs() as logs,
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(side_effect=lambda: active_session)
            mock_get_session.return_value.__aexit__ = AsyncMock(return_value=False)

            # Two cycles at 512 MiB (< 768 MiB BNL limit) -> one error logged, health failed.
            await loop._run_cycle_once()
            await loop._run_cycle_once()

            fault_events = [e for e in logs if e["event"] == "birdnet.no_model_fits"]
            assert len(fault_events) == 1
            assert fault_events[0]["log_level"] == "error"
            assert fault_events[0]["budget_mib"] == 512
            assert fault_events[0]["needed_mib"] == 768

            comp = health.get_status()["components"]["birdnet"]
            assert comp["healthy"] is False
            assert comp["required"] is False
            assert comp["state"] == "failed"
            assert "512 MiB" in comp["details"]
            assert "768 MiB" in comp["details"]

            # Limit raised to 768 MiB (4 GB shipped default) -> fault clears to BNL running.
            unit_limit_mib = 768
            await loop._run_cycle_once()

            comp = health.get_status()["components"]["birdnet"]
            assert comp["healthy"] is True
            assert comp["required"] is False
            assert comp["state"] == "running"
            assert "birdnet-plus-3.0-10k-bnl" in comp["details"]
            assert len([e for e in logs if e["event"] == "birdnet.no_model_fits"]) == 1

            # Fault returns, then disabling birdnet transitions health to idle.
            unit_limit_mib = 512
            await loop._run_cycle_once()
            assert health.get_status()["components"]["birdnet"]["healthy"] is False
            assert len([e for e in logs if e["event"] == "birdnet.no_model_fits"]) == 2

            active_session = disabled_session
            await loop._run_cycle_once()

            comp = health.get_status()["components"]["birdnet"]
            assert comp["healthy"] is True
            assert comp["required"] is False
            assert comp["state"] == "idle"
            assert comp["details"] == "disabled"

    async def test_named_build_faults_only_below_bnl_peak_and_ignores_removed_env_var(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """L1: named 12K runs at 512 MiB (BNL peak 479), faults at 400 MiB, ignores env var."""
        monkeypatch.setenv("SILVASONIC_BIRDNET_MEMORY_LIMIT", "1152m")
        runtime = tmp_path / "runtime"
        runtime.mkdir()

        health = HealthMonitor()
        loop = NativeReconciliationLoop(
            hardware_evaluator=_StaticRecorders([]),
            recorder_config_store=RecorderConfigStore(
                tmp_path / "config" / "recorder", recorder_dir=tmp_path / "recorder"
            ),
            worker_marker_store=WorkerMarkerStore(tmp_path / "config" / "modules"),
            runtime_path=runtime,
            interval=1.0,
        )
        loop.set_health(health)

        session = _session_with_modules(["birdnet"], birdnet_model_setting="birdnet-plus-3.0-12k")
        unit_limit_mib = 512
        with (
            patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session,
            patch("silvasonic.controller.birdnet_model.host_memory_mib", return_value=4030),
            patch(
                "silvasonic.controller.birdnet_model.native_unit_memory_limit_mib",
                side_effect=lambda _host: unit_limit_mib,
            ),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=session)
            mock_get_session.return_value.__aexit__ = AsyncMock(return_value=False)

            # At 512 MiB, worker steps down to BNL (peak 479 <= 512) -> no fault.
            await loop._run_cycle_once()
            assert loop._last_birdnet_fault is None

            # At 400 MiB (< 479 peak), worker would hold -> fault even though env var says 1152m.
            unit_limit_mib = 400
            await loop._run_cycle_once()
            comp = health.get_status()["components"]["birdnet"]
            assert comp["healthy"] is False
            assert comp["state"] == "failed"
            assert "400 MiB" in comp["details"]
            assert "479 MiB" in comp["details"]
