"""Unit tests for FirmwareStationVm, QEMU watchdog, open_timeout, QMP monitor, and R6 power cuts.

Covers ab3a R4, R6, and R9:
- R4: QEMU ``i6300esb`` PCI watchdog + ``-action watchdog=poweroff`` when enabled,
  and control when ``watchdog_enabled=False`` (no watchdog device, no host timer,
  guest stays alive until the test's own limit); host-side ``watchdog.open_timeout``
  timer killing an un-armed guest and resetting the next boot to ``[all]``, plus
  disarming once ``watchdog_armed`` arrives.
- R6: ``power_cut_on_file`` and ``power_cut_on_line`` sending ``SIGKILL`` at the
  exact moment a guest program creates a trigger file or prints a matching line,
  and failing loudly when the program exits without triggering.
- R9: Unix socket paths (``qmp.sock`` and ``bootctl.sock``) staying <= 107 bytes
  even under a deeply nested ``work_dir``.
"""

from __future__ import annotations

import dataclasses
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.test_utils.station_vm.errors import VmError
from silvasonic.test_utils.station_vm.firmware import (
    BootloaderError,
    BootPlan,
    FirmwareBootClient,
)
from silvasonic.test_utils.station_vm.firmware_vm import (
    FirmwareStationVm,
    build_firmware_qemu_cmd,
    classify_qmp_exit,
    power_cut_on_file,
    power_cut_on_line,
    resolve_open_timeout_s,
)

pytestmark = pytest.mark.unit


