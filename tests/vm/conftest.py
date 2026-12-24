"""Pytest fixtures for the station VM suite (``tests/vm/``, ``@pytest.mark.vm``)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_box.bundle import BoxError, host_arch
from silvasonic.test_utils.station_vm import (
    PreparedSlotRehearsal,
    PreparedVmArtifacts,
    SlotRehearsalVm,
    StationVm,
    VmBundleSet,
    VmError,
    create_case_disk,
    find_prepared_slot_rehearsal,
    find_prepared_vm_artifacts,
    find_vm_bundles,
    inject_root_files,
    qemu_binary_for_arch,
    render_slot_kill_hook_script,
    standin_models_files,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _host_vm_tools_available(arch: str) -> tuple[bool, str]:
    emulator = qemu_binary_for_arch(arch)
    missing = [tool for tool in (emulator, "qemu-img", "ssh", "scp") if shutil.which(tool) is None]
    if missing:
        return False, f"required QEMU/SSH host tools missing from PATH: {', '.join(missing)}"
    return True, emulator


#: Descending duration order for small subsets (< 8 tests, where xdist LoadScheduling
#: distributes tests 1-by-1 round-robin across workers).
_SLOT_FAULTS_LPT_ORDER: dict[str, int] = {
    "test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control": 0,
    "test_case_06c_real_600s_deadline_timer": 1,
    "test_case_06b_silent_recorder_and_timer_controls": 2,
    "test_case_10b_never_ending_check_no_mount_and_four_controls": 3,
    "test_case_11_ten_boots_recorder_gap_chain_and_control": 4,
    "test_case_10a_late_mount_fstab_order_and_f4_measurement": 5,
    "test_case_05c_adr0056_missing_backup_and_acceptance_controls": 6,
    "test_case_04f_power_cut_steps_8_and_9": 7,
    "test_case_04g_power_cut_step10_writes": 8,
    "test_case_05b_adr0056_mid_migration_cut_and_controls": 9,
    "test_case_04i_power_cut_guard_recovery_and_install_log_writes": 10,
    "test_case_05a_adr0056_target_and_failed_migration": 11,
    "test_case_04h_power_cut_guard_commit_writes": 12,
    "test_case_04c_power_cut_step4_and_step5_before_state": 13,
    "test_case_04d_power_cut_step5_after_state": 14,
    "test_case_04e_power_cut_steps_6_and_7": 15,
    "test_case_04a_power_cut_step2_and_control": 16,
    "test_case_04b2_power_cut_step3_root_writes": 17,
    "test_case_04b1_power_cut_step3_boot_writes": 18,
}

#: Interleaved order for full runs (>= 8 tests, where xdist LoadScheduling sends initial chunks
#: of 2 consecutive tests per worker): pairs the 4 longest tests (06a, 06c, 06b, 10b at indices
#: 0, 2, 4, 6) with the 4 shortest (04b1, 04b2, 04a, 04e at indices 1, 3, 5, 7) so the longest
#: cases always land on 4 distinct workers (gw0..gw3), followed by descending LPT for the queue.
_SLOT_FAULTS_XDIST_INTERLEAVED_ORDER: dict[str, int] = {
    "test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control": 0,
    "test_case_04b1_power_cut_step3_boot_writes": 1,
    "test_case_06c_real_600s_deadline_timer": 2,
    "test_case_04b2_power_cut_step3_root_writes": 3,
    "test_case_06b_silent_recorder_and_timer_controls": 4,
    "test_case_04a_power_cut_step2_and_control": 5,
    "test_case_10b_never_ending_check_no_mount_and_four_controls": 6,
    "test_case_04e_power_cut_steps_6_and_7": 7,
    "test_case_11_ten_boots_recorder_gap_chain_and_control": 8,
    "test_case_10a_late_mount_fstab_order_and_f4_measurement": 9,
    "test_case_05c_adr0056_missing_backup_and_acceptance_controls": 10,
    "test_case_04f_power_cut_steps_8_and_9": 11,
    "test_case_04g_power_cut_step10_writes": 12,
    "test_case_05b_adr0056_mid_migration_cut_and_controls": 13,
    "test_case_04i_power_cut_guard_recovery_and_install_log_writes": 14,
    "test_case_05a_adr0056_target_and_failed_migration": 15,
    "test_case_04h_power_cut_guard_commit_writes": 16,
    "test_case_04c_power_cut_step4_and_step5_before_state": 17,
    "test_case_04d_power_cut_step5_after_state": 18,
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Order ``test_slot_rehearsal_faults.py`` items for balanced 4-worker xdist scheduling (M3)."""
    fault_indices = [
        idx
        for idx, item in enumerate(items)
        if Path(str(getattr(item, "path", ""))).name == "test_slot_rehearsal_faults.py"
    ]
    if len(fault_indices) < 2:
        return
    order_map = (
        _SLOT_FAULTS_XDIST_INTERLEAVED_ORDER if len(fault_indices) >= 8 else _SLOT_FAULTS_LPT_ORDER
    )
    ordered_faults = sorted(
        (items[idx] for idx in fault_indices),
        key=lambda it: (order_map.get(it.name, 999), it.name),
    )
    for slot_idx, item in zip(fault_indices, ordered_faults, strict=True):
        items[slot_idx] = item


