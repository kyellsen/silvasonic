"""Unit tests for R12, R14, R15 VM rehearsal cases & rig, plus Step 9/10 R17 kill sweeps."""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_convert_steps_8_to_10 import _make_step7_proven_env

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"
VM_TEST_FILE = REPO_ROOT / "tests" / "vm" / "test_convert_steps_6_to_11.py"


def _import_convert(name: str) -> Any:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    return importlib.import_module(name)


class _Ab4bFakeVMHarness:
    """In-memory stand-in for FirmwareStationVm covering steps 6..11 and their seeded faults."""

    def __init__(self, *, fault: str | None = None) -> None:
        self.fault = fault
        self.events: list[str] = []
        self.commands: list[list[str]] = []

    def exec_guest(self, cmd: list[str], *, timeout_s: float = 60.0) -> tuple[int, str, str]:
        self.events.append("exec:" + " ".join(cmd))
        self.commands.append(list(cmd))
        joined = " ".join(cmd)

        if "step6" in joined and "autoboot" in joined and self.fault is not None:
            return 3, "", "ERROR: expected partition 3 in device tree after test-boot"
        if "step7" in joined and self.fault == "foreign_bundle_sig":
            return 3, "", "ERROR: bundle signature verification failed"
        if "verify-slot-b" in joined and self.fault == "missing_credential":
            return 3, "", "ERROR: verify-slot-b found missing credential"
        if (
            "step8" in joined
            and "--trial" in joined
            and "held" in joined
            and self.fault is not None
        ):
            return (
                3,
                "",
                "ERROR: cannot run trial 'held': prerequisite trial 'plain' has status 'not run'",
            )
        if "step9" in joined and "--phase" in joined and "confirm" in joined and self.fault:
            return 3, "", "ERROR: step 9 confirm expects slot B (partition 4), found partition 3"
        if "step10" in joined and "--phase" in joined and "post" in joined and self.fault:
            return (
                3,
                "",
                "ERROR: step 10 post-check expects confirmed image slot A (partition 3), "
                "found partition 4",
            )
        if "step11" in joined and "--keep" in joined and "does-not-exist" in joined:
            return 3, "", "ERROR: --keep path does not match any file under /data/silvasonic"
        if "silvasonic-slot" in joined and "status" in joined:
            return (
                0,
                '{"confirmed_slot": "a", "slots": '
                '{"a": {"kind": "image"}, "b": {"kind": "image"}}}',
                "",
            )
        return 0, '{"status": "proven", "ok": true}', ""

    def wait_for_ssh(self, *, timeout_s: float = 60.0) -> bool:
        self.events.append("wait_for_ssh")
        return self.fault != "ssh_unreachable"

    def wait_for_reboot_to_host(self, *, timeout_s: float = 120.0) -> bool:
        self.events.append("wait_for_reboot_to_host")
        return self.fault != "boot_hung"

    def read_disk_region(self, offset: int, length: int) -> bytes:
        self.events.append(f"read_disk:{offset}:{length}")
        if self.fault == "p1_modified_outside_autoboot":
            return b"\xfe" * length
        return b"\x00" * length

    def inject_fault(self, name: str) -> None:
        self.events.append(f"inject_fault:{name}")
        self.fault = name

    def measure_elapsed_s(self, label: str) -> float:
        self.events.append(f"measure:{label}")
        return 3.2


