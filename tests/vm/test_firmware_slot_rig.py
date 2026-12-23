"""End-to-end VM rehearsal of the Pi 5 firmware stand-in rig and legacy station guest (ab3a R7).

Runs under KVM against the prepared Debian 13 VM base image and Stage 2 bundle
(no extra downloads, R9):
1. ``test_firmware_slot_rig_two_trivial_slots``: exercises the complete host-side
   Pi 5 bootloader stand-in on a 6-partition ADR-0044 §5.2 GPT disk with two
   trivial Debian 13 slots (without AB1's read-only image or AB2's switcher):
   - boot slot A (``partition=3, tryboot=False``) + H1 check that systemd opens
     ``/dev/watchdog`` so the healthy guest outlives ``watchdog_open_timeout_s``;
   - plain reboot control stays in slot A (R2);
   - one-shot ``reboot '0 tryboot'`` boots slot B (``partition=4, tryboot=True``),
     plain reboot without confirmation returns to slot A;
   - kernel panic in a trial of B (``panic=2``, with ``-action panic=none`` so
     ``pvpanic`` never terminates QEMU) ends via ``guest_reset`` in slot A, plus
     a ``panic=0`` control that must NOT reset within the case's limit (M1);
   - hang in a trial of B (guest opens ``/dev/watchdog`` on QEMU's ``i6300esb``,
     sets 5 s timeout, feeds once, and stops feeding) ends with ``watchdog`` in
     slot A, plus a watchdog-disabled control that repeats the same hang script
     and stays up past 2x the watchdog timeout (M2);
   - commit of B by overwriting ``autoboot.txt`` in place on ``bootsel`` makes B
     the permanent default across plain reboots, with R6 sparse snapshot diff
     confirming ``bootsel`` changed by 1..4 sectors while ``boot-a``/``boot-b``
     remained untouched (L4).
2. ``test_legacy_station_guest_boots_through_firmware_standin``: builds a 1 TiB
   sparse MBR disk shaped like today's station (R5: FAT32 boot + ext4 root
   filling the rest, Debian 13 + Stage 2 release installed by ``install.py``,
   ``PARTUUID=`` initramfs boot, loop-backed swap file, NetworkManager, fixed
   SSH host keys, unwritten-extent fill and tail fill), boots it through R1,
   verifies every property inside the guest, triggers an R6 power cut on a
   printed line, and inspects partitions, a FAT file, an ext4 file, and a
   sparse-copied sector-by-sector diff on the host without root (M3).
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from silvasonic.test_utils.station_box.box import parse_json_stdout, reap_process
from silvasonic.test_utils.station_vm import (
    FirmwareStationVm,
    LegacyStationSpec,
    PreparedVmArtifacts,
    VmBundleSet,
    VmError,
    build_legacy_station_disk,
    build_trivial_slots_disk,
    copy_sparse_file,
    diff_disk_sectors,
    read_ext4_file,
    read_fat_file,
    read_partition_table,
    render_autoboot_txt,
)

pytestmark = pytest.mark.vm

#: WDIOC_SETTIMEOUT (_IOWR('W', 6, int)) on Linux x86_64 and arm64.
_WDIOC_SETTIMEOUT = 0xC0045706

#: Hang script run in both the positive R4 watchdog trial and the watchdog-disabled control (M2).
_HANG_WATCHDOG_PY = (
    "import array, fcntl, os, time\n"
    "if os.path.exists('/dev/watchdog'):\n"
    "    fd = os.open('/dev/watchdog', os.O_RDWR)\n"
    "    buf = array.array('i', [5])\n"
    f"    fcntl.ioctl(fd, {_WDIOC_SETTIMEOUT}, buf, True)\n"
    "    os.write(fd, b'\\n')\n"
    "time.sleep(120)\n"
)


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

    open_timeout_s = 12.0
    vm = FirmwareStationVm(
        disk,
        work_dir=tmp_path / "run-ab",
        ssh_key=vm_artifacts.ssh_private_key,
        arch=vm_artifacts.arch,
        case_name="trivial-two-slots",
        restrict_network=True,
        disk_cache="none",
        watchdog_enabled=True,
        watchdog_open_timeout_s=open_timeout_s,
    )
    try:
        # 1. Initial boot lands on slot A (partition 3, tryboot=False).
        boot_t0 = time.monotonic()
        plan_a = vm.start(boot_timeout=120.0, wait_systemd=True)
        assert (plan_a.partition_index, plan_a.tryboot) == (3, False)
        assert vm.exec(["cat", "/etc/silvasonic-slot"], check=True).stdout.strip() == "a"
        st_a = vm.read_guest_boot_state()
        assert (st_a.partition, st_a.tryboot) == (3, False)

        # H1 proof: systemd opened /dev/watchdog, disarming the host open-timeout monitor so a
        # healthy guest stays up past watchdog_open_timeout_s.
        wd_state = vm.exec(
            ["sh", "-c", "cat /sys/class/watchdog/watchdog*/state"], check=True
        ).stdout
        assert wd_state.splitlines() == ["active"], f"expected exactly one watchdog: {wd_state!r}"
        wait_past = (open_timeout_s + 2.0) - (time.monotonic() - boot_t0)
        if wait_past > 0:
            time.sleep(wait_past)
        assert vm.is_running is True
        vm.exec(["true"], check=True)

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

        # 4. Panic in a trial of B -> panic=2 reboots via guest_reset (-action panic=none) -> A.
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
        assert panic_exit.guest_reset is True, panic_exit
        plan_after_panic = vm.start(boot_timeout=120.0, wait_systemd=True)
        assert (plan_after_panic.partition_index, plan_after_panic.tryboot) == (3, False)
        assert vm.exec(["cat", "/etc/silvasonic-slot"], check=True).stdout.strip() == "a"

        # 5. Hang in a trial of B -> release systemd's handle, open real i6300esb /dev/watchdog
        #    with 5 s timeout, feed once, and stop feeding -> QEMU watchdog powers off -> A.
        plan_hang_trial = vm.tryboot(arg="0 tryboot", boot_timeout=120.0, wait_systemd=True)
        assert (plan_hang_trial.partition_index, plan_hang_trial.tryboot) == (4, True)
        vm.exec(
            [
                "busctl",
                "set-property",
                "org.freedesktop.systemd1",
                "/org/freedesktop/systemd1",
                "org.freedesktop.systemd1.Manager",
                "RuntimeWatchdogUSec",
                "t",
                "0",
            ],
            check=True,
        )
        vm.exec(["modprobe", "i6300esb"], check=True)
        vm.spawn_exec(["python3", "-I", "-B", "-c", _HANG_WATCHDOG_PY])
        wd_exit = vm.wait_for_exit(timeout=30.0)
        assert wd_exit.exit_kind == "watchdog", wd_exit

        plan_after_hang = vm.start(boot_timeout=120.0, wait_systemd=True)
        assert (plan_after_hang.partition_index, plan_after_hang.tryboot) == (3, False)
        assert vm.exec(["cat", "/etc/silvasonic-slot"], check=True).stdout.strip() == "a"

        # 5b. Review 3 M1: slot B with ssh.service masked STILL disarms open_timeout via the
        #     initramfs watchdog-watch unit (no SSH needed) and stays up past the limit.
        vm.exec(
            [
                "sh",
                "-eu",
                "-c",
                (
                    "mkdir -p /mnt/root-b && mount PARTLABEL=root-b /mnt/root-b && "
                    "ln -sf /dev/null /mnt/root-b/etc/systemd/system/ssh.service && "
                    "sync && umount /mnt/root-b"
                ),
            ],
            check=True,
        )
        plan_nossh = vm.tryboot(arg="0 tryboot", boot_timeout=120.0, wait_ssh=False)
        assert (plan_nossh.partition_index, plan_nossh.tryboot) == (4, True)
        with pytest.raises(VmError, match="did not exit"):
            vm.wait_for_exit(timeout=open_timeout_s + 4.0)
        assert vm.is_running is True
        assert vm.watchdog_armed is True
        assert vm.exec(["true"], timeout=3.0, check=False).returncode != 0
        vm.power_cut()

        # Return to slot A, unmask SSH on root-b, and disable root-b's watchdog config so the
        # M1 control proves a guest with no watchdog user IS killed at watchdog_open_timeout_s.
        plan_a_restore = vm.start(boot_timeout=120.0, wait_systemd=True)
        assert (plan_a_restore.partition_index, plan_a_restore.tryboot) == (3, False)
        vm.exec(
            [
                "sh",
                "-eu",
                "-c",
                (
                    "mkdir -p /mnt/root-b && mount PARTLABEL=root-b /mnt/root-b && "
                    "rm -f /mnt/root-b/etc/systemd/system/ssh.service && "
                    "mv /mnt/root-b/etc/systemd/system.conf.d/10-watchdog.conf "
                    "/mnt/root-b/etc/systemd/system.conf.d/10-watchdog.conf.disabled && "
                    "sync && umount /mnt/root-b"
                ),
            ],
            check=True,
        )
        plan_nowd_user = vm.tryboot(arg="0 tryboot", boot_timeout=120.0, wait_ssh=False)
        assert (plan_nowd_user.partition_index, plan_nowd_user.tryboot) == (4, True)
        open_to_exit = vm.wait_for_exit(timeout=open_timeout_s + 15.0)
        assert open_to_exit.exit_kind == "watchdog_open_timeout", open_to_exit

        # Back in slot A after watchdog_open_timeout fallback; restore root-b watchdog config.
        plan_a_after_open_to = vm.start(boot_timeout=120.0, wait_systemd=True)
        assert (plan_a_after_open_to.partition_index, plan_a_after_open_to.tryboot) == (3, False)
        vm.exec(
            [
                "sh",
                "-eu",
                "-c",
                (
                    "mkdir -p /mnt/root-b && mount PARTLABEL=root-b /mnt/root-b && "
                    "mv /mnt/root-b/etc/systemd/system.conf.d/10-watchdog.conf.disabled "
                    "/mnt/root-b/etc/systemd/system.conf.d/10-watchdog.conf && "
                    "sync && umount /mnt/root-b"
                ),
            ],
            check=True,
        )

        # 6. Commit of B by overwriting the two lines of autoboot.txt in place.
        vm.shutdown(timeout=60.0)
        before_commit = tmp_path / "before-commit.raw"
        copy_sparse_file(disk, before_commit)

        vm.start(boot_timeout=120.0, wait_systemd=True)
        vm.tryboot(arg="0 tryboot", boot_timeout=120.0, wait_systemd=True)
        _commit_autoboot_in_place(vm, default_part=4, trial_part=3)
        plan_committed = vm.reboot(boot_timeout=120.0, wait_systemd=True)
        assert (plan_committed.partition_index, plan_committed.tryboot) == (4, False)
        assert vm.exec(["cat", "/etc/silvasonic-slot"], check=True).stdout.strip() == "b"
        st_committed = vm.read_guest_boot_state()
        assert (st_committed.partition, st_committed.tryboot) == (4, False)
        vm.shutdown(timeout=60.0)

        # R6 & L4: host reads committed autoboot.txt without root; bootsel changed only a few
        # FAT sectors while boot-a and boot-b stayed completely untouched.
        ab_raw = read_fat_file(disk, "bootsel", "autoboot.txt")
        assert ab_raw == render_autoboot_txt(4, 3)
        diff = diff_disk_sectors(before_commit, disk)
        grouped = diff.sectors_by_partition()
        assert "bootsel" in grouped
        assert 1 <= len(grouped["bootsel"]) <= 4, grouped["bootsel"]
        assert "boot-a" not in grouped
        assert "boot-b" not in grouped
    finally:
        vm.close()

    # 7. Watchdog & panic=0 controls (M2, M1): with watchdog taken out, repeating the hang
    #    script stays up past 2x the 5 s hardware watchdog timeout; and a panic with panic=0
    #    does not reset the VM (proving pvpanic does not silently reboot without panic=).
    ctrl_vm = FirmwareStationVm(
        disk,
        work_dir=tmp_path / "run-wd-control",
        ssh_key=vm_artifacts.ssh_private_key,
        arch=vm_artifacts.arch,
        case_name="watchdog-and-panic0-controls",
        restrict_network=True,
        disk_cache="writeback",
        watchdog_enabled=False,
        watchdog_open_timeout_s=5.0,
    )
    try:
        ctrl_vm.start(boot_timeout=120.0, wait_systemd=True)
        assert ctrl_vm.exec(["test", "!", "-e", "/dev/watchdog"], check=False).returncode == 0
        hang_proc = ctrl_vm.spawn_exec(["python3", "-I", "-B", "-c", _HANG_WATCHDOG_PY])
        try:
            with pytest.raises(VmError, match="did not exit"):
                ctrl_vm.wait_for_exit(timeout=12.0)
            assert ctrl_vm.is_running is True
        finally:
            reap_process(hang_proc, timeout=2.0)

        # M1 control: panic=0 (set via kernel.panic=0) must NOT reboot on kernel panic.
        ctrl_vm.exec(["sysctl", "-w", "kernel.panic=0"], check=True)
        # Not `exec`: a guest that stays in its panic never closes the SSH session.
        panic_proc = ctrl_vm.spawn_exec(
            ["sh", "-c", "echo 1 > /proc/sys/kernel/sysrq; echo c > /proc/sysrq-trigger"]
        )
        try:
            ctrl_vm.wait_for_panic(timeout=10.0)
            with pytest.raises(VmError, match="did not exit"):
                ctrl_vm.wait_for_exit(timeout=6.0)
            assert ctrl_vm.is_running is True
        finally:
            reap_process(panic_proc, timeout=2.0)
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

    # Snapshot 1 TiB disk sparsely (M3: stays sparse on ext4 too) for R6 sector diff.
    before_cut = tmp_path / "legacy-before-cut.raw"
    copy_sparse_file(legacy.disk_path, before_cut)
    assert before_cut.stat().st_blocks * 512 < 8 * 1024 * 1024 * 1024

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
        st_doc = parse_json_stdout(st_res.stdout, context="install.py status")
        assert st_doc.get("current") == legacy.release_id

        swaps = vm.exec(["cat", "/proc/swaps"], check=True).stdout
        assert "/dev/loop" in swaps, swaps

        nm_state = vm.exec(["systemctl", "is-active", "NetworkManager.service"], check=True).stdout
        assert nm_state.strip() == "active"

        guest_ed25519_pub = vm.exec(
            ["cat", "/etc/ssh/ssh_host_ed25519_key.pub"], check=True
        ).stdout.strip()
        assert guest_ed25519_pub == legacy.ssh_host_public_keys["ed25519"]

        # Verify filesystem fill reflects ~70 % overall and non-zero true-tail fill (M2).
        assert legacy.fill_report.get("fill_fraction_actual", 0.0) >= 0.60
        assert legacy.fill_report.get("tail_fill_fraction_actual", 0.0) >= 0.50
        tail_size_bytes = spec.tail_size_mib * 1024 * 1024
        verify_tail_py = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, '/usr/local/lib/silvasonic-vm')\n"
            "import vm_extent_fill\n"
            "fill_dir = Path('/var/lib/silvasonic/vm-fill')\n"
            "part_size = vm_extent_fill.get_block_device_size_bytes(fill_dir)\n"
            f"tail_size = {tail_size_bytes}\n"
            "tail_start = part_size - tail_size\n"
            "tail_bytes = 0\n"
            "for p in sorted(fill_dir.glob('chunk-*.bin')):\n"
            "    _b, t = vm_extent_fill.classify_extents_body_tail(\n"
            "        vm_extent_fill.read_fiemap_extents(p), tail_start_bytes=tail_start\n"
            "    )\n"
            "    tail_bytes += t\n"
            "print(json.dumps({'part_size': part_size, 'tail_bytes': tail_bytes}))\n"
        )
        tail_check = parse_json_stdout(
            vm.exec(["python3", "-I", "-B", "-c", verify_tail_py], check=True).stdout,
            context="verify true-tail fiemap",
        )
        assert tail_check["part_size"] == legacy.fill_report["partition_size_bytes"]
        assert tail_check["part_size"] > legacy.fill_report["fs_total_bytes"]
        assert tail_check["tail_bytes"] / tail_size_bytes >= 0.50, tail_check

        # R6: Power cut on a named printed line after syncing the marker file (guest blocks
        # after printing so SIGKILL lands before any further guest work).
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
    assert f"root=PARTUUID={spec.root_partuuid}" in read_fat_file(
        legacy.disk_path, 1, "cmdline.txt"
    ).decode("utf-8")
    ext4_marker = read_ext4_file(
        legacy.disk_path, 2, "/etc/silvasonic-r6-marker", work_dir=tmp_path
    ).decode("utf-8")
    assert ext4_marker == marker_text

    diff = diff_disk_sectors(before_cut, legacy.disk_path)
    assert diff.total_changed_sectors > 0
    assert "p2" in diff.sectors_by_partition()