@pytest.hookimpl(tryfirst=True, wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[Any]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Record per-phase test outcomes on ``item`` so teardown dumps VM diagnostics on failure."""
    _ = call
    rep = yield
    setattr(item, f"_vm_rep_{rep.when}", rep)
    return rep


@pytest.fixture(scope="session")
def vm_artifacts() -> PreparedVmArtifacts:
    """Locate pre-built Debian 13 VM images and SSH key without downloading (R1)."""
    arch = host_arch()
    ok, detail = _host_vm_tools_available(arch)
    if not ok:
        pytest.fail(f"station VM requires QEMU and OpenSSH client: {detail}")
    try:
        return find_prepared_vm_artifacts(REPO_ROOT, arch=arch)
    except VmError as exc:
        pytest.fail(str(exc))


@pytest.fixture(scope="session")
def vm_bundles(vm_artifacts: PreparedVmArtifacts) -> VmBundleSet:
    """Locate pre-built Stage 2 release bundles and slow-migration variant without building."""
    try:
        return find_vm_bundles(REPO_ROOT, arch=vm_artifacts.arch)
    except (BoxError, VmError) as exc:
        pytest.fail(str(exc))


def _run_vm_fixture(
    backing_image: Path,
    *,
    work_dir: Path,
    ssh_key: Path,
    arch: str,
    request: pytest.FixtureRequest,
    disk_cache: str = "writeback",
) -> Iterator[StationVm]:
    vm = StationVm(
        backing_image,
        work_dir=work_dir,
        ssh_key=ssh_key,
        arch=arch,
        case_name=request.node.name,
        restrict_network=True,
        disk_cache=disk_cache,
    )
    try:
        vm.start(boot_timeout=240.0)
        yield vm
    finally:
        rep_call = getattr(request.node, "_vm_rep_call", None)
        rep_setup = getattr(request.node, "_vm_rep_setup", None)
        if (rep_call is not None and rep_call.failed) or (
            rep_setup is not None and rep_setup.failed
        ):
            diag = vm.collect_diagnostics(lines=200)
            if diag:
                print(diag)
        vm.close()


@pytest.fixture
def station_vm(
    vm_artifacts: PreparedVmArtifacts,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> Iterator[StationVm]:
    """Boot one fresh isolated Debian 13 VM overlay per test (offline ``restrict=on``)."""
    yield from _run_vm_fixture(
        vm_artifacts.base_image,
        work_dir=tmp_path / "vm",
        ssh_key=vm_artifacts.ssh_private_key,
        arch=vm_artifacts.arch,
        request=request,
        disk_cache="writeback",
    )


@pytest.fixture
def power_cut_vm(
    vm_artifacts: PreparedVmArtifacts,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> Iterator[StationVm]:
    """Boot one fresh isolated Debian 13 VM overlay with ``cache=none`` for power-cut tests."""
    yield from _run_vm_fixture(
        vm_artifacts.base_image,
        work_dir=tmp_path / "power-cut-vm",
        ssh_key=vm_artifacts.ssh_private_key,
        arch=vm_artifacts.arch,
        request=request,
        disk_cache="none",
    )


@pytest.fixture(scope="session")
def slot_rehearsal() -> PreparedSlotRehearsal:
    """Locate pre-built A/B slot rehearsal images, bundles, and base disk without building (R1)."""
    arch = host_arch()
    ok, detail = _host_vm_tools_available(arch)
    if not ok:
        pytest.fail(f"slot rehearsal requires QEMU and OpenSSH client: {detail}")
    try:
        return find_prepared_slot_rehearsal(REPO_ROOT, arch=arch)
    except VmError as exc:
        pytest.fail(str(exc))


@pytest.fixture
def open_rehearsal_vm(
    slot_rehearsal: PreparedSlotRehearsal,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> Iterator[Callable[..., SlotRehearsalVm]]:
    """Factory creating ``SlotRehearsalVm`` instances that leave guest journals on failure (R9)."""
    opened: list[SlotRehearsalVm] = []

    def _factory(
        disk_path: Path,
        *,
        case_name: str,
        disk_cache: str = "unsafe",
        watchdog_enabled: bool = True,
        watchdog_open_timeout_s: float | None = None,
        walk_preferred_partition: int | None = None,
    ) -> SlotRehearsalVm:
        idx = len(opened) + 1
        vm = SlotRehearsalVm(
            disk_path,
            work_dir=tmp_path / f"vm-{idx:02d}-{case_name}",
            ssh_key=slot_rehearsal.ssh_private_key,
            arch=slot_rehearsal.arch,
            platform=slot_rehearsal.platform,
            case_name=case_name,
            disk_cache=disk_cache,
            watchdog_enabled=watchdog_enabled,
            watchdog_open_timeout_s=watchdog_open_timeout_s,
            walk_preferred_partition=walk_preferred_partition,
        )
        opened.append(vm)
        return vm

    try:
        yield _factory
    finally:
        rep_call = getattr(request.node, "_vm_rep_call", None)
        rep_setup = getattr(request.node, "_vm_rep_setup", None)
        failed = (rep_call is not None and rep_call.failed) or (
            rep_setup is not None and rep_setup.failed
        )
        for vm in reversed(opened):
            if failed:
                print(vm.capture_guest_journal())
            vm.close()


_SHARED_CHECKPOINT_KILL_HOOK_PATH = "/usr/local/lib/silvasonic-vm/vm_slot_kill_hook.py"
_SHARED_CHECKPOINT_SET_ASIDES: tuple[str, ...] = (
    "20260101T000001Z",
    "20260101T000002Z",
    "20260101T000003Z",
)


def _file_fingerprint(path: Path) -> dict[str, Any]:
    """Fast content fingerprint for large raw images and bundles (M1)."""
    st = path.stat()
    h = hashlib.sha256()
    chunk = 65536
    with path.open("rb") as fh:
        h.update(fh.read(chunk))
        if st.st_size > chunk:
            fh.seek(max(0, st.st_size - chunk))
            h.update(fh.read(chunk))
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "edge_sha256": h.hexdigest()}


def _checkpoint_content_key(
    *,
    slot_rehearsal: PreparedSlotRehearsal,
    bundle_path: Path,
    install_slot_b: bool,
    seed_set_asides: bool,
    continuity_tag: str | None,
    hook_bytes: bytes,
) -> str:
    """Compute content key so stale checkpoints are never reused across rebuilt images (M1)."""
    payload = {
        "arch": slot_rehearsal.arch,
        "platform": slot_rehearsal.platform,
        "machine_id": slot_rehearsal.machine_id,
        "hostname": slot_rehearsal.hostname,
        "image_a_root_sha256": slot_rehearsal.image_a.root_sha256,
        "image_b_same_root_sha256": slot_rehearsal.image_b_same.root_sha256,
        "image_b_schema_root_sha256": slot_rehearsal.image_b_schema.root_sha256,
        "base_disk": _file_fingerprint(slot_rehearsal.base_disk),
        "bundle": _file_fingerprint(bundle_path),
        "install_slot_b": install_slot_b,
        "seed_set_asides": seed_set_asides,
        "continuity_tag": continuity_tag,
        "hook_sha256": hashlib.sha256(hook_bytes).hexdigest(),
        "standin_models_seeded": True,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _ensure_shared_slot_checkpoint(
    *,
    slot_rehearsal: PreparedSlotRehearsal,
    tmp_path_factory: pytest.TempPathFactory,
    name: str,
    bundle_path: Path,
    install_slot_b: bool,
    seed_set_asides: bool,
    continuity_tag: str | None,
) -> Path:
    """Build one read-only raw checkpoint disk once per pytest session across xdist workers (H1/M1).

    Under pytest-xdist (``PYTEST_XDIST_WORKER`` set), ``getbasetemp()`` is
    ``<run-basetemp>/popen-gwN``, so ``getbasetemp().parent`` is shared across sibling workers of
    this run only. Without xdist, ``getbasetemp().parent`` is the persistent ``pytest-of-<user>``
    directory, so checkpoints stay inside ``getbasetemp()`` itself and never leak across runs.
    """
    basetemp = tmp_path_factory.getbasetemp()
    root_parent = basetemp.parent if os.environ.get("PYTEST_XDIST_WORKER") else basetemp
    root = root_parent / "slot-faults-checkpoints"
    root.mkdir(parents=True, exist_ok=True)
    disk_path = root / f"{name}.raw"
    ready_marker = root / f"{name}.ready"
    lock_path = root / f"{name}.lock"

    hook_bytes = render_slot_kill_hook_script().encode()
    content_key = _checkpoint_content_key(
        slot_rehearsal=slot_rehearsal,
        bundle_path=bundle_path,
        install_slot_b=install_slot_b,
        seed_set_asides=seed_set_asides,
        continuity_tag=continuity_tag,
        hook_bytes=hook_bytes,
    )

    with lock_path.open("w", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        if ready_marker.is_file() and disk_path.is_file():
            try:
                marker_doc = json.loads(ready_marker.read_text(encoding="utf-8"))
            except OSError, json.JSONDecodeError:
                marker_doc = {}
            if isinstance(marker_doc, dict) and marker_doc.get("content_key") == content_key:
                return disk_path

        work_disk = root / f".{name}.building.raw"
        create_case_disk(slot_rehearsal.base_disk, work_disk, writable_raw=True)
        inject_root_files(
            work_disk,
            "root-a",
            files={_SHARED_CHECKPOINT_KILL_HOOK_PATH: hook_bytes},
            modes={_SHARED_CHECKPOINT_KILL_HOOK_PATH: 0o755},
        )
        vm = SlotRehearsalVm(
            work_disk,
            work_dir=root / f"vm-build-{name}",
            ssh_key=slot_rehearsal.ssh_private_key,
            arch=slot_rehearsal.arch,
            platform=slot_rehearsal.platform,
            case_name=f"ckpt-{name}",
            disk_cache="unsafe",
        )
        try:
            vm.start(boot_timeout=180.0, wait_systemd=True)
            vm.wait_for_recorder_segment_after_boot(timeout=120.0)
            if continuity_tag is not None:
                vm.exec(
                    [
                        "runuser",
                        "-u",
                        "silvasonic",
                        "--",
                        "python3",
                        "-I",
                        "-B",
                        "-c",
                        (
                            "import json, sqlite3\n"
                            "con = sqlite3.connect('/var/lib/silvasonic/database/silvasonic.db')\n"
                            'con.execute("INSERT OR REPLACE INTO settings (section, value) '
                            "VALUES ('ab3c_continuity_marker', ?)\", "
                            f"(json.dumps({{'tag': {continuity_tag!r}}}),))\n"
                            "con.commit()\n"
                            "con.execute('PRAGMA wal_checkpoint(TRUNCATE)')\n"
                            "con.close()\n"
                        ),
                    ],
                    check=True,
                )
            if seed_set_asides:
                vm.exec(
                    [
                        "sh",
                        "-eu",
                        "-c",
                        f"for ts in {' '.join(_SHARED_CHECKPOINT_SET_ASIDES)}; do "
                        "cp /var/lib/silvasonic/database/silvasonic.db "
                        "/var/lib/silvasonic/database/silvasonic.db.rollback-$ts; "
                        "chown 450:450 /var/lib/silvasonic/database/silvasonic.db.rollback-$ts; "
                        "done",
                    ],
                    check=True,
                )
            # Seed offline stand-in models declared by the release manifest when absent on /data
            # (covers existing base disks built before build_data_partition_image seeded them).
            standin_models = standin_models_files()
            if standin_models:
                seed_models_py = (
                    "import hashlib, json, os\n"
                    "from pathlib import Path\n"
                    f"standin = {standin_models!r}\n"
                    "mf = Path('/opt/silvasonic/current/manifest.json')\n"
                    "if mf.is_file():\n"
                    "    doc = json.loads(mf.read_text(encoding='utf-8'))\n"
                    "    root = Path('/var/lib/silvasonic/models')\n"
                    "    root.mkdir(parents=True, exist_ok=True)\n"
                    "    os.chown(root, 450, 450)\n"
                    "    for m in doc.get('models') or []:\n"
                    "        rel = str(m.get('path') or '').lstrip('/')\n"
                    "        exp = m.get('sha256')\n"
                    "        raw = standin.get(rel)\n"
                    "        if raw is not None and hashlib.sha256(raw).hexdigest() == exp:\n"
                    "            dst = root / rel\n"
                    "            cur = hashlib.sha256(dst.read_bytes()).hexdigest() "
                    "if dst.is_file() else None\n"
                    "            if cur != exp:\n"
                    "                dst.parent.mkdir(parents=True, exist_ok=True)\n"
                    "                dst.write_bytes(raw)\n"
                    "                os.chown(dst.parent, 450, 450)\n"
                    "                os.chown(dst, 450, 450)\n"
                    "                os.chmod(dst, 0o644)\n"
                )
                vm.exec(["python3", "-I", "-B", "-c", seed_models_py], check=True)
            vm.exec(["mkdir", "-p", "/data/update/bundles"], check=True)
            vm.vm.copy_in(bundle_path, "/data/update/bundles/update.slot", durable=True)
            if install_slot_b:
                vm.slot_cmd(
                    "install", "/data/update/bundles/update.slot", timeout=600.0, check=True
                )
            vm.exec(["sync"], check=True)
            vm.shutdown(timeout=60.0)
        finally:
            vm.close()

        # Keep root-b untouched after install Step 4 so its post-install hash stays stable.
        work_disk.replace(disk_path)
        ready_marker.write_text(
            json.dumps({"disk": str(disk_path), "content_key": content_key}) + "\n",
            encoding="utf-8",
        )
        return disk_path


@pytest.fixture(scope="session")
def slot_a_staged_checkpoint(
    slot_rehearsal: PreparedSlotRehearsal,
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    """Shared raw disk with ``bundle_b_same`` staged on ``/data`` and kill-hook script in A."""
    return _ensure_shared_slot_checkpoint(
        slot_rehearsal=slot_rehearsal,
        tmp_path_factory=tmp_path_factory,
        name="slot-a-staged",
        bundle_path=slot_rehearsal.bundle_b_same,
        install_slot_b=False,
        seed_set_asides=False,
        continuity_tag=None,
    )


@pytest.fixture(scope="session")
def slot_b_same_checkpoint(
    slot_rehearsal: PreparedSlotRehearsal,
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    """Shared raw disk with ``bundle_b_same`` installed in slot B and older set-asides seeded."""
    return _ensure_shared_slot_checkpoint(
        slot_rehearsal=slot_rehearsal,
        tmp_path_factory=tmp_path_factory,
        name="slot-b-same",
        bundle_path=slot_rehearsal.bundle_b_same,
        install_slot_b=True,
        seed_set_asides=True,
        continuity_tag=None,
    )


@pytest.fixture(scope="session")
def slot_b_schema_checkpoint(
    slot_rehearsal: PreparedSlotRehearsal,
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    """Shared raw disk with ``bundle_b_schema`` installed in slot B and continuity marker seeded."""
    return _ensure_shared_slot_checkpoint(
        slot_rehearsal=slot_rehearsal,
        tmp_path_factory=tmp_path_factory,
        name="slot-b-schema",
        bundle_path=slot_rehearsal.bundle_b_schema,
        install_slot_b=True,
        seed_set_asides=False,
        continuity_tag="case5",
    )