class TestFirmwareQemuCommandAndQmpClassification:
    """R1, R4, R9: direct-kernel QEMU CLI, i6300esb watchdog + control, QMP exit mapping."""

    def test_build_firmware_qemu_cmd_amd64_with_and_without_watchdog(self, tmp_path: Path) -> None:
        disk = tmp_path / "disk.raw"
        disk.write_bytes(b"\x00" * 1024)
        kernel = tmp_path / "vmlinuz"
        initrd = tmp_path / "initrd.img"
        qmp = tmp_path / "qmp.sock"
        bootctl = tmp_path / "bootctl.sock"
        serial = tmp_path / "serial.log"

        cmd_wd = build_firmware_qemu_cmd(
            arch="amd64",
            disk_path=disk,
            disk_format="raw",
            kernel_path=kernel,
            initrd_path=initrd,
            cmdline="root=PARTLABEL=root-a ro panic=10",
            qmp_socket=qmp,
            bootctl_socket=bootctl,
            serial_log=serial,
            use_kvm=True,
            watchdog_enabled=True,
        )
        assert cmd_wd[0] == "qemu-system-x86_64"
        # Live run 1: `pc` (not `q35`, which adds a second iTCO watchdog).
        assert cmd_wd[cmd_wd.index("-machine") + 1] == "pc"
        assert "-kernel" in cmd_wd and cmd_wd[cmd_wd.index("-kernel") + 1] == str(kernel)
        assert "-initrd" in cmd_wd and cmd_wd[cmd_wd.index("-initrd") + 1] == str(initrd)
        assert "-append" in cmd_wd
        assert "-action" in cmd_wd and "reboot=shutdown" in cmd_wd
        assert "watchdog=poweroff" in cmd_wd
        # Exactly one watchdog device when enabled, none when disabled.
        assert cmd_wd.count("i6300esb") == 1
        assert "pvpanic-pci" in cmd_wd
        # Review 2 M1: pvpanic must report GUEST_PANICKED without ending QEMU so panic= is tested.
        assert "panic=none" in cmd_wd
        assert any("org.silvasonic.bootctl" in arg for arg in cmd_wd)
        assert any(f"path={bootctl}" in arg for arg in cmd_wd)
        assert any(f"file={disk},if=virtio,format=raw,cache=writeback" == arg for arg in cmd_wd)

        # Control (R4): watchdog_enabled=False omits i6300esb and watchdog action, still on `pc`.
        cmd_no_wd = build_firmware_qemu_cmd(
            arch="amd64",
            disk_path=disk,
            disk_format="qcow2",
            kernel_path=kernel,
            initrd_path=None,
            cmdline="root=PARTLABEL=root-a ro",
            qmp_socket=qmp,
            bootctl_socket=bootctl,
            serial_log=serial,
            use_kvm=False,
            watchdog_enabled=False,
            disk_cache="none",
        )
        assert cmd_no_wd[cmd_no_wd.index("-machine") + 1] == "pc"
        assert "i6300esb" not in cmd_no_wd
        assert "watchdog=poweroff" not in cmd_no_wd
        assert "-initrd" not in cmd_no_wd
        assert any(f"file={disk},if=virtio,format=qcow2,cache=none" == arg for arg in cmd_no_wd)

    def test_build_firmware_qemu_cmd_arm64_passes_patched_dtb(self, tmp_path: Path) -> None:
        disk = tmp_path / "disk.raw"
        disk.write_bytes(b"\x00" * 1024)
        dtb = tmp_path / "patched.dtb"
        cmd = build_firmware_qemu_cmd(
            arch="arm64",
            disk_path=disk,
            disk_format="raw",
            kernel_path=tmp_path / "Image",
            initrd_path=tmp_path / "initrd.img",
            cmdline="root=PARTLABEL=root-a ro",
            qmp_socket=tmp_path / "qmp.sock",
            bootctl_socket=tmp_path / "bootctl.sock",
            serial_log=tmp_path / "serial.log",
            use_kvm=False,
            dtb_path=dtb,
            watchdog_enabled=True,
        )
        assert cmd[0] == "qemu-system-aarch64"
        assert "-dtb" in cmd and cmd[cmd.index("-dtb") + 1] == str(dtb)
        assert "i6300esb" in cmd

    def test_classify_qmp_exit_handles_every_exit_cause(self) -> None:
        assert (
            classify_qmp_exit(
                [{"event": "SHUTDOWN", "data": {"guest": True, "reason": "guest-reset"}}],
                returncode=0,
                killed_by_host=False,
                open_timeout_fired=False,
            )
            == "guest_reset"
        )
        assert (
            classify_qmp_exit(
                [{"event": "SHUTDOWN", "data": {"guest": True, "reason": "guest-shutdown"}}],
                returncode=0,
                killed_by_host=False,
                open_timeout_fired=False,
            )
            == "guest_shutdown"
        )
        assert (
            classify_qmp_exit(
                [
                    {"event": "GUEST_PANICKED", "data": {"action": "pause"}},
                    {"event": "SHUTDOWN", "data": {"guest": True, "reason": "guest-reset"}},
                ],
                returncode=0,
                killed_by_host=False,
                open_timeout_fired=False,
            )
            == "panic"
        )
        assert (
            classify_qmp_exit(
                [
                    {"event": "WATCHDOG", "data": {"action": "poweroff"}},
                    {"event": "SHUTDOWN", "data": {"guest": False, "reason": "host-signal"}},
                ],
                returncode=0,
                killed_by_host=False,
                open_timeout_fired=False,
            )
            == "watchdog"
        )
        assert (
            classify_qmp_exit([], returncode=-9, killed_by_host=True, open_timeout_fired=False)
            == "power_cut"
        )
        assert (
            classify_qmp_exit([], returncode=-9, killed_by_host=False, open_timeout_fired=True)
            == "watchdog_open_timeout"
        )
        assert (
            classify_qmp_exit([], returncode=1, killed_by_host=False, open_timeout_fired=False)
            == "unexpected_exit"
        )

    def test_resolve_open_timeout_uses_kernel_watchdog_timeout_and_open_timeout(self) -> None:
        """Review 2 L2: host open-timeout honours both watchdog.open_timeout and kernel_watchdog."""
        base = BootPlan(
            partition_index=3,
            partition_label="boot-a",
            tryboot=False,
            selection_source="autoboot",
            kernel_name="vmlinuz",
            kernel_bytes=b"K",
            initramfs_name="initrd.img",
            initramfs_bytes=b"I",
            cmdline_name="cmdline-a.txt",
            cmdline="root=PARTLABEL=root-a",
            kernel_watchdog_timeout_s=15,
            watchdog_open_timeout_s=120,
            panic_timeout_s=10,
        )
        assert resolve_open_timeout_s(base, explicit_override=None) == 135.0
        assert resolve_open_timeout_s(base, explicit_override=30.0) == 30.0

        kernel_only = dataclasses.replace(
            base, watchdog_open_timeout_s=None, kernel_watchdog_timeout_s=15
        )
        assert resolve_open_timeout_s(kernel_only, explicit_override=None) == 15.0

        neither = dataclasses.replace(
            base, watchdog_open_timeout_s=None, kernel_watchdog_timeout_s=None
        )
        assert resolve_open_timeout_s(neither, explicit_override=None) is None

    def test_amd64_missing_initramfs_fails_loudly_instead_of_dropping_r3_files(
        self, tmp_path: Path
    ) -> None:
        """Review 2 L3: amd64 DT stand-in requires an initramfs; missing initrd must fail loudly."""
        disk = tmp_path / "disk.raw"
        disk.write_bytes(b"\x00" * 4096)
        vm = FirmwareStationVm(
            disk,
            work_dir=tmp_path / "work",
            ssh_key=tmp_path / "id_ed25519",
            arch="amd64",
        )
        plan_no_initrd = BootPlan(
            partition_index=3,
            partition_label="boot-a",
            tryboot=False,
            selection_source="autoboot",
            kernel_name="vmlinuz",
            kernel_bytes=b"K",
            initramfs_name=None,
            initramfs_bytes=None,
            cmdline_name="cmdline.txt",
            cmdline="root=PARTLABEL=root-a",
            kernel_watchdog_timeout_s=None,
            watchdog_open_timeout_s=None,
            panic_timeout_s=None,
        )
        with pytest.raises(BootloaderError, match="initramfs"):
            vm._prepare_boot_artifacts(plan_no_initrd, qemu_bin="/usr/bin/qemu-system-x86_64")

    def test_wait_for_panic_detects_qmp_event_or_serial_log_and_fails_when_absent(
        self, tmp_path: Path
    ) -> None:
        """Live run 4: panic=0 control must prove the kernel actually panicked before stay-up."""
        disk = tmp_path / "disk.raw"
        disk.write_bytes(b"\x00" * 4096)
        vm = FirmwareStationVm(
            disk,
            work_dir=tmp_path / "panic-check",
            ssh_key=tmp_path / "id_ed25519",
            arch="amd64",
        )

        # Neither QMP event nor serial log panic -> fails loudly.
        vm.serial_log.write_text("booted ok\n", encoding="utf-8")
        with pytest.raises(VmError, match="panic"):
            vm.wait_for_panic(timeout=0.15)

        # Serial log records Kernel panic -> detected cleanly.
        vm.serial_log.write_text("[   5.12] Kernel panic - not syncing: SysRq\n", encoding="utf-8")
        assert vm.wait_for_panic(timeout=0.5) == "serial"

        # QMP GUEST_PANICKED event -> detected cleanly even without serial line.
        vm.serial_log.write_text("booted ok\n", encoding="utf-8")

        class _FakeMon:
            events = ({"event": "GUEST_PANICKED", "data": {"action": "none"}},)

        with patch.object(vm, "_qmp_monitor", _FakeMon()):
            assert vm.wait_for_panic(timeout=0.5) == "qmp"


