"""End-to-end KVM VM rehearsal of A/B conversion Steps 6 to 11 (R12, R14, R15).

Requires:
- Prepared Debian 13 VM base image + Stage 2 bundle (``just vm-prepare`` / ``vm_artifacts``).
- A signed A/B slot bundle and keyring specified via ``SILVASONIC_VM_SLOT_BUNDLE`` and
  ``SILVASONIC_VM_SLOT_KEYRING`` (built by ``deploy/image/`` for the host architecture).
- Optionally ``SILVASONIC_VM_POST_STEP5_DISK`` pointing to a pre-built post-Step-5 raw disk
  snapshot so Steps 6 to 11 can run directly without repeating Steps 0 to 5.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from silvasonic.test_utils.station_vm import (
    VM_SLOT_BUNDLE_ENV,
    VM_SLOT_KEYRING_ENV,
    FirmwareStationVm,
    LegacyStationSpec,
    PreparedVmArtifacts,
    RehearsalContext,
    VmBundleSet,
    assert_operator_session_and_sudo,
    assert_recorder_finished_flac,
    build_legacy_station_disk,
    copy_sparse_file,
    install_virtual_usb_mic,
    list_rehearsal_steps_6_to_11,
    list_rehearsal_steps_6_to_12,
    stage_convert_and_bundle_in_guest,
)

pytestmark = pytest.mark.vm

REPO_ROOT = Path(__file__).resolve().parents[2]
POST_STEP5_DISK_ENV = "SILVASONIC_VM_POST_STEP5_DISK"


def _require_slot_bundle_and_keyring() -> tuple[Path, Path]:
    bundle_raw = os.environ.get(VM_SLOT_BUNDLE_ENV, "").strip()
    keyring_raw = os.environ.get(VM_SLOT_KEYRING_ENV, "").strip()
    if not bundle_raw or not keyring_raw:
        pytest.fail(
            f"Set {VM_SLOT_BUNDLE_ENV} and {VM_SLOT_KEYRING_ENV} to a signed A/B slot bundle "
            "and PEM keyring before running tests/vm/test_convert_steps_6_to_11.py"
        )
    bundle = Path(bundle_raw)
    keyring = Path(keyring_raw)
    if not bundle.is_file() or not keyring.is_file():
        pytest.fail(f"Slot bundle ({bundle}) or keyring ({keyring}) does not exist")
    return bundle, keyring


def test_convert_steps_6_to_11_with_virtual_usb_mic_and_station_login(
    vm_artifacts: PreparedVmArtifacts,
    vm_bundles: VmBundleSet,
    tmp_path: Path,
) -> None:
    """R12, R14, R15: Rehearse Steps 6..11 against the real image, real switcher, and USB mic."""
    bundle, keyring = _require_slot_bundle_and_keyring()

    post_step5_env = os.environ.get(POST_STEP5_DISK_ENV, "").strip()
    disk_path = tmp_path / "station-ab4b.raw"
    if post_step5_env:
        copy_sparse_file(Path(post_step5_env), disk_path)
    else:
        # Build legacy station disk with real recordings filler (R15) ready for conversion.
        spec = LegacyStationSpec(
            disk_size_gib=64.0,
            boot_size_mib=512,
            fill_fraction=0.10,
            tail_fill_fraction=0.02,
            fill_as_recordings=True,
            tail_size_mib=2048,
            disk_format="raw",
        )
        build_legacy_station_disk(
            disk_path,
            base_image=vm_artifacts.base_image,
            ssh_key=vm_artifacts.ssh_private_key,
            bundles=vm_bundles,
            work_dir=tmp_path / "build-legacy",
            arch=vm_artifacts.arch,
            spec=spec,
        )

    vm = FirmwareStationVm(
        disk_path,
        work_dir=tmp_path / "run-ab4b",
        ssh_key=vm_artifacts.ssh_private_key,
        arch=vm_artifacts.arch,
        case_name="convert-steps-6-to-11",
        ram_mb=4096,
        restrict_network=True,
        disk_cache="none",
        watchdog_enabled=True,
    )
    try:
        vm.start(boot_timeout=240.0, wait_systemd=True)
        install_virtual_usb_mic(vm, repo_root=REPO_ROOT)
        assert_operator_session_and_sudo(
            vm, user="silvasonic", expected_uid=450, ssh_key=vm_artifacts.ssh_private_key
        )
        assert_recorder_finished_flac(vm, expected_uid=450, expected_gid=450, wait_timeout_s=30.0)

        ctx = RehearsalContext(
            vm=vm,
            ssh_key=vm_artifacts.ssh_private_key,
            repo_root=REPO_ROOT,
            slot_bundle=bundle,
            slot_keyring=keyring,
            work_dir=tmp_path,
            disk_path=disk_path,
            platform=vm_artifacts.arch,
        )
        # LF1: stage the current conversion tool & bundle once BEFORE the first seeded fault.
        stage_convert_and_bundle_in_guest(ctx)
        _ = list_rehearsal_steps_6_to_11
        for spec in list_rehearsal_steps_6_to_12():
            fault_res = spec.run_fault(ctx)
            assert fault_res.passed is True, (
                f"Step {spec.step} seeded fault {spec.fault_name} not caught: {fault_res}"
            )
            step_res = spec.run(ctx)
            assert step_res.passed is True, f"Step {spec.step} rehearsal failed: {step_res}"
    finally:
        vm.close()
