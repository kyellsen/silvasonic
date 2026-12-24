"""Unit tests reproducing Review 3 findings (M1, M2, L1, L2, L3, L4)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from tests.unit.test_convert_step7 import (
    PERSISTENCE_TSV,
    REPO_ROOT,
    _import_convert,
    _make_station_and_slot_b_fixture,
)
from tests.unit.test_convert_steps_8_to_10 import _make_step7_proven_env

pytestmark = pytest.mark.unit


def _load_vm_test_module() -> Any:
    path = REPO_ROOT / "tests" / "vm" / "test_convert_steps_6_to_11.py"
    spec = importlib.util.spec_from_file_location("vm_convert_steps_6_to_11_mod", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestReview3MediumFindings:
    """M1 (no-root upper bound) and M2 (panic hold marker + real panic proof)."""

    def test_m1_step8_noroot_rejects_excessive_elapsed_time_and_too_short_time(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step8 = _import_convert("_convert.step8")

        fx = _make_step7_proven_env(tmp_path / "m1")
        st = common.StateStore(fx["state_dir"]).load()
        st["step8"] = {
            "trials": {
                "control": {"status": "passed", "trial_id": "ok-c", "elapsed_s": 30.0},
                "plain": {"status": "passed", "trial_id": "ok-pl", "elapsed_s": 45.0},
                "held": {"status": "passed", "trial_id": "ok-h", "elapsed_s": 610.0},
                "panic": {"status": "passed", "trial_id": "ok-pn", "elapsed_s": 35.0},
            }
        }
        common.StateStore(fx["state_dir"]).save(st)

        step8.run_step8_arm(
            trial="no-root",
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            boot_b_mount_dir=fx["boot_b_dir"],
            slot_b_root_dir=fx["slot_b_root"],
            dt_root=fx["dt_root"],
            reboot_fn=lambda _a: None,
            now_wall_s=5000.0,
            apply=True,
        )

        # 1. Manual power cycle a day later (86400s) MUST NOT pass as a watchdog reset!
        with pytest.raises(common.PreconditionError, match="watchdog"):
            step8.run_step8_record(
                trial="no-root",
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                boot_back_wall_s=5000.0 + 86400.0,
                check_recording_fn=lambda: (True, "recording_ok"),
                apply=True,
            )
        st_after_day = common.StateStore(fx["state_dir"]).load()
        assert st_after_day["step8"]["trials"]["no-root"]["status"] == "failed"
        assert st_after_day["steps"].get("8", {}).get("status") != "proven"

        # 2. Manual power cycle 15 minutes later (900s) MUST also fail!
        step8.run_step8_arm(
            trial="no-root",
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            boot_b_mount_dir=fx["boot_b_dir"],
            slot_b_root_dir=fx["slot_b_root"],
            dt_root=fx["dt_root"],
            reboot_fn=lambda _a: None,
            now_wall_s=6000.0,
            apply=True,
        )
        with pytest.raises(common.PreconditionError, match="watchdog"):
            step8.run_step8_record(
                trial="no-root",
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                boot_back_wall_s=6900.0,
                check_recording_fn=lambda: (True, "recording_ok"),
                apply=True,
            )

        # 3. Too short (< 0.75 * 120s) MUST fail
        with pytest.raises(common.PreconditionError, match="watchdog"):
            step8.run_step8_record(
                trial="no-root",
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                boot_back_wall_s=6020.0,
                check_recording_fn=lambda: (True, "recording_ok"),
                apply=True,
            )

        # 4. Realistic watchdog reset (~155s for open_timeout=120s, control=30s) MUST pass
        res_ok = step8.run_step8_record(
            trial="no-root",
            root=fx["root"],
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            boot_back_wall_s=6155.0,
            check_recording_fn=lambda: (True, "recording_ok"),
            apply=True,
        )
        assert res_ok["trial_status"] == "passed"

    def test_m2_step8_panic_carries_hold_marker_and_rejects_non_panic_exit(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step8 = _import_convert("_convert.step8")
        slot_bridge = _import_convert("_convert.slot_bridge")
        state_mod = slot_bridge.load_slot_module("state")

        fx = _make_step7_proven_env(tmp_path / "m2")
        st = common.StateStore(fx["state_dir"]).load()
        st["step8"] = {
            "trials": {
                "control": {"status": "passed", "trial_id": "ok-c", "elapsed_s": 30.0},
                "plain": {"status": "passed", "trial_id": "ok-pl", "elapsed_s": 45.0},
                "held": {"status": "passed", "trial_id": "ok-h", "elapsed_s": 610.0},
            }
        }
        common.StateStore(fx["state_dir"]).save(st)

        armed = step8.run_step8_arm(
            trial="panic",
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            boot_b_mount_dir=fx["boot_b_dir"],
            slot_b_root_dir=fx["slot_b_root"],
            dt_root=fx["dt_root"],
            reboot_fn=lambda _a: None,
            now_wall_s=4000.0,
            apply=True,
        )

        # 1. Panic trial MUST also carry the confirmation hold marker & drop-in so slot B
        # cannot commit [all] boot_partition=4 if the panic unit fails to fire!
        assert (fx["slot_b_root"] / "etc/silvasonic-convert-hold-confirm").is_file()
        assert (
            fx["slot_b_root"]
            / "etc/systemd/system/silvasonic-slot-confirm.service.d/99-convert-hold.conf"
        ).is_file()

        # 2. If slot B did NOT panic and instead hit deadline_timeout after 640s, MUST FAIL!
        (fx["root"] / "update/last-trial-probe.json").write_text(
            json.dumps(
                {
                    "trial_id": armed["trial_id"],
                    "partition": 4,
                    "tryboot": True,
                    "cmdline": (
                        "root=PARTLABEL=root-b ro panic=10 "
                        "watchdog.open_timeout=120 silvasonic.slot=b"
                    ),
                }
            ),
            encoding="utf-8",
        )
        state_mod.append_audit_log(
            fx["root"] / "update/update-log.jsonl",
            timestamp="2026-12-24T10:10:00Z",
            from_slot="a",
            to_slot="b",
            from_release="0.14.0+11111111",
            to_release="0.14.0+11111111",
            bundle_name=None,
            bundle_sha256=None,
            result="deadline_timeout",
            reason="trial slot b did not confirm before normal deadline",
        )
        with pytest.raises(common.PreconditionError, match="panic"):
            step8.run_step8_record(
                trial="panic",
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                boot_back_wall_s=4640.0,
                check_recording_fn=lambda: (True, "recording_ok"),
                apply=True,
            )
        assert common.StateStore(fx["state_dir"]).load()["step8"]["trials"]["panic"]["status"] == (
            "failed"
        )

        # 3. Even without an audit entry, returning after 640s (>> panic=10 + boots) MUST FAIL!
        armed2 = step8.run_step8_arm(
            trial="panic",
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            boot_b_mount_dir=fx["boot_b_dir"],
            slot_b_root_dir=fx["slot_b_root"],
            dt_root=fx["dt_root"],
            reboot_fn=lambda _a: None,
            now_wall_s=5000.0,
            apply=True,
        )
        (fx["root"] / "update/last-trial-probe.json").write_text(
            json.dumps(
                {
                    "trial_id": armed2["trial_id"],
                    "partition": 4,
                    "tryboot": True,
                    "cmdline": (
                        "root=PARTLABEL=root-b ro panic=10 "
                        "watchdog.open_timeout=120 silvasonic.slot=b"
                    ),
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(common.PreconditionError, match="panic"):
            step8.run_step8_record(
                trial="panic",
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                boot_back_wall_s=5640.0,
                check_recording_fn=lambda: (True, "recording_ok"),
                apply=True,
            )

        # 4. Real quick panic return (40s, no confirm/deadline audit entry) MUST PASS!
        res_ok = step8.run_step8_record(
            trial="panic",
            root=fx["root"],
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            boot_back_wall_s=5040.0,
            check_recording_fn=lambda: (True, "recording_ok"),
            apply=True,
        )
        assert res_ok["trial_status"] == "passed"


class TestReview3LowFindings:
    """L1 (boot-b cmdline restore), L2 (IOWeight=50 runner + honest fallback), L3, L4."""

    def test_l1_step8_arming_trial_after_noroot_restores_original_boot_b_cmdline(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step8 = _import_convert("_convert.step8")

        fx = _make_step7_proven_env(tmp_path / "l1")
        st = common.StateStore(fx["state_dir"]).load()
        st["step8"] = {
            "trials": {
                t: {"status": "passed", "trial_id": f"ok-{t}", "elapsed_s": 30.0}
                for t in ("control", "plain", "held", "panic")
            }
        }
        common.StateStore(fx["state_dir"]).save(st)

        cmdline_path = fx["boot_b_dir"] / "cmdline-b.txt"
        orig_cmdline = cmdline_path.read_text(encoding="utf-8")
        assert "root=PARTLABEL=root-b" in orig_cmdline
        assert "panic=10" in orig_cmdline

        # 1. Arm no-root: modifies cmdline-b.txt
        step8.run_step8_arm(
            trial="no-root",
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            boot_b_mount_dir=fx["boot_b_dir"],
            slot_b_root_dir=fx["slot_b_root"],
            dt_root=fx["dt_root"],
            reboot_fn=lambda _a: None,
            now_wall_s=5000.0,
            apply=True,
        )
        assert "silvasonic-nonexistent-root" in cmdline_path.read_text(encoding="utf-8")

        # 2. Re-arm an earlier trial (plain) after no-root -> MUST restore original cmdline-b.txt!
        step8.run_step8_arm(
            trial="plain",
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            boot_b_mount_dir=fx["boot_b_dir"],
            slot_b_root_dir=fx["slot_b_root"],
            dt_root=fx["dt_root"],
            active_recorders_fn=lambda: ["mic1"],
            reboot_fn=lambda _a: None,
            now_wall_s=5100.0,
            apply=True,
        )
        restored = cmdline_path.read_text(encoding="utf-8")
        assert "silvasonic-nonexistent-root" not in restored
        assert restored == orig_cmdline

    def test_l2_step7_exercises_weighted_io_runner_and_announces_unweighted_fallback(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        step7 = _import_convert("_convert.step7")
        slot_bridge = _import_convert("_convert.slot_bridge")
        bundle_mod = slot_bridge.load_slot_module("bundle")

        # 1. With a systemd_io_runner + slot_bin: MUST execute the IOWeight=50 branch for both!
        fx_w = _make_station_and_slot_b_fixture(tmp_path / "l2_weighted")
        fx_w["fs_ops"].chown(fx_w["root"] / "var/lib/silvasonic", 450, 450)
        fake_slot_bin = tmp_path / "fake-silvasonic-slot"
        fake_slot_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_slot_bin.chmod(0o755)
        captured_cmds: list[list[str]] = []

        def _fake_io_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            captured_cmds.append(list(cmd))
            # Parse --bundle, --member, --target, --size, --sha256
            b_idx = cmd.index("--bundle") + 1
            m_idx = cmd.index("--member") + 1
            t_idx = cmd.index("--target") + 1
            s_idx = cmd.index("--size") + 1
            h_idx = cmd.index("--sha256") + 1
            bundle_mod.stream_decompress_member_to_device(
                Path(cmd[b_idx]),
                cmd[m_idx],
                Path(cmd[t_idx]),
                expected_size=int(cmd[s_idx]),
                expected_sha256=cmd[h_idx],
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

        capsys.readouterr()
        res_w = step7.run_step7(
            root=fx_w["root"],
            disk_path=fx_w["disk_img"],
            boot_b_part_path=fx_w["boot_b_dev"],
            root_b_part_path=fx_w["root_b_dev"],
            bundle_path=fx_w["bundle_path"],
            keyring_path=fx_w["cert_path"],
            state_dir=fx_w["state_dir"],
            persistence_path=PERSISTENCE_TSV,
            slot_b_root_dir=fx_w["slot_b_root"],
            slot_bin=fake_slot_bin,
            systemd_io_runner=_fake_io_runner,
            chown_fn=fx_w["fs_ops"].chown,
            owner_fn=fx_w["fs_ops"].get_owner,
            apply=True,
        )
        out_w = capsys.readouterr().out
        assert res_w["status"] == "proven"
        assert res_w.get("io_weighted") is True
        assert len(captured_cmds) == 2
        assert all("IOWeight=50" in " ".join(c) for c in captured_cmds)
        assert {c[c.index("--member") + 1] for c in captured_cmds} == {
            "boot.img.zst",
            "root.img.zst",
        }
        assert "IOWeight=50" in out_w

        # 2. Without a runner: preview and apply MUST say unweighted, NOT claim IOWeight=50!
        fx_u = _make_station_and_slot_b_fixture(tmp_path / "l2_unweighted")
        fx_u["fs_ops"].chown(fx_u["root"] / "var/lib/silvasonic", 450, 450)
        capsys.readouterr()
        res_u = step7.run_step7(
            root=fx_u["root"],
            disk_path=fx_u["disk_img"],
            boot_b_part_path=fx_u["boot_b_dev"],
            root_b_part_path=fx_u["root_b_dev"],
            bundle_path=fx_u["bundle_path"],
            keyring_path=fx_u["cert_path"],
            state_dir=fx_u["state_dir"],
            persistence_path=PERSISTENCE_TSV,
            slot_b_root_dir=fx_u["slot_b_root"],
            chown_fn=fx_u["fs_ops"].chown,
            owner_fn=fx_u["fs_ops"].get_owner,
            allow_unweighted_io=True,
            apply=True,
        )
        out_u = capsys.readouterr().out.lower()
        assert res_u["status"] == "proven"
        assert res_u.get("io_weighted") is False
        assert "unweighted" in out_u
        assert "at ioweight=50" not in out_u

    def test_l3_vm_test_requires_post_step5_disk_with_clear_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm_mod = _load_vm_test_module()
        fake_bundle = tmp_path / "slot.tar"
        fake_keyring = tmp_path / "key.pem"
        fake_bundle.write_bytes(b"b")
        fake_keyring.write_bytes(b"k")
        monkeypatch.setenv("SILVASONIC_VM_SLOT_BUNDLE", str(fake_bundle))
        monkeypatch.setenv("SILVASONIC_VM_SLOT_KEYRING", str(fake_keyring))
        monkeypatch.delenv("SILVASONIC_VM_POST_STEP5_DISK", raising=False)

        def _forbid_legacy_build(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("must not silently build an unconverted MBR disk without Step 5")

        monkeypatch.setattr(
            vm_mod, "build_legacy_station_disk", _forbid_legacy_build, raising=False
        )

        fake_artifacts = type(
            "_Art",
            (),
            {
                "base_image": tmp_path / "base.qcow2",
                "ssh_private_key": tmp_path / "id_ed25519",
                "arch": "amd64",
            },
        )()

        with pytest.raises(pytest.fail.Exception, match="SILVASONIC_VM_POST_STEP5_DISK"):
            vm_mod.test_convert_steps_6_to_11_with_virtual_usb_mic_and_station_login(
                vm_artifacts=cast(Any, fake_artifacts),
                vm_bundles=cast(Any, object()),
                tmp_path=tmp_path,
            )

    def test_l4_fault_step6_proves_dt_partition_3_gate_not_phase_order(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.test_utils.station_vm import RehearsalContext, convert_rehearsal

        # 1. Phase-order refusal ("step 6 part 2 (test-boot) must run...") MUST NOT count as pass!
        class _PhaseOrderVm:
            ssh_port = 22222

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
                _ = (check, timeout)
                if "step6" in cmd and "--phase" in cmd:
                    return type(
                        "_R",
                        (),
                        {
                            "returncode": 3,
                            "stdout": "",
                            "stderr": (
                                "ERROR: step 6 part 2 (test-boot) must run before writing "
                                "autoboot.txt; run `step6 --phase test-boot --apply` first\n"
                            ),
                        },
                    )()
                return type("_R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        ctx_phase = RehearsalContext(
            vm=cast(Any, _PhaseOrderVm()),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=tmp_path / "d.raw",
        )
        res_phase = convert_rehearsal.fault_step6(ctx_phase)
        assert res_phase.passed is False, (
            "fault_step6 must NOT pass on phase-order refusal instead of DT partition 3 check"
        )

        # 2. Genuine DT partition 1 refusal after temporarily arming test_boot_armed MUST pass
        #    and restore state.json!
        commands_seen: list[list[str]] = []

        class _DtGateVm:
            ssh_port = 22222

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
                _ = (check, timeout)
                commands_seen.append(list(cmd))
                if "step6" in cmd and "--phase" in cmd:
                    return type(
                        "_R",
                        (),
                        {
                            "returncode": 3,
                            "stdout": "",
                            "stderr": (
                                "ERROR: refusing to write autoboot.txt: device tree reports "
                                "booted partition=1, tryboot=False; expected partition 3 "
                                "with tryboot=False (A-28).\n"
                            ),
                        },
                    )()
                return type("_R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        ctx_dt = RehearsalContext(
            vm=cast(Any, _DtGateVm()),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=tmp_path / "d.raw",
        )
        res_dt = convert_rehearsal.fault_step6(ctx_dt)
        assert res_dt.passed is True
        # Must have temporarily set test_boot_armed before calling step6, then restored state.json
        assert len(commands_seen) >= 3
        assert any("test_boot_armed" in " ".join(c) for c in commands_seen)