class TestHostOpenTimeoutWatchdogAndShortSockets:
    """R4 & R9: host watchdog.open_timeout stand-in + control + short Unix sockets."""

    def _dummy_boot_plan(self, *, tryboot: bool = True) -> BootPlan:
        return BootPlan(
            partition_index=4 if tryboot else 3,
            partition_label="boot-b" if tryboot else "boot-a",
            tryboot=tryboot,
            selection_source="autoboot",
            kernel_name="vmlinuz",
            kernel_bytes=b"FAKE_KERNEL",
            initramfs_name="initrd.img",
            initramfs_bytes=b"FAKE_INITRD",
            cmdline_name="cmdline-b.txt" if tryboot else "cmdline-a.txt",
            cmdline="root=PARTLABEL=root-b ro watchdog.open_timeout=1",
            kernel_watchdog_timeout_s=15,
            watchdog_open_timeout_s=1,
            panic_timeout_s=10,
        )

    def test_open_timeout_kills_unfed_guest_and_control_stays_up(self, tmp_path: Path) -> None:
        disk = tmp_path / "disk.raw"
        disk.write_bytes(b"\x00" * 4096)
        deep_work = tmp_path / ("nested-" + "x" * 110)

        observed_sockets: list[Path] = []
        real_popen = subprocess.Popen

        def spawn_sleep_proc(cmd: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
            for arg in cmd:
                if arg.startswith("unix:"):
                    observed_sockets.append(Path(arg.removeprefix("unix:").split(",", 1)[0]))
                if "path=" in arg and "bootctl" in arg:
                    for part in arg.split(","):
                        if part.startswith("path="):
                            observed_sockets.append(Path(part.removeprefix("path=")))
            # Real child process that sleeps until killed by the host watchdog open_timeout.
            return real_popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdin=kwargs.get("stdin"),
                stdout=kwargs.get("stdout"),
                stderr=kwargs.get("stderr"),
            )

        # 1. Watchdog enabled with short open_timeout (0.3s): guest never arms -> killed by host.
        vm_wd = FirmwareStationVm(
            disk,
            work_dir=deep_work / "wd",
            ssh_key=tmp_path / "id_ed25519",
            arch="amd64",
            watchdog_enabled=True,
            watchdog_open_timeout_s=0.3,
        )
        with (
            patch.object(
                vm_wd.state_machine, "plan_next_boot", return_value=self._dummy_boot_plan()
            ),
            patch("shutil.which", return_value="/usr/bin/qemu-system-x86_64"),
            patch("subprocess.Popen", side_effect=spawn_sleep_proc),
            patch.object(vm_wd, "_attach_qmp_monitor", return_value=42001),
        ):
            vm_wd.start(wait_ssh=False)
            rec = vm_wd.wait_for_exit(timeout=5.0)
            vm_wd.close()

        assert rec.exit_kind == "watchdog_open_timeout"
        assert vm_wd.state_machine.next_tryboot is False
        assert observed_sockets and all(len(str(s)) <= 107 for s in observed_sockets)

        # 2. Control (R4): watchdog_enabled=False -> guest stays alive past 0.5s (> 0.3s limit).
        vm_ctrl = FirmwareStationVm(
            disk,
            work_dir=deep_work / "ctrl",
            ssh_key=tmp_path / "id_ed25519",
            arch="amd64",
            watchdog_enabled=False,
            watchdog_open_timeout_s=0.3,
        )
        with (
            patch.object(
                vm_ctrl.state_machine, "plan_next_boot", return_value=self._dummy_boot_plan()
            ),
            patch("shutil.which", return_value="/usr/bin/qemu-system-x86_64"),
            patch("subprocess.Popen", side_effect=spawn_sleep_proc),
            patch.object(vm_ctrl, "_attach_qmp_monitor", return_value=42002),
        ):
            vm_ctrl.start(wait_ssh=False)
            try:
                with pytest.raises(VmError, match="did not exit"):
                    vm_ctrl.wait_for_exit(timeout=0.6)
                assert vm_ctrl.is_running is True
            finally:
                vm_ctrl.close()

        # 3. Guest notifies watchdog_armed over bootctl before open_timeout -> timer disarms.
        vm_armed = FirmwareStationVm(
            disk,
            work_dir=deep_work / "armed",
            ssh_key=tmp_path / "id_ed25519",
            arch="amd64",
            watchdog_enabled=True,
            watchdog_open_timeout_s=0.4,
        )
        with (
            patch.object(
                vm_armed.state_machine, "plan_next_boot", return_value=self._dummy_boot_plan()
            ),
            patch("shutil.which", return_value="/usr/bin/qemu-system-x86_64"),
            patch("subprocess.Popen", side_effect=spawn_sleep_proc),
            patch.object(vm_armed, "_attach_qmp_monitor", return_value=42003),
        ):
            vm_armed.start(wait_ssh=False)
            try:
                assert vm_armed.bootctl_socket is not None
                FirmwareBootClient(bootctl_device=vm_armed.bootctl_socket).notify_watchdog_armed()
                time.sleep(0.6)
                assert vm_armed.is_running is True
            finally:
                vm_armed.close()

    def test_open_timeout_disarms_over_bootctl_without_ssh_and_has_no_ssh_probe(
        self, tmp_path: Path
    ) -> None:
        """Review 3 M1: guest whose SSH is refused stays up via bootctl; SSH probe is gone."""
        assert not hasattr(FirmwareStationVm, "_probe_guest_watchdog_active")

        disk = tmp_path / "disk.raw"
        disk.write_bytes(b"\x00" * 4096)
        real_popen = subprocess.Popen

        def spawn_sleep_proc(cmd: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
            _ = cmd
            return real_popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdin=kwargs.get("stdin"),
                stdout=kwargs.get("stdout"),
                stderr=kwargs.get("stderr"),
            )

        # 1. Fake guest whose SSH is refused (missing key, closed port) notifies watchdog_armed
        #    via no-reply virtio-serial message -> stays up past 2x watchdog_open_timeout_s.
        vm_no_ssh = FirmwareStationVm(
            disk,
            work_dir=tmp_path / "no-ssh",
            ssh_key=tmp_path / "nonexistent-ssh-key",
            arch="amd64",
            watchdog_enabled=True,
            watchdog_open_timeout_s=0.35,
        )
        with (
            patch.object(
                vm_no_ssh.state_machine, "plan_next_boot", return_value=self._dummy_boot_plan()
            ),
            patch("shutil.which", return_value="/usr/bin/qemu-system-x86_64"),
            patch("subprocess.Popen", side_effect=spawn_sleep_proc),
            patch.object(vm_no_ssh, "_attach_qmp_monitor", return_value=1),
        ):
            vm_no_ssh.start(wait_ssh=False)
            try:
                assert vm_no_ssh.bootctl_socket is not None
                import socket as _socket

                s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
                try:
                    s.connect(str(vm_no_ssh.bootctl_socket))
                    s.sendall(b'{"cmd":"watchdog_armed","no_reply":true}\n')
                finally:
                    s.close()
                time.sleep(0.75)  # > 2x watchdog_open_timeout_s
                assert vm_no_ssh.is_running is True
            finally:
                vm_no_ssh.close()

        # 2. Control: fake guest that never opens /dev/watchdog is ended at the limit.
        vm_unopened = FirmwareStationVm(
            disk,
            work_dir=tmp_path / "unopened",
            ssh_key=tmp_path / "nonexistent-ssh-key",
            arch="amd64",
            watchdog_enabled=True,
            watchdog_open_timeout_s=0.3,
        )
        with (
            patch.object(
                vm_unopened.state_machine, "plan_next_boot", return_value=self._dummy_boot_plan()
            ),
            patch("shutil.which", return_value="/usr/bin/qemu-system-x86_64"),
            patch("subprocess.Popen", side_effect=spawn_sleep_proc),
            patch.object(vm_unopened, "_attach_qmp_monitor", return_value=1),
        ):
            vm_unopened.start(wait_ssh=False)
            rec = vm_unopened.wait_for_exit(timeout=5.0)
            vm_unopened.close()
        assert rec.exit_kind == "watchdog_open_timeout"
        assert rec.guest_reset is False
        assert rec.guest_panicked is False

    def test_start_reports_halt_outcome_without_launching_qemu_and_clears_tryboot(
        self, tmp_path: Path
    ) -> None:
        """Review 3 L2: start() returns halt outcome without spawning QEMU or raising."""
        disk = tmp_path / "disk.raw"
        disk.write_bytes(b"\x00" * 4096)
        halt_plan = BootPlan(
            partition_index=9,
            partition_label=None,
            tryboot=True,
            selection_source="autoboot",
            kernel_name="",
            kernel_bytes=b"",
            initramfs_name=None,
            initramfs_bytes=None,
            cmdline_name="",
            cmdline="",
            kernel_watchdog_timeout_s=None,
            watchdog_open_timeout_s=None,
            panic_timeout_s=None,
            outcome="halt",
            halt_reason="autoboot.txt selects missing partition 9",
        )
        vm = FirmwareStationVm(
            disk,
            work_dir=tmp_path / "halt-start",
            ssh_key=tmp_path / "id_ed25519",
            arch="amd64",
            on_invalid_partition="halt",
        )
        vm.state_machine.record_guest_exit("guest_reset", pending_reboot_arg="0 tryboot")
        with (
            patch(
                "silvasonic.test_utils.station_vm.firmware.resolve_boot_plan",
                return_value=halt_plan,
            ),
            patch("subprocess.Popen", side_effect=AssertionError("QEMU must not launch on halt")),
        ):
            result = vm.start(wait_ssh=False)
        assert result.outcome == "halt"
        assert result.halt_reason == "autoboot.txt selects missing partition 9"
        assert vm.is_running is False
        assert vm.state_machine.next_tryboot is False