class TestVmCasesSteps6To11R12:
    """R12: Prepared VM cases for steps 6 to 11 with seeded faults and valid CLI args."""

    def test_vm_cases_include_steps_6_to_11_with_valid_cli_and_seeded_faults(self) -> None:
        vm_cases = _import_convert("_convert.vm_cases")
        convert = _import_convert("convert")
        parser = convert.build_parser()

        cases = vm_cases.list_vm_cases()
        by_step = {c.step: c for c in cases}
        for step_num in (6, 7, 8, 9, 10, 11):
            assert step_num in by_step, f"missing prepared VM case for step {step_num}"

        ab4b_cases = [c for c in cases if c.step >= 6]
        assert len(ab4b_cases) >= 6

        for spec in ab4b_cases:
            healthy = _Ab4bFakeVMHarness()
            res = spec.run(healthy)
            assert res.passed is True, f"{spec.case_id} failed on healthy harness: {res}"

            faulty = _Ab4bFakeVMHarness(fault=spec.fault_name)
            fres = spec.run_fault(faulty)
            assert fres.fault_caught is True, (
                f"{spec.case_id} did not catch its seeded fault {spec.fault_name}: {fres}"
            )

            # Every emitted silvasonic-convert command MUST parse cleanly!
            for cmd in healthy.commands + faulty.commands:
                if cmd and cmd[0] == "silvasonic-convert":
                    parser.parse_args(cmd[1:])

            # Usage error (exit 2) MUST NEVER satisfy any step 6..11 seeded fault!
            class _UsageErrorHarness(_Ab4bFakeVMHarness):
                def exec_guest(
                    self, cmd: list[str], *, timeout_s: float = 60.0
                ) -> tuple[int, str, str]:
                    if cmd and cmd[0] == "silvasonic-convert":
                        return 2, "", "usage: silvasonic-convert: error: invalid arguments"
                    return super().exec_guest(cmd, timeout_s=timeout_s)

            u_res = spec.run_fault(_UsageErrorHarness())
            assert u_res.fault_caught is False, (
                f"exit 2 usage error falsely satisfied seeded fault for {spec.case_id}"
            )


@dataclass
class _MockExecResult:
    returncode: int
    stdout: str
    stderr: str


class _MockFirmwareVm:
    """Minimal stand-in for FirmwareStationVm to unit-test convert_rehearsal rig functions."""

    def __init__(self, *, bad_flac_owner: bool = False, bad_station_ssh: bool = False) -> None:
        self.ssh_port = 22222
        self.bad_flac_owner = bad_flac_owner
        self.bad_station_ssh = bad_station_ssh
        self.commands: list[list[str]] = []
        self.user_commands: list[tuple[str, str]] = []
        self.reboots = 0
        self.tryboots = 0

    def exec(
        self, cmd: list[str], *, check: bool = False, timeout: float = 60.0
    ) -> _MockExecResult:
        _ = timeout
        self.commands.append(list(cmd))
        joined = " ".join(cmd)
        if "vm-usb-mic.service" in joined and "is-active" in joined:
            return _MockExecResult(0, "active\n", "")
        if "silvasonic-recorder@" in joined and "find" in joined:
            owner = "999:999" if self.bad_flac_owner else "450:450"
            return _MockExecResult(
                0,
                f"silvasonic-recorder@usb0.service loaded active running\n"
                f"FLAC {owner} 12345 2026-12-23T10-00-00Z_10s.flac\n",
                "",
            )
        _ = check
        return _MockExecResult(0, "ok\n", "")

    def exec_as_user(self, user: str, command: str, *, timeout: float = 120.0) -> _MockExecResult:
        _ = timeout
        self.user_commands.append((user, command))
        if user == "station" and self.bad_station_ssh:
            return _MockExecResult(255, "", "Permission denied (publickey)")
        if "whoami" in command and "id -u" in command:
            uid = "1000" if user == "station" else "450"
            return _MockExecResult(0, f"{user}\n{uid}\nSUDO_OK\n", "")
        return _MockExecResult(0, "ok\n", "")

    def reboot(self, *, boot_timeout: float = 120.0, wait_systemd: bool = True) -> Any:
        _ = (boot_timeout, wait_systemd)
        self.reboots += 1
        return type("_Plan", (), {"partition_index": 3, "tryboot": False})()

    def tryboot(
        self, *, arg: str = "0 tryboot", boot_timeout: float = 120.0, wait_systemd: bool = True
    ) -> Any:
        _ = (arg, boot_timeout, wait_systemd)
        self.tryboots += 1
        return type("_Plan", (), {"partition_index": 4, "tryboot": True})()


