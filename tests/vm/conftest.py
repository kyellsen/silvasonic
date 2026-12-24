"""Pytest fixtures for the station VM suite (``tests/vm/``, ``@pytest.mark.vm``)."""

from __future__ import annotations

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
    find_prepared_slot_rehearsal,
    find_prepared_vm_artifacts,
    find_vm_bundles,
    qemu_binary_for_arch,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _host_vm_tools_available(arch: str) -> tuple[bool, str]:
    emulator = qemu_binary_for_arch(arch)
    missing = [tool for tool in (emulator, "qemu-img", "ssh", "scp") if shutil.which(tool) is None]
    if missing:
        return False, f"required QEMU/SSH host tools missing from PATH: {', '.join(missing)}"
    return True, emulator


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
