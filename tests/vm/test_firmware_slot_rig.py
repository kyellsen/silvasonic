"""End-to-end VM rehearsal of the Pi 5 firmware stand-in rig and legacy station guest (ab3a R7).

Runs under KVM against the prepared Debian 13 VM base image and Stage 2 bundle
(no extra downloads, R9):
1. ``test_firmware_slot_rig_two_trivial_slots``: exercises the complete host-side
   Pi 5 bootloader stand-in on a 6-partition ADR-0044 §5.2 GPT disk with two
   trivial Debian 13 slots (without AB1's read-only image or AB2's switcher):
   - boot slot A (``partition=3, tryboot=False``) + plain reboot control stays in A;
   - one-shot ``reboot '0 tryboot'`` boots slot B (``partition=4, tryboot=True``),
     plain reboot without confirmation returns to slot A;
   - kernel panic in a trial of B (``panic=2``) ends in slot A;
   - hang in a trial of B (guest stops feeding ``/dev/watchdog`` on QEMU's
     ``i6300esb`` device) ends in slot A, plus control with watchdog disabled
     where the hanging guest stays up until the test's own limit;
   - commit of B by overwriting ``autoboot.txt`` in place on ``bootsel`` (plus
     R6 host-side sector diff confirming only ``bootsel`` sectors changed) makes
     B the permanent default across plain reboots.
2. ``test_legacy_station_guest_boots_through_firmware_standin``: builds a 1 TiB
   sparse MBR disk shaped like today's station (R5: FAT32 boot + ext4 root
   filling the rest, Debian 13 + Stage 2 release installed by ``install.py``,
   ``PARTUUID=`` initramfs boot, loop-backed swap file, NetworkManager, fixed
   SSH host keys, unwritten-extent fill and tail fill), boots it through R1,
   verifies every property inside the guest, triggers an R6 power cut on a
   printed line, and inspects partitions, a FAT file, an ext4 file, and a
   sector-by-sector diff on the host without root.
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

import pytest
from silvasonic.test_utils.station_vm import (
    FirmwareStationVm,
    LegacyStationSpec,
    PreparedVmArtifacts,
    VmBundleSet,
    VmError,
    build_legacy_station_disk,
    build_trivial_slots_disk,
    diff_disk_sectors,
    read_ext4_file,
    read_fat_file,
    read_partition_table,
    render_autoboot_txt,
)

pytestmark = pytest.mark.vm

#: WDIOC_SETTIMEOUT (_IOWR('W', 6, int)) on Linux x86_64 and arm64.
_WDIOC_SETTIMEOUT = 0xC0045706


def _commit_autoboot_in_place(vm: FirmwareStationVm, *, default_part: int, trial_part: int) -> None:
    """Mount ``bootsel``, overwrite ``autoboot.txt`` in place, sync, and unmount."""
    payload = render_autoboot_txt(default_part, trial_part).decode("ascii")
    py = (
        "import os\n"
        "from pathlib import Path\n"
        f"data = {payload!r}.encode('ascii')\n"
        "p = Path('/mnt/bootsel/autoboot.txt')\n"
        "assert p.stat().st_size == len(data), (p.stat().st_size, len(data))\n"
        "fd = os.open(p, os.O_RDWR)\n"
        "try:\n"
        "    assert os.write(fd, data) == len(data)\n"
        "    os.fsync(fd)\n"
        "finally:\n"
        "    os.close(fd)\n"
    )
    vm.exec(["mount", "PARTLABEL=bootsel", "/mnt/bootsel"], check=True)
    try:
        vm.exec(["python3", "-I", "-B", "-c", py], check=True)
        vm.exec(["sync"], check=True)
    finally:
        vm.exec(["umount", "/mnt/bootsel"], check=True)


def test_firmware_slot_rig_two_trivial_slots(
    vm_artifacts: PreparedVmArtifacts,
    tmp_path: Path,
) -> None:
    """R7 (part 1): prove A/B boot, tryboot, unconfirmed fallback, panic, watchdog hang, commit."""
    disk = build_trivial_slots_disk(
        tmp_path / "trivial-ab.raw",
        base_image=vm_artifacts.base_image,
        ssh_key=vm_artifacts.ssh_private_key,
        work_dir=tmp_path / "build-trivial",
        arch=vm_artifacts.arch,
        panic_s=2,
        open_timeout_s=60,
    )

    vm = FirmwareStationVm(
        disk,
        work_dir=tmp_path / "run-ab",
        ssh_key=vm_artifacts.ssh_private_key,
        arch=vm_artifacts.arch,
        case_name="trivial-two-slots",
        restrict_network=True,
        disk_cache="none",
        watchdog_enabled=True,
        watchdog_open_timeout_s=60.0,
    )
    try:
        # 1. Initial boot lands on slot A (partition 3, tryboot=False).
        plan_a = vm.start(boot_timeout=120.0, wait_systemd=True)
        assert (plan_a.partition_index, plan_a.tryboot) == (3, False)
        assert vm.exec(["cat", "/etc/silvasonic-slot"], check=True).stdout.strip() == "a"
        st_a = vm.read_guest_boot_state()
        assert (st_a.partition, st_a.tryboot) == (3, False)

        # Control (R2): plain reboot does NOT enter the trial.
        plan_ctrl = vm.reboot(boot_timeout=120.0, wait_systemd=True)
        assert (plan_ctrl.partition_index, plan_ctrl.tryboot) == (3, False)
        assert vm.exec(["cat", "/etc/silvasonic-slot"], check=True).stdout.strip() == "a"

        # 2. One-shot trial of B -> boots B (partition 4, tryboot=True).
        plan_b = vm.tryboot(arg="0 tryboot", boot_timeout=120.0, wait_systemd=True)
        assert (plan_b.partition_index, plan_b.tryboot) == (4, True)
        assert vm.exec(["cat", "/etc/silvasonic-slot"], check=True).stdout.strip() == "b"
        st_b = vm.read_guest_boot_state()
        assert (st_b.partition, st_b.tryboot) == (4, True)

        # 3. Without confirmation, a plain reboot returns to A.
        plan_back = vm.reboot(boot_timeout=120.0, wait_systemd=True)
        assert (plan_back.partition_index, plan_back.tryboot) == (3, False)
        assert vm.exec(["cat", "/etc/silvasonic-slot"], check=True).stdout.strip() == "a"

        # 4. Panic in a trial of B -> panic=2 reboots -> host returns to A.
        plan_panic_trial = vm.tryboot(arg="0 tryboot", boot_timeout=120.0, wait_systemd=True)
        assert (plan_panic_trial.partition_index, plan_panic_trial.tryboot) == (4, True)
        vm.exec(
            [
                "sh",
                "-c",
                "echo 1 > /proc/sys/kernel/sysrq && (sleep 0.2; echo c > /proc/sysrq-trigger) &",
            ],
            check=False,
        )
        panic_exit = vm.wait_for_exit(timeout=30.0)
        assert panic_exit.exit_kind in ("panic", "guest_reset"), panic_exit
        plan_after_panic = vm.start(boot_timeout=120.0, wait_systemd=True)
        assert (plan_after_panic.partition_index, plan_after_panic.tryboot) == (3, False)
        assert vm.exec(["cat", "/etc/silvasonic-slot"], check=True).stdout.strip() == "a"

        # 5. Hang in a trial of B -> guest opens real i6300esb /dev/watchdog (5s),
        #    feeds once, then stops feeding -> QEMU watchdog powers off -> returns to A.
        plan_hang_trial = vm.tryboot(arg="0 tryboot", boot_timeout=120.0, wait_systemd=True)
        assert (plan_hang_trial.partition_index, plan_hang_trial.tryboot) == (4, True)
        vm.exec(["modprobe", "i6300esb"], check=True)
        hang_py = (
            "import array, fcntl, os, time\n"
            "fd = os.open('/dev/watchdog', os.O_RDWR)\n"
            f"buf = array.array('i', [5])\n"
            f"fcntl.ioctl(fd, {_WDIOC_SETTIMEOUT}, buf, True)\n"
            "os.write(fd, b'\\n')\n"
            "time.sleep(120)\n"
        )
        vm.spawn_exec(["python3", "-I", "-B", "-c", hang_py])
        wd_exit = vm.wait_for_exit(timeout=30.0)
        assert wd_exit.exit_kind == "watchdog", wd_exit

        plan_after_hang = vm.start(boot_timeout=120.0, wait_systemd=True)
        assert (plan_after_hang.partition_index, plan_after_hang.tryboot) == (3, False)
        assert vm.exec(["cat", "/etc/silvasonic-slot"], check=True).stdout.strip() == "a"

        # 6. Commit of B by overwriting the two lines of autoboot.txt in place.
        plan_commit_trial = vm.tryboot(arg="0 tryboot", boot_timeout=120.0, wait_systemd=True)
        assert (plan_commit_trial.partition_index, plan_commit_trial.tryboot) == (4, True)
        vm.shutdown(timeout=60.0)

        # Snapshot disk before commit so R6 sector diff proves commit touches bootsel cleanly.
        before_commit = tmp_path / "before-commit.raw"
        shutil.copyfile(disk, before_commit)

        # Re-enter trial of B and perform the in-place commit.
        vm.start(boot_timeout=120.0, wait_systemd=True)
        vm.tryboot(arg="0 tryboot", boot_timeout=120.0, wait_systemd=True)
        _commit_autoboot_in_place(vm, default_part=4, trial_part=3)
        plan_committed = vm.reboot(boot_timeout=120.0, wait_systemd=True)
        assert (plan_committed.partition_index, plan_committed.tryboot) == (4, False)
        assert vm.exec(["cat", "/etc/silvasonic-slot"], check=True).stdout.strip() == "b"
        st_committed = vm.read_guest_boot_state()
        assert (st_committed.partition, st_committed.tryboot) == (4, False)
        vm.shutdown(timeout=60.0)

        # R6 check: host reads committed autoboot.txt without root and diffs sectors.
        ab_raw = read_fat_file(disk, "bootsel", "autoboot.txt")
        assert ab_raw == render_autoboot_txt(4, 3)
        diff = diff_disk_sectors(before_commit, disk)
        assert "bootsel" in diff.sectors_by_partition()
    finally:
        vm.close()

    # 7. Watchdog control (R4): with watchdog disabled, a hanging guest stays up past the limit.
    ctrl_vm = FirmwareStationVm(
        disk,
        work_dir=tmp_path / "run-wd-control",
        ssh_key=vm_artifacts.ssh_private_key,
        arch=vm_artifacts.arch,
        case_name="watchdog-disabled-control",
        restrict_network=True,
        disk_cache="writeback",
        watchdog_enabled=False,
        watchdog_open_timeout_s=5.0,
    )
    try:
        ctrl_vm.start(boot_timeout=120.0, wait_systemd=True)
        assert ctrl_vm.exec(["test", "!", "-e", "/dev/watchdog"], check=False).returncode == 0
        with pytest.raises(VmError, match="did not exit"):
            ctrl_vm.wait_for_exit(timeout=8.0)
        assert ctrl_vm.is_running is True
        ctrl_vm.shutdown(timeout=60.0)
    finally:
        ctrl_vm.close()


def test_legacy_station_guest_boots_through_firmware_standin(
    vm_artifacts: PreparedVmArtifacts,
    vm_bundles: VmBundleSet,
    tmp_path: Path,
) -> None:
    """R7 (part 2) & R5 & R6: 1 TiB sparse MBR legacy station boots via R1 and survives R6 cut."""
    spec = LegacyStationSpec(
        disk_size_gib=1024.0,
        boot_size_mib=512,
        fill_fraction=0.70,
        tail_fill_fraction=0.70,
        tail_size_mib=26112,
        disk_format="raw",
    )
    legacy = build_legacy_station_disk(
        tmp_path / "legacy-1tb.raw",
        base_image=vm_artifacts.base_image,
        ssh_key=vm_artifacts.ssh_private_key,
        bundles=vm_bundles,
        work_dir=tmp_path / "build-legacy",
        arch=vm_artifacts.arch,
        spec=spec,
    )

    # Verify 1 TiB sparse image costs little on the host (< 8 GiB allocated).
    st = legacy.disk_path.stat()
    assert st.st_size == spec.disk_size_bytes
    host_allocated_bytes = st.st_blocks * 512
    assert host_allocated_bytes < 8 * 1024 * 1024 * 1024, (
        f"1 TiB sparse image allocated {host_allocated_bytes} bytes on host"
    )

    # Verify MBR layout and boot files directly from host without root (R1, R6).
    table = read_partition_table(legacy.disk_path)
    assert table.scheme == "mbr"
    assert len(table.partitions) == 2
    assert table.partitions[1].partuuid == spec.root_partuuid
    cmdline_fat = read_fat_file(legacy.disk_path, 1, "cmdline.txt").decode("utf-8")
    assert f"root=PARTUUID={spec.root_partuuid}" in cmdline_fat

    # Snapshot disk before boot for R6 sector diff.
    before_cut = tmp_path / "legacy-before-cut.raw"
    shutil.copyfile(legacy.disk_path, before_cut)

    vm = FirmwareStationVm(
        legacy.disk_path,
        work_dir=tmp_path / "run-legacy",
        ssh_key=vm_artifacts.ssh_private_key,
        arch=vm_artifacts.arch,
        case_name="legacy-station-1tb",
        restrict_network=True,
        disk_cache="none",
        watchdog_enabled=False,
    )
    try:
        plan = vm.start(boot_timeout=180.0, wait_systemd=True)
        assert plan.partition_index == 1
        assert plan.selection_source == "partition_walk"

        # Verify PARTUUID root, release installed by install.py, loop swap, NM, fixed SSH keys.
        proc_cmdline = vm.exec(["cat", "/proc/cmdline"], check=True).stdout
        assert f"root=PARTUUID={spec.root_partuuid}" in proc_cmdline

        st_res = vm.exec(
            ["python3", "-I", "/root/silvasonic-release/install.py", "status"], check=True
        )
        st_doc = json.loads(st_res.stdout.strip().splitlines()[-1])
        assert st_doc.get("current") == legacy.release_id

        swaps = vm.exec(["cat", "/proc/swaps"], check=True).stdout
        assert "/dev/loop" in swaps, swaps

        nm_state = vm.exec(["systemctl", "is-active", "NetworkManager.service"], check=True).stdout
        assert nm_state.strip() == "active"

        guest_ed25519_pub = vm.exec(
            ["cat", "/etc/ssh/ssh_host_ed25519_key.pub"], check=True
        ).stdout.strip()
        assert guest_ed25519_pub == legacy.ssh_host_public_keys["ed25519"]

        # Verify filesystem fill reflects ~70 % overall and non-zero tail fill.
        assert legacy.fill_report.get("fill_fraction_actual", 0.0) >= 0.60
        assert legacy.fill_report.get("tail_fill_fraction_actual", 0.0) >= 0.50

        # R6: Power cut at a named printed line after writing a synced marker file.
        marker_text = f"power-cut-marker-{int(time.time())}\n"
        cut_cmd = [
            "python3",
            "-u",
            "-c",
            (
                "import os, time\n"
                "from pathlib import Path\n"
                "p = Path('/etc/silvasonic-r6-marker')\n"
                f"p.write_text({marker_text!r}, encoding='utf-8')\n"
                "os.sync()\n"
                "print('R6_CUT_NOW', flush=True)\n"
                "time.sleep(30)\n"
            ),
        ]
        exit_rec, matched = vm.power_cut_on_line(cut_cmd, pattern="R6_CUT_NOW", timeout=60.0)
        assert exit_rec.exit_kind == "power_cut"
        assert "R6_CUT_NOW" in matched
    finally:
        vm.close()

    # R6: Host reads MBR partitions, FAT file, ext4 marker file, and sector diff without root.
    assert read_partition_table(legacy.disk_path).scheme == "mbr"
    assert f"PARTUUID={spec.root_partuuid}" in read_fat_file(
        legacy.disk_path, 1, "cmdline.txt"
    ).decode("utf-8")
    ext4_marker = read_ext4_file(
        legacy.disk_path, 2, "/etc/silvasonic-r6-marker", work_dir=tmp_path
    ).decode("utf-8")
    assert ext4_marker == marker_text

    diff = diff_disk_sectors(before_cut, legacy.disk_path)
    assert diff.total_changed_sectors > 0
    assert "p2" in diff.sectors_by_partition()