class TestStationVmConvertRehearsalRigR12R14R15:
    """R12, R14, R15: Callable station_vm rig functions, virtual USB mic check, operator switch."""

    def test_convert_rehearsal_exports_callable_step6_to_11_rig_and_checks_mic_and_operator(
        self,
    ) -> None:
        from silvasonic.test_utils.station_vm import (
            USB_MIC_UNIT,
            assert_operator_session_and_sudo,
            assert_recorder_finished_flac,
            convert_rehearsal,
            install_virtual_usb_mic,
            list_rehearsal_steps_6_to_11,
        )

        # R15: virtual USB mic unit is never named silvasonic-*
        assert not USB_MIC_UNIT.startswith("silvasonic-")

        # R12: callable rig functions exist for every step 6..11, each with a seeded fault
        specs = list_rehearsal_steps_6_to_11()
        step_nums = [s.step for s in specs]
        assert step_nums == [6, 7, 8, 9, 10, 11]
        for s in specs:
            assert callable(s.run)
            assert callable(s.run_fault)
            assert s.fault_name

        # R15: installing mic uses USB_MIC_UNIT and verifying finished FLAC checks owner 450:450
        vm_ok = _MockFirmwareVm()
        install_virtual_usb_mic(vm_ok)
        assert any(USB_MIC_UNIT in " ".join(c) for c in vm_ok.commands)
        flac_info = assert_recorder_finished_flac(vm_ok, expected_uid=450, expected_gid=450)
        assert flac_info["owner"] == "450:450"

        # Seeded R15 fault: wrong FLAC owner MUST raise!
        vm_bad_owner = _MockFirmwareVm(bad_flac_owner=True)
        with pytest.raises(AssertionError, match="450:450"):
            assert_recorder_finished_flac(vm_bad_owner, expected_uid=450, expected_gid=450)

        # R14: operator SSH session + sudo check for `station` (UID 1000) and `silvasonic` (UID 450)
        res_station = assert_operator_session_and_sudo(vm_ok, user="station", expected_uid=1000)
        assert res_station["user"] == "station"
        assert res_station["uid"] == 1000

        # Seeded R14 fault: refused `station` SSH login MUST raise!
        vm_bad_ssh = _MockFirmwareVm(bad_station_ssh=True)
        with pytest.raises(AssertionError, match="station"):
            assert_operator_session_and_sudo(vm_bad_ssh, user="station", expected_uid=1000)

        # R12: FirmwareVmHarness adapter exists in convert_rehearsal
        assert hasattr(convert_rehearsal, "FirmwareVmHarness")
        assert VM_TEST_FILE.is_file(), f"missing VM test suite: {VM_TEST_FILE}"
        vm_test_text = VM_TEST_FILE.read_text(encoding="utf-8")
        assert "pytest.mark.vm" in vm_test_text
        assert "list_rehearsal_steps_6_to_11" in vm_test_text


