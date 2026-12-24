"""Unit tests reproducing Review 4 findings M1, M2, L1, L2, L7, and L8."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_convert_step7 import (
    PERSISTENCE_TSV,
    _import_convert,
    _make_station_and_slot_b_fixture,
)
from tests.unit.test_convert_steps_8_to_10 import _make_step7_proven_env
from tests.unit.test_convert_steps_11_and_12 import _make_step10_proven_layout, _write_dt

pytestmark = pytest.mark.unit


def _kill_at(common: Any, target: str) -> Any:
    def _h(point: str) -> None:
        if point == target:
            raise common.SimulatedKillError(point)

    return _h


class TestReview4MediumFindings:
    """M1 (step12_pending blocks rollbacks 5..11) and M2 (shared Step 11/12 confirmed slot gate)."""

    def test_m1_step12_pending_blocks_every_rollback_from_step5_to_step11(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step5 = _import_convert("_convert.step5")
        step6 = _import_convert("_convert.step6")
        step7 = _import_convert("_convert.step7")
        step9 = _import_convert("_convert.step9")
        step10 = _import_convert("_convert.step10")
        step11 = _import_convert("_convert.step11")
        step12 = _import_convert("_convert.step12")

        fx = _make_step10_proven_layout(tmp_path / "m1")
        step11.run_step11(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            apply=True,
        )
        future = dt.datetime.now(dt.UTC) + dt.timedelta(days=8)
        prev = step12.run_step12(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            now_utc=future,
            apply=False,
        )
        # Kill Step 12 right after removing legacy-root (half-deleted state!)
        with pytest.raises(common.SimulatedKillError):
            step12.run_step12(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                confirm_delete=prev["required_confirmation"],
                now_utc=future,
                apply=True,
                hook=_kill_at(common, "step12.after_remove_legacy_root"),
            )
        assert not (fx["data_dir"] / "legacy-root").exists()
        assert (fx["bootsel_dir"] / "legacy-boot").is_dir()
        autoboot_before = (fx["bootsel_dir"] / "autoboot.txt").read_bytes()

        # EVERY rollback of Steps 5..11 MUST refuse, naming step 12, and change nothing!
        with pytest.raises(common.PreconditionError, match="step 12"):
            step11.run_step11_rollback(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                apply=True,
            )
        with pytest.raises(common.PreconditionError, match="step 12"):
            step10.run_step10_rollback(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                apply=True,
            )
        with pytest.raises(common.PreconditionError, match="step 12"):
            step9.run_step9_rollback(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                apply=True,
            )
        with pytest.raises(common.PreconditionError, match="step 12"):
            step7.run_step7_rollback(
                root=fx["data_dir"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                apply=True,
            )
        with pytest.raises(common.PreconditionError, match="step 12"):
            step6.run_step6_rollback(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                apply=True,
            )
        with pytest.raises(common.PreconditionError, match="step 12"):
            step5.run_step5_rollback(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                apply=True,
            )

        assert (fx["bootsel_dir"] / "autoboot.txt").read_bytes() == autoboot_before
        assert (fx["bootsel_dir"] / "legacy-boot").is_dir()

    def test_m2_step11_and_step12_accept_committed_trial_boot_via_shared_gate(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step11 = _import_convert("_convert.step11")
        step12 = _import_convert("_convert.step12")
        slot_bridge = _import_convert("_convert.slot_bridge")
        autoboot_mod = slot_bridge.load_slot_module("autoboot")

        fx = _make_step10_proven_layout(tmp_path / "m2")
        # Exact state right after Step 10 confirms slot A in its trial boot:
        # DT still says tryboot=1 until next reboot, while autoboot.txt=valid_a & state confirmed a!
        _write_dt(fx["dt_root"], partition=3, tryboot=1)

        prev11 = step11.run_step11(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            apply=False,
        )
        assert prev11["status"] == "dry_run"

        res11 = step11.run_step11(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            apply=True,
        )
        assert res11["status"] == "proven"

        future = dt.datetime.now(dt.UTC) + dt.timedelta(days=8)
        prev12 = step12.run_step12(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            now_utc=future,
            apply=False,
        )
        assert prev12["status"] == "dry_run"
        assert prev12["confirmed_slot"] == "a"

        # Negative check: if autoboot.txt does NOT confirm slot a (e.g. still valid_b),
        # the shared gate MUST refuse on that tryboot=1 boot!
        autoboot_mod.write_autoboot_in_place(fx["bootsel_dir"] / "autoboot.txt", "b")
        with pytest.raises(common.PreconditionError, match="autoboot"):
            step12.run_step12(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                now_utc=future,
                apply=False,
            )


class TestReview4LowFindings:
    """L1 (step8 no-root kill convergence), L2 (step12 kill convergence), L7, L8."""

    def test_l1_step8_noroot_kill_sweep_converges_and_restores_pristine_cmdline(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step8 = _import_convert("_convert.step8")

        # Reference uninterrupted run to discover all kill points of no-root arm
        fx0 = _make_step7_proven_env(tmp_path / "l1_ref")
        st0 = common.StateStore(fx0["state_dir"]).load()
        st0["step8"] = {
            "trials": {
                t: {"status": "passed", "trial_id": f"ok-{t}", "elapsed_s": 30.0}
                for t in ("control", "plain", "held", "panic")
            }
        }
        common.StateStore(fx0["state_dir"]).save(st0)
        orig_cmdline = (fx0["boot_b_dir"] / "cmdline-b.txt").read_text(encoding="utf-8")

        pts: list[str] = []
        step8.run_step8_arm(
            trial="no-root",
            root=fx0["root"],
            disk_path=fx0["disk_img"],
            boot_b_part_path=fx0["boot_b_dev"],
            root_b_part_path=fx0["root_b_dev"],
            state_dir=fx0["state_dir"],
            bootsel_mount_dir=fx0["bootsel_dir"],
            boot_b_mount_dir=fx0["boot_b_dir"],
            slot_b_root_dir=fx0["slot_b_root"],
            dt_root=fx0["dt_root"],
            reboot_fn=lambda _a: None,
            now_wall_s=5000.0,
            apply=True,
            hook=pts.append,
        )
        ref_cmdline = (fx0["boot_b_dir"] / "cmdline-b.txt").read_text(encoding="utf-8")
        assert "step8.no_root.after_cmdline" in pts

        shared = (fx0["disk_img"], fx0["bundle_path"], fx0["key_path"], fx0["cert_path"])
        for idx, pt in enumerate(pts):
            fx = _make_step7_proven_env(tmp_path / f"l1_k_{idx}", shared_readonly=shared)
            st = common.StateStore(fx["state_dir"]).load()
            st["step8"] = {
                "trials": {
                    t: {"status": "passed", "trial_id": f"ok-{t}", "elapsed_s": 30.0}
                    for t in ("control", "plain", "held", "panic")
                }
            }
            common.StateStore(fx["state_dir"]).save(st)

            with pytest.raises(common.SimulatedKillError):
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
                    hook=_kill_at(common, pt),
                )

            # Re-run no-root arm -> MUST converge to exact cmdline AND keep pristine original!
            res = step8.run_step8_arm(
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
            assert res["status"] == "armed", pt
            assert (fx["boot_b_dir"] / "cmdline-b.txt").read_text(encoding="utf-8") == ref_cmdline
            saved_s8 = common.StateStore(fx["state_dir"]).load()["step8"]
            assert saved_s8["orig_boot_b_cmdline"] == orig_cmdline, (
                f"kill at {pt} corrupted saved pristine cmdline-b.txt!"
            )

            # Arming plain afterwards MUST restore the exact original pristine cmdline!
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
            assert (fx["boot_b_dir"] / "cmdline-b.txt").read_text(encoding="utf-8") == orig_cmdline

    def test_l2_step12_kill_at_every_point_converges_with_same_confirmation_string(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step11 = _import_convert("_convert.step11")
        step12 = _import_convert("_convert.step12")

        # Discover every kill point of Step 12
        fx0 = _make_step10_proven_layout(tmp_path / "l2_ref")
        step11.run_step11(
            disk_path=fx0["disk_img"],
            state_dir=fx0["state_dir"],
            data_dir=fx0["data_dir"],
            bootsel_mount_dir=fx0["bootsel_dir"],
            dt_root=fx0["dt_root"],
            keep_paths=[fx0["keep_dir"]],
            apply=True,
        )
        future = dt.datetime.now(dt.UTC) + dt.timedelta(days=8)
        prev0 = step12.run_step12(
            disk_path=fx0["disk_img"],
            state_dir=fx0["state_dir"],
            data_dir=fx0["data_dir"],
            bootsel_mount_dir=fx0["bootsel_dir"],
            dt_root=fx0["dt_root"],
            now_utc=future,
            apply=False,
        )
        pts: list[str] = []
        step12.run_step12(
            disk_path=fx0["disk_img"],
            state_dir=fx0["state_dir"],
            data_dir=fx0["data_dir"],
            bootsel_mount_dir=fx0["bootsel_dir"],
            dt_root=fx0["dt_root"],
            confirm_delete=prev0["required_confirmation"],
            now_utc=future,
            apply=True,
            hook=pts.append,
        )
        assert len(pts) >= 6

        for idx, pt in enumerate(pts):
            fx = _make_step10_proven_layout(
                tmp_path / f"l2_k_{idx}", shared_disk_img=fx0["disk_img"]
            )
            step11.run_step11(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                keep_paths=[fx["keep_dir"]],
                apply=True,
            )
            prev = step12.run_step12(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                now_utc=future,
                apply=False,
            )
            confirm_str = prev["required_confirmation"]

            with pytest.raises(common.SimulatedKillError):
                step12.run_step12(
                    disk_path=fx["disk_img"],
                    state_dir=fx["state_dir"],
                    data_dir=fx["data_dir"],
                    bootsel_mount_dir=fx["bootsel_dir"],
                    dt_root=fx["dt_root"],
                    confirm_delete=confirm_str,
                    now_utc=future,
                    apply=True,
                    hook=_kill_at(common, pt),
                )

            # Re-run with the EXACT SAME confirmation string -> MUST converge!
            res = step12.run_step12(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                confirm_delete=confirm_str,
                now_utc=future,
                apply=True,
            )
            assert res["status"] == "proven", pt
            assert not (fx["data_dir"] / "legacy-root").exists(), pt
            assert not (fx["bootsel_dir"] / "legacy-boot").exists(), pt
            assert (fx["data_dir"] / "kept").is_dir(), pt

    def test_l7_step7_and_step9_refuse_unweighted_write_without_explicit_flag(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step7 = _import_convert("_convert.step7")
        step9 = _import_convert("_convert.step9")

        # 1. Step 7 without IOWeight runner and without allow_unweighted_io=True MUST refuse!
        fx7 = _make_station_and_slot_b_fixture(tmp_path / "l7_s7")
        fx7["fs_ops"].chown(fx7["root"] / "var/lib/silvasonic", 450, 450)
        boot_before = fx7["boot_b_dev"].read_bytes()
        with pytest.raises(common.PreconditionError, match=r"unweighted|IOWeight"):
            step7.run_step7(
                root=fx7["root"],
                disk_path=fx7["disk_img"],
                boot_b_part_path=fx7["boot_b_dev"],
                root_b_part_path=fx7["root_b_dev"],
                bundle_path=fx7["bundle_path"],
                keyring_path=fx7["cert_path"],
                state_dir=fx7["state_dir"],
                persistence_path=PERSISTENCE_TSV,
                slot_b_root_dir=fx7["slot_b_root"],
                chown_fn=fx7["fs_ops"].chown,
                owner_fn=fx7["fs_ops"].get_owner,
                apply=True,
            )
        assert fx7["boot_b_dev"].read_bytes() == boot_before

        # 2. Step 9 without IOWeight runner and without allow_unweighted_io=True MUST refuse!
        fx9 = _make_step7_proven_env(tmp_path / "l7_s9")
        st9 = common.StateStore(fx9["state_dir"]).load()
        st9["steps"]["8"] = {"status": "proven"}
        common.StateStore(fx9["state_dir"]).save(st9)
        with pytest.raises(common.PreconditionError, match=r"unweighted|IOWeight"):
            step9.run_step9_activate(
                root=fx9["root"],
                disk_path=fx9["disk_img"],
                boot_b_part_path=fx9["boot_b_dev"],
                root_b_part_path=fx9["root_b_dev"],
                bundle_path=fx9["bundle_path"],
                keyring_path=fx9["cert_path"],
                state_dir=fx9["state_dir"],
                bootsel_mount_dir=fx9["bootsel_dir"],
                slot_b_root_dir=fx9["slot_b_root"],
                dt_root=fx9["dt_root"],
                owner_fn=fx9["fs_ops"].get_owner,
                reboot_fn=lambda _a: None,
                apply=True,
            )

    def test_l8_verify_slot_b_cli_refuses_when_state_lacks_step7_models(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        convert = _import_convert("convert")
        common = _import_convert("_convert.common")
        fx = _make_step7_proven_env(tmp_path / "l8")
        # Simulate Step 7 failing on a model: model file missing AND state["step7"] not recorded!
        models_dir = fx["root"] / "var/lib/silvasonic/models"
        for f in list(models_dir.rglob("*")):
            if f.is_file():
                f.unlink()
        st = common.StateStore(fx["state_dir"]).load()
        st.pop("step7", None)
        common.StateStore(fx["state_dir"]).save(st)

        capsys.readouterr()
        rc = convert.main(
            [
                "--allow-non-root",
                "--json",
                "--root",
                str(fx["root"]),
                "--state-dir",
                str(fx["state_dir"]),
                "verify-slot-b",
                "--slot-b-root",
                str(fx["slot_b_root"]),
            ]
        )
        out = capsys.readouterr()
        assert rc == common.EXIT_PRECONDITION, f"expected exit 3 without step7 models, got {rc}"
        assert "OK" not in out.out
        assert "model" in (out.err + out.out).lower() or "step 7" in (out.err + out.out).lower()
        assert not (out.out.strip() and json.loads(out.out).get("ok") is True)