class TestPowerCutTriggers:
    """R6: SIGKILL at a named file creation or output line of a guest program."""

    class _FakeCutVm:
        def __init__(self) -> None:
            self.cut_count = 0
            self.cut_time: float | None = None
            self.procs: list[subprocess.Popen[str]] = []

        def spawn_exec(
            self, cmd: Sequence[str], *, env: Mapping[str, str] | None = None
        ) -> subprocess.Popen[str]:
            _ = env
            proc = subprocess.Popen(
                list(cmd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.procs.append(proc)
            return proc

        def power_cut(self) -> None:
            self.cut_count += 1
            self.cut_time = time.monotonic()
            for proc in self.procs:
                if proc.poll() is None:
                    proc.kill()

    def test_power_cut_on_file_triggers_immediately_and_fails_if_program_exits_early(
        self, tmp_path: Path
    ) -> None:
        trigger = tmp_path / "reached-step-5"
        vm = self._FakeCutVm()
        program = [
            sys.executable,
            "-c",
            (
                "import pathlib, time; "
                "time.sleep(0.1); "
                f"pathlib.Path({str(trigger)!r}).write_text('ok'); "
                "time.sleep(10)"
            ),
        ]
        power_cut_on_file(vm, program, trigger_file=str(trigger), timeout=5.0)
        assert vm.cut_count == 1
        assert trigger.is_file()

        # Program exiting without creating the trigger file fails loudly with output.
        vm_early = self._FakeCutVm()
        with pytest.raises(VmError, match="exited before"):
            power_cut_on_file(
                vm_early,
                [sys.executable, "-c", "print('aborted early'); raise SystemExit(2)"],
                trigger_file=str(tmp_path / "never-created"),
                timeout=5.0,
            )
        assert vm_early.cut_count == 0

    def test_power_cut_on_line_triggers_on_matching_line_and_fails_on_miss(self) -> None:
        vm = self._FakeCutVm()
        program = [
            sys.executable,
            "-u",
            "-c",
            (
                "import time\n"
                "print('phase 1: prepare')\n"
                "print('PHASE_CUT_NOW: writing sector 0')\n"
                "time.sleep(10)\n"
            ),
        ]
        matched = power_cut_on_line(vm, program, pattern=r"PHASE_CUT_NOW:", timeout=5.0)
        assert vm.cut_count == 1
        assert "writing sector 0" in matched

        # Program that finishes without matching fails loudly.
        vm_miss = self._FakeCutVm()
        with pytest.raises(VmError, match="without matching"):
            power_cut_on_line(
                vm_miss,
                [sys.executable, "-u", "-c", "print('nothing relevant')"],
                pattern="EXPECTED_MARKER",
                timeout=5.0,
            )
        assert vm_miss.cut_count == 0
        assert threading.active_count() >= 1