class TestStep9AndStep10KillSweepsR17:
    """R17: Kill after every write point in Step 9 activate/rollback and Step 10 rollback."""

    @pytest.mark.parametrize("slice_idx", [0, 1, 2])
    def test_r17_step9_activate_kill_sweep(self, tmp_path: Path, slice_idx: int) -> None:
        """R17: Killing step 9 activate at EVERY write point and re-running converges."""
        common = _import_convert("_convert.common")
        step9 = _import_convert("_convert.step9")

        base_fx = _make_step7_proven_env(tmp_path / "base9")
        st0 = common.StateStore(base_fx["state_dir"]).load()
        st0["steps"]["8"] = {"status": "proven"}
        common.StateStore(base_fx["state_dir"]).save(st0)

        act_pts: list[str] = []
        step9.run_step9_activate(
            root=base_fx["root"],
            disk_path=base_fx["disk_img"],
            boot_b_part_path=base_fx["boot_b_dev"],
            root_b_part_path=base_fx["root_b_dev"],
            bundle_path=base_fx["bundle_path"],
            keyring_path=base_fx["cert_path"],
            state_dir=base_fx["state_dir"],
            bootsel_mount_dir=base_fx["bootsel_dir"],
            slot_b_root_dir=base_fx["slot_b_root"],
            dt_root=base_fx["dt_root"],
            owner_fn=base_fx["fs_ops"].get_owner,
            reboot_fn=lambda _arg: None,
            allow_unweighted_io=True,
            apply=True,
            hook=act_pts.append,
        )
        assert len(act_pts) >= 4

        def _kill_at(target: str) -> Any:
            def _h(point: str) -> None:
                if point == target:
                    raise common.SimulatedKillError(point)

            return _h

        shared = (
            base_fx["disk_img"],
            base_fx["bundle_path"],
            base_fx["key_path"],
            base_fx["cert_path"],
        )
        for idx, pt in enumerate(act_pts):
            if idx % 3 != slice_idx:
                continue
            fx = _make_step7_proven_env(tmp_path / f"k9_act_{idx}", shared_readonly=shared)
            st = common.StateStore(fx["state_dir"]).load()
            st["steps"]["8"] = {"status": "proven"}
            common.StateStore(fx["state_dir"]).save(st)

            with pytest.raises(common.SimulatedKillError):
                step9.run_step9_activate(
                    root=fx["root"],
                    disk_path=fx["disk_img"],
                    boot_b_part_path=fx["boot_b_dev"],
                    root_b_part_path=fx["root_b_dev"],
                    bundle_path=fx["bundle_path"],
                    keyring_path=fx["cert_path"],
                    state_dir=fx["state_dir"],
                    bootsel_mount_dir=fx["bootsel_dir"],
                    slot_b_root_dir=fx["slot_b_root"],
                    dt_root=fx["dt_root"],
                    owner_fn=fx["fs_ops"].get_owner,
                    reboot_fn=lambda _arg: None,
                    allow_unweighted_io=True,
                    apply=True,
                    hook=_kill_at(pt),
                )
            res = step9.run_step9_activate(
                root=fx["root"],
                disk_path=fx["disk_img"],
                boot_b_part_path=fx["boot_b_dev"],
                root_b_part_path=fx["root_b_dev"],
                bundle_path=fx["bundle_path"],
                keyring_path=fx["cert_path"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                slot_b_root_dir=fx["slot_b_root"],
                dt_root=fx["dt_root"],
                owner_fn=fx["fs_ops"].get_owner,
                reboot_fn=lambda _arg: None,
                allow_unweighted_io=True,
                apply=True,
            )
            assert res["status"] == "activated"
            assert not list(fx["state_dir"].glob("*.tmp.*")), pt
            assert (fx["bootsel_dir"] / "autoboot.txt").read_bytes() == (
                base_fx["bootsel_dir"] / "autoboot.txt"
            ).read_bytes()
            assert (
                common.StateStore(fx["state_dir"]).load()["steps"]["9"]["status"]
                == common.StateStore(base_fx["state_dir"]).load()["steps"]["9"]["status"]
            )

    def test_r17_step9_and_step10_rollback_kill_sweeps(self, tmp_path: Path) -> None:
        """R17: Killing step9-rollback or step10-rollback at EVERY write point converges."""
        common = _import_convert("_convert.common")
        step9 = _import_convert("_convert.step9")
        step10 = _import_convert("_convert.step10")
        slot_bridge = _import_convert("_convert.slot_bridge")
        autoboot_mod = slot_bridge.load_slot_module("autoboot")

        base_fx = _make_step7_proven_env(tmp_path / "base_rb")
        st0 = common.StateStore(base_fx["state_dir"]).load()
        st0["steps"]["8"] = {"status": "proven"}
        common.StateStore(base_fx["state_dir"]).save(st0)

        def _kill_at(target: str) -> Any:
            def _h(point: str) -> None:
                if point == target:
                    raise common.SimulatedKillError(point)

            return _h

        # 1. Step 9 rollback kill sweep (including after last write before state save)
        rb9_pts: list[str] = []
        autoboot_mod.write_autoboot_in_place(base_fx["bootsel_dir"] / "autoboot.txt", "b")
        step9.run_step9_rollback(
            disk_path=base_fx["disk_img"],
            data_dir=base_fx["root"],
            state_dir=base_fx["state_dir"],
            bootsel_mount_dir=base_fx["bootsel_dir"],
            reboot_fn=lambda _arg: None,
            apply=True,
            hook=rb9_pts.append,
        )
        assert len(rb9_pts) >= 2
        for pt in rb9_pts:
            autoboot_mod.write_autoboot_in_place(base_fx["bootsel_dir"] / "autoboot.txt", "b")
            with pytest.raises(common.SimulatedKillError):
                step9.run_step9_rollback(
                    disk_path=base_fx["disk_img"],
                    data_dir=base_fx["root"],
                    state_dir=base_fx["state_dir"],
                    bootsel_mount_dir=base_fx["bootsel_dir"],
                    reboot_fn=lambda _arg: None,
                    apply=True,
                    hook=_kill_at(pt),
                )
            res_rb9 = step9.run_step9_rollback(
                disk_path=base_fx["disk_img"],
                data_dir=base_fx["root"],
                state_dir=base_fx["state_dir"],
                bootsel_mount_dir=base_fx["bootsel_dir"],
                reboot_fn=lambda _arg: None,
                apply=True,
            )
            assert res_rb9["status"] == "rolled_back"
            assert not list(base_fx["state_dir"].glob("*.tmp.*")), pt
            assert (
                autoboot_mod.inspect_autoboot_file(base_fx["bootsel_dir"] / "autoboot.txt")
                == "valid_a"
            )
            assert common.StateStore(base_fx["state_dir"]).load()["steps"]["9"]["status"] == (
                "rolled_back"
            )

        # 2. Step 10 rollback kill sweep (delete autoboot.txt -> killed -> re-run converges)
        rb10_pts: list[str] = []
        autoboot_mod.repair_autoboot_file(base_fx["bootsel_dir"] / "autoboot.txt", "a")
        step10.run_step10_rollback(
            disk_path=base_fx["disk_img"],
            state_dir=base_fx["state_dir"],
            bootsel_mount_dir=base_fx["bootsel_dir"],
            apply=True,
            hook=rb10_pts.append,
        )
        assert len(rb10_pts) >= 2
        for pt in rb10_pts:
            autoboot_mod.repair_autoboot_file(base_fx["bootsel_dir"] / "autoboot.txt", "a")
            with pytest.raises(common.SimulatedKillError):
                step10.run_step10_rollback(
                    disk_path=base_fx["disk_img"],
                    state_dir=base_fx["state_dir"],
                    bootsel_mount_dir=base_fx["bootsel_dir"],
                    apply=True,
                    hook=_kill_at(pt),
                )
            res_rb10 = step10.run_step10_rollback(
                disk_path=base_fx["disk_img"],
                state_dir=base_fx["state_dir"],
                bootsel_mount_dir=base_fx["bootsel_dir"],
                apply=True,
            )
            assert res_rb10["status"] == "rolled_back"
            assert not list(base_fx["state_dir"].glob("*.tmp.*")), pt
            assert not (base_fx["bootsel_dir"] / "autoboot.txt").exists()
            assert common.StateStore(base_fx["state_dir"]).load()["steps"]["10"]["status"] == (
                "rolled_back"
            )
