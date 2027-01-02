"""Unit tests for hardware bench integration into ``silvasonic-slot`` (D3, D4, D6, R3, R5)."""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SLOT_ROOT = _REPO_ROOT / "deploy" / "slot"
_LIBEXEC = _SLOT_ROOT / "usr" / "local" / "libexec"
if str(_LIBEXEC) not in sys.path:
    sys.path.insert(0, str(_LIBEXEC))

from tests.unit.test_slot_first_boot import _make_provisioned_harness  # noqa: E402

pytestmark = pytest.mark.unit


def _write_bench_doc(
    path: Path,
    *,
    overall: str = "ok",
    checks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema_version": 1,
        "checked_at": "2026-12-29T12:00:00Z",
        "duration_s": 12.5,
        "overall": overall,
        "expected": {
            "ram_gib_min": 4,
            "fan": True,
            "medium": "any",
            "network": ["ethernet"],
            "power": "supply",
            "microphone_profile": None,
            "microphones_expected": 1,
        },
        "checks": checks
        if checks is not None
        else [
            {
                "name": "bootloader",
                "status": "ok",
                "summary": "bootloader date 2025-05-08 (>= 2025-03-10)",
                "remedy": None,
                "details": {},
            }
        ],
        "inventory": {"schema_version": 1},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return doc


class TestProvisionedMarkHardwareExpected:
    """D4: optional hardware_expected inside schema_version 1 provisioned.json."""

    def test_mark_roundtrip_with_and_without_hardware_expected(self, tmp_path: Path) -> None:
        from silvasonic_slot.provisioned import (
            ProvisionedMark,
            ProvisionedMarkError,
            read_provisioned_mark,
            write_provisioned_mark_durable,
        )

        # Without hardware_expected: defaults cleanly and keeps schema_version == 1.
        p1 = tmp_path / "m1.json"
        m1 = ProvisionedMark(microphones_expected=1, state="pending")
        write_provisioned_mark_durable(p1, m1)
        loaded1 = read_provisioned_mark(p1)
        assert loaded1 is not None
        assert loaded1.schema_version == 1
        assert loaded1.hardware_expected is None

        # With hardware_expected: preserved verbatim.
        hw_exp = {
            "ram_gib_min": 8,
            "fan": False,
            "medium": "nvme",
            "network": ["ethernet", "wifi"],
            "power": "poe",
            "microphone_profile": "ultramic_384_evo",
        }
        p2 = tmp_path / "m2.json"
        m2 = ProvisionedMark(
            microphones_expected=2,
            hardware_expected=hw_exp,
            state="pending",
        )
        write_provisioned_mark_durable(p2, m2)
        loaded2 = read_provisioned_mark(p2)
        assert loaded2 is not None
        assert loaded2.schema_version == 1
        assert loaded2.hardware_expected == hw_exp

        # Invalid non-dict hardware_expected is refused.
        p3 = tmp_path / "m3.json"
        p3.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "microphones_expected": 1,
                    "hardware_expected": "bad",
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ProvisionedMarkError):
            read_provisioned_mark(p3)


class TestFirstBootBenchExecution:
    """R3 & D3: bench child process inside first-boot and activate."""

    def test_bench_fail_blocks_slot_b_and_sets_hardware_check_name(self, tmp_path: Path) -> None:
        h = _make_provisioned_harness(tmp_path / "fan-fail")
        hw_exp = {
            "ram_gib_min": 4,
            "fan": True,
            "medium": "any",
            "network": ["ethernet"],
            "power": "supply",
            "microphone_profile": None,
        }
        h.write_mark(microphones_expected=1, state="pending", extra={"hardware_expected": hw_exp})

        def _fake_bench(cmd: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
            _ = timeout_s
            out_idx = cmd.index("--output") + 1
            _write_bench_doc(
                Path(cmd[out_idx]),
                overall="fail",
                checks=[
                    {
                        "name": "bootloader",
                        "status": "ok",
                        "summary": "ok",
                        "remedy": None,
                        "details": {},
                    },
                    {
                        "name": "fan",
                        "status": "fail",
                        "summary": "no speed measured",
                        "remedy": "check that its plug sits in the board's fan header",
                        "details": {},
                    },
                ],
            )
            return subprocess.CompletedProcess(cmd, 1, "", "")

        sw = h.make_switcher()
        sw._cfg.hardware_bench_runner = _fake_bench
        res = sw.first_boot()

        assert res["result"] == "failed"
        assert res["failed_check"] == "hardware_fan"
        assert h.boot_backend.tryboot_armed is False
        assert h.boot_backend.reboot_events == []

        mark_doc = json.loads(h.provisioned_path.read_text(encoding="utf-8"))
        assert mark_doc["state"] == "failed"
        assert mark_doc["failed_check"] == "hardware_fan"
        # hardware_expected must be preserved across failure for subsequent activate!
        assert mark_doc["hardware_expected"] == hw_exp

    def test_bench_warn_never_blocks_first_boot(self, tmp_path: Path) -> None:
        h = _make_provisioned_harness(tmp_path / "warn-ok")

        def _warn_bench(cmd: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
            _ = timeout_s
            out_idx = cmd.index("--output") + 1
            _write_bench_doc(
                Path(cmd[out_idx]),
                overall="warn",
                checks=[
                    {
                        "name": "power",
                        "status": "warn",
                        "summary": "3000 mA negotiated (below 5000 mA)",
                        "remedy": "use a 5 V / 5 A USB-C PD power supply and cable",
                        "details": {},
                    }
                ],
            )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        sw = h.make_switcher()
        sw._cfg.hardware_bench_runner = _warn_bench
        res = sw.first_boot()
        assert res["result"] == "trial_armed"
        assert h.boot_backend.tryboot_armed is True

    def test_bench_not_run_when_check1_fails(self, tmp_path: Path) -> None:
        h = _make_provisioned_harness(tmp_path / "no-rec", with_recorder=False)
        called = False

        def _spy_bench(cmd: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
            nonlocal called
            called = True
            return subprocess.CompletedProcess(cmd, 0, "", "")

        sw = h.make_switcher()
        sw._cfg.hardware_bench_runner = _spy_bench
        res = sw.first_boot()
        assert res["result"] == "failed"
        assert res["failed_check"] == "check1_recorder"
        assert called is False

    def test_bench_crash_timeout_and_unreadable_result_fail_as_hardware_check(
        self, tmp_path: Path
    ) -> None:
        # 1. Real child process crash (exit 2, writes nothing)
        h_crash = _make_provisioned_harness(tmp_path / "crash")
        crash_bin = tmp_path / "crash-hw"
        crash_bin.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(2)\n", encoding="utf-8")
        crash_bin.chmod(0o755)
        sw_crash = h_crash.make_switcher()
        sw_crash._cfg.hardware_bin_path = crash_bin
        sw_crash._cfg.hardware_bench_runner = None
        res_crash = sw_crash.first_boot()
        assert res_crash["result"] == "failed"
        assert res_crash["failed_check"] == "hardware_check"
        assert h_crash.boot_backend.tryboot_armed is False

        # 2. Real child process timeout -> terminated -> fails as hardware_check
        h_to = _make_provisioned_harness(tmp_path / "timeout")
        hang_bin = tmp_path / "hang-hw"
        hang_bin.write_text(
            "#!/usr/bin/env python3\nimport time\ntime.sleep(30)\n",
            encoding="utf-8",
        )
        hang_bin.chmod(0o755)
        sw_to = h_to.make_switcher()
        sw_to._cfg.hardware_bin_path = hang_bin
        sw_to._cfg.hardware_bench_runner = None
        sw_to._cfg.hardware_bench_timeout_s = 0.2
        res_to = sw_to.first_boot()
        assert res_to["result"] == "failed"
        assert res_to["failed_check"] == "hardware_check"
        assert "timed out" in res_to["reason"].lower()

        # 3. Child exits 0 but writes corrupt JSON -> fails as hardware_check
        h_bad = _make_provisioned_harness(tmp_path / "corrupt")

        def _bad_json_bench(cmd: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
            _ = timeout_s
            out_idx = cmd.index("--output") + 1
            Path(cmd[out_idx]).write_text("{corrupt", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        sw_bad = h_bad.make_switcher()
        sw_bad._cfg.hardware_bench_runner = _bad_json_bench
        res_bad = sw_bad.first_boot()
        assert res_bad["result"] == "failed"
        assert res_bad["failed_check"] == "hardware_check"

    def test_activate_repeats_bench_check_after_failure(self, tmp_path: Path) -> None:
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_provisioned_harness(tmp_path / "activate-retry")
        calls = 0

        def _bench_then_pass(cmd: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
            nonlocal calls
            _ = timeout_s
            calls += 1
            out_idx = cmd.index("--output") + 1
            if calls <= 2:
                _write_bench_doc(
                    Path(cmd[out_idx]),
                    overall="fail",
                    checks=[
                        {
                            "name": "fan",
                            "status": "fail",
                            "summary": "no speed measured",
                            "remedy": "check that its plug sits in the board's fan header",
                            "details": {},
                        }
                    ],
                )
                return subprocess.CompletedProcess(cmd, 1, "", "")
            _write_bench_doc(Path(cmd[out_idx]), overall="ok")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        sw = h.make_switcher()
        sw._cfg.hardware_bench_runner = _bench_then_pass

        # 1. First boot fails on fan.
        assert sw.first_boot()["failed_check"] == "hardware_fan"
        assert calls == 1

        # 2. First activate repeats bench -> still fails -> refuses to arm slot B.
        with pytest.raises(SlotRefusalError, match="hardware_fan"):
            sw.activate()
        assert calls == 2
        assert h.boot_backend.tryboot_armed is False

        # 3. After fan is fixed, activate repeats bench -> passes -> arms slot B!
        act = sw.activate()
        assert calls == 3
        assert act["target_slot"] == "b"
        assert h.boot_backend.tryboot_armed is True


class TestSlotStatusHardwareReporting:
    """R5: silvasonic-slot status plain fail/warn lines + --json full result."""

    def test_status_plain_lines_and_json_result(self, tmp_path: Path) -> None:
        from silvasonic_slot import cli

        h = _make_provisioned_harness(tmp_path / "status-hw")
        hw_path = h.data_dir / "update" / "hardware-check.json"
        doc = _write_bench_doc(
            hw_path,
            overall="fail",
            checks=[
                {"name": "bootloader", "status": "ok", "summary": "ok", "remedy": None},
                {
                    "name": "fan",
                    "status": "fail",
                    "summary": "no speed measured",
                    "remedy": "check that its plug sits in the board's fan header",
                },
                {
                    "name": "power",
                    "status": "warn",
                    "summary": "3000 mA negotiated (below 5000 mA)",
                    "remedy": "use a 5 V / 5 A USB-C PD power supply and cable",
                },
                {"name": "medium", "status": "skipped", "summary": "less than 2 GiB free"},
            ],
        )

        sw = h.make_switcher()
        # Plain text output
        buf_plain = io.StringIO()
        with (
            mock.patch.object(cli, "_build_default_switcher", return_value=sw),
            contextlib.redirect_stdout(buf_plain),
        ):
            rc = cli.main(["status"])
        assert rc == 0
        plain = buf_plain.getvalue()
        assert "fan: no speed measured; check that its plug sits in the board's fan header" in plain
        assert "power: 3000 mA negotiated (below 5000 mA)" in plain
        assert "bootloader" not in plain
        assert "hardware_check:" not in plain  # no raw dict dump in plain mode

        # JSON output carries the whole hardware-check.json result
        buf_json = io.StringIO()
        with (
            mock.patch.object(cli, "_build_default_switcher", return_value=sw),
            contextlib.redirect_stdout(buf_json),
        ):
            rc_j = cli.main(["--json", "status"])
        assert rc_j == 0
        parsed = json.loads(buf_json.getvalue())
        assert parsed["hardware_check"] == doc


class TestUnitsAndConfirmIsolation:
    """D6 & R3: inventory unit isolation, units.py validation, and first-boot limits."""

    def test_units_validation_handles_optional_inventory_unit(self, tmp_path: Path) -> None:
        from silvasonic_slot import units

        # Current deploy/slot validates cleanly
        assert units.validate_slot_root_units(_SLOT_ROOT) == []

        # Pre-hw1 root without inventory unit still validates cleanly
        pre_hw1 = tmp_path / "pre-hw1"
        shutil.copytree(_SLOT_ROOT, pre_hw1, symlinks=True)
        (pre_hw1 / "etc/systemd/system/silvasonic-hardware-inventory.service").unlink()
        (
            pre_hw1
            / "etc/systemd/system/multi-user.target.wants/silvasonic-hardware-inventory.service"
        ).unlink()
        assert units.validate_slot_root_units(pre_hw1) == []

        # Seeded fault: inventory unit with FailureAction=reboot is rejected
        bad_root = tmp_path / "bad-inv"
        shutil.copytree(_SLOT_ROOT, bad_root, symlinks=True)
        inv_unit = bad_root / "etc/systemd/system/silvasonic-hardware-inventory.service"
        inv_unit.write_text(
            inv_unit.read_text(encoding="utf-8").replace(
                "[Unit]\n", "[Unit]\nFailureAction=reboot\n", 1
            ),
            encoding="utf-8",
        )
        issues = units.validate_slot_root_units(bad_root)
        assert any("silvasonic-hardware-inventory.service" in i for i in issues)

    def test_confirm_failed_release_units_ignores_hardware_inventory(self) -> None:
        from silvasonic_slot.confirm import build_default_confirmation_environment

        fake_out = (
            "silvasonic-hardware-inventory.service loaded failed failed Inventory\n"
            "silvasonic-slot-first-boot.service loaded failed failed FirstBoot\n"
        )
        env = build_default_confirmation_environment()
        with mock.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, fake_out, ""),
        ):
            assert env.failed_release_units() == []

    def test_first_boot_unit_memory_and_qos_limits(self) -> None:
        unit_path = _SLOT_ROOT / "etc/systemd/system/silvasonic-slot-first-boot.service"
        text = unit_path.read_text(encoding="utf-8")
        assert "MemoryHigh=384M" in text
        assert "MemoryMax=512M" in text
        assert "CPUWeight=1" in text
        assert "CPUQuota=400%" in text
        assert "IOWeight=1" in text
        assert "OOMScoreAdjust=500" in text
        assert (
            stat.S_IMODE((_SLOT_ROOT / "usr/local/sbin/silvasonic-hardware").stat().st_mode) & 0o111
        )

    def test_m4_inventory_unit_waits_for_network_and_has_refresh_timer(self) -> None:
        """M4: inventory orders after NetworkManager/timesyncd and refreshes via a timer."""
        svc_path = _SLOT_ROOT / "etc/systemd/system/silvasonic-hardware-inventory.service"
        svc_active = "\n".join(
            ln
            for ln in svc_path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        )
        assert "NetworkManager.service" in svc_active
        assert "RemainAfterExit=yes" not in svc_active
        assert "silvasonic-recorder@" not in svc_active
        assert "FailureAction" not in svc_active

        timer_path = _SLOT_ROOT / "etc/systemd/system/silvasonic-hardware-inventory.timer"
        assert timer_path.is_file(), "missing silvasonic-hardware-inventory.timer"
        timer_text = timer_path.read_text(encoding="utf-8")
        assert "OnBootSec=" in timer_text
        assert "Unit=silvasonic-hardware-inventory.service" in timer_text

        wants_link = (
            _SLOT_ROOT
            / "etc/systemd/system/timers.target.wants/silvasonic-hardware-inventory.timer"
        )
        assert wants_link.is_symlink()

    def test_l8_confirm_topology_names_both_media_on_duplicate_labels(self) -> None:
        """L8: _check_topology names both disks when Silvasonic partition labels collide."""
        from silvasonic_slot.confirm import build_default_confirmation_environment

        blkid_out = (
            "DEVNAME=/dev/mmcblk0p1\n"
            "PARTLABEL=bootsel\n\n"
            "DEVNAME=/dev/mmcblk0p2\n"
            "PARTLABEL=data\n\n"
            "DEVNAME=/dev/nvme0n1p1\n"
            "PARTLABEL=bootsel\n\n"
            "DEVNAME=/dev/nvme0n1p2\n"
            "PARTLABEL=data\n\n"
        )

        def _fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["blkid", "-o"]:
                return subprocess.CompletedProcess(cmd, 0, blkid_out, "")
            if cmd[:3] == ["lsblk", "-no", "PKNAME"]:
                dev = cmd[3]
                if "mmcblk0" in dev:
                    return subprocess.CompletedProcess(cmd, 0, "mmcblk0\n", "")
                if "nvme0n1" in dev:
                    return subprocess.CompletedProcess(cmd, 0, "nvme0n1\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        env = build_default_confirmation_environment()
        with mock.patch("subprocess.run", side_effect=_fake_run):
            ok, msg = env.check_topology()

        assert ok is False
        assert "bootsel" in msg
        assert "mmcblk0" in msg, msg
        assert "nvme0n1" in msg, msg

    def test_l8_slot_bench_systemd_run_wrapper_sets_lowest_weights(self, tmp_path: Path) -> None:
        """L8: manual activate runs hardware bench under systemd-run with lowest weights."""
        from silvasonic_slot.switcher import build_hardware_bench_systemd_run_cmd

        cmd = build_hardware_bench_systemd_run_cmd(
            hardware_bin=Path("/usr/local/sbin/silvasonic-hardware"),
            data_dir=Path("/data"),
            expected_from=Path("/data/update/provisioned.json"),
            output_path=Path("/data/update/hardware-check.json"),
        )
        assert cmd[0] == "systemd-run"
        assert "--wait" in cmd
        assert "--pipe" in cmd
        assert "--collect" in cmd
        assert "--service-type=oneshot" in cmd
        for prop in (
            "MemoryHigh=384M",
            "MemoryMax=512M",
            "CPUWeight=1",
            "CPUQuota=400%",
            "IOWeight=1",
            "OOMScoreAdjust=500",
            "TimeoutStartSec=270",
        ):
            assert prop in cmd, f"missing property {prop!r} in {cmd}"
        sep = cmd.index("--")
        inner = cmd[sep + 1 :]
        assert inner[0] == "/usr/local/sbin/silvasonic-hardware"
        assert "bench" in inner
        assert "--no-systemd-run" in inner

        captured: list[list[str]] = []

        def _capture_runner(
            run_cmd: list[str], _timeout_s: float
        ) -> subprocess.CompletedProcess[str]:
            captured.append(run_cmd)
            out_idx = run_cmd.index("--output")
            _write_bench_doc(Path(run_cmd[out_idx + 1]), overall="ok")
            return subprocess.CompletedProcess(run_cmd, 0, "", "")

        h = _make_provisioned_harness(tmp_path / "l8-systemd-run")
        sw = h.make_switcher()
        sw._cfg.hardware_bench_runner = _capture_runner
        sw._cfg.use_systemd_run_for_bench = True
        outcome = sw._run_hardware_bench()
        assert outcome.ok is True, outcome
        assert len(captured) == 1
        assert captured[0][0] == "systemd-run"
        assert "CPUWeight=1" in captured[0]
        assert "IOWeight=1" in captured[0]


class TestHardwareUnitSectionValidation:
    """Hardware inventory and mic-verify units share the non-blocking unit section checks."""

    @pytest.mark.parametrize(
        "unit_name",
        [
            "silvasonic-hardware-inventory.service",
            "silvasonic-hardware-inventory.timer",
            "silvasonic-hardware-mic-verify.service",
            "silvasonic-hardware-mic-verify.timer",
        ],
    )
    @pytest.mark.parametrize(
        "directive",
        [
            "FailureAction=reboot",
            "SuccessAction=reboot",
            "StartLimitAction=reboot",
            "Before=sysinit.target",
            "Before=silvasonic-recorder@x.service",
            "BindsTo=silvasonic-recorder@x.service",
            "PartOf=silvasonic-capture.slice",
            "Requires=silvasonic-recorder@x.service",
            "Requires=local-fs.target",
        ],
    )
    def test_hardware_units_refuse_forbidden_directives_without_update_label(
        self, tmp_path: Path, unit_name: str, directive: str
    ) -> None:
        from silvasonic_slot import units

        root = tmp_path / "r"
        shutil.copytree(_SLOT_ROOT, root, symlinks=True)
        dropin_dir = root / "etc" / "systemd" / "system" / f"{unit_name}.d"
        dropin_dir.mkdir(parents=True, exist_ok=True)
        (dropin_dir / "bad.conf").write_text(f"[Unit]\n{directive}\n", encoding="utf-8")

        issues = units.validate_slot_root_units(root)
        matching = [msg for msg in issues if unit_name in msg]
        assert matching, f"expected violation for {unit_name} with {directive}, got {issues}"
        assert all("update unit" not in msg.lower() for msg in matching), matching

    @pytest.mark.parametrize(
        "unit_name",
        [
            "silvasonic-hardware-inventory.service",
            "silvasonic-hardware-mic-verify.service",
        ],
    )
    def test_hardware_units_honor_dropin_empty_resets_and_shutdown_before(
        self, tmp_path: Path, unit_name: str
    ) -> None:
        from silvasonic_slot import units

        root = tmp_path / "r"
        shutil.copytree(_SLOT_ROOT, root, symlinks=True)
        dropin_dir = root / "etc" / "systemd" / "system" / f"{unit_name}.d"
        dropin_dir.mkdir(parents=True, exist_ok=True)
        (dropin_dir / "01-bad.conf").write_text(
            "[Unit]\n"
            "Before=sysinit.target\n"
            "Requires=local-fs.target\n"
            "BindsTo=silvasonic-recorder@x.service\n"
            "PartOf=silvasonic-capture.slice\n"
            "FailureAction=reboot\n"
            "SuccessAction=reboot\n"
            "StartLimitAction=reboot\n",
            encoding="utf-8",
        )
        (dropin_dir / "02-reset.conf").write_text(
            "[Unit]\n"
            "Before=\n"
            "Before=shutdown.target\n"
            "Requires=\n"
            "BindsTo=\n"
            "PartOf=\n"
            "FailureAction=none\n"
            "SuccessAction=\n"
            "StartLimitAction=none\n",
            encoding="utf-8",
        )

        assert units.validate_slot_root_units(root) == []

    def test_first_shipped_inventory_unit_and_current_tree_pass_for_rollback(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot import units

        assert units.validate_slot_root_units(_SLOT_ROOT) == []

        adr_url = (
            "https://github.com/kyellsen/silvasonic/blob/main/"
            "docs/adr/0057-provisioning-new-stations.md"
        )

        # Older slot with the first-shipped inventory service (no timer yet).
        first_service = (
            "# Silvasonic read-only hardware inventory (ADR-0057 §2.6, hw1).\n"
            "#\n"
            "# Runs once at every boot after local-fs.target and writes the read-only\n"
            "# hardware snapshot to /run/silvasonic-hardware/status.json (mode 0644).\n"
            "# Never requires /data, is never ordered before a Recorder (ADR-0056 rule 3),\n"
            "# has no FailureAction=, and a failing or hanging run never blocks boot,\n"
            "# trial confirmation, commit, or recording (D6).\n\n"
            "[Unit]\n"
            "Description=Silvasonic Read-Only Hardware Inventory\n"
            f"Documentation={adr_url}\n"
            "After=local-fs.target\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            "RemainAfterExit=yes\n"
            "TimeoutStartSec=30s\n"
            "Environment=PYTHONDONTWRITEBYTECODE=1\n"
            "# Prefix '-' ensures a non-zero exit never marks the unit failed "
            "or affects boot (D6).\n"
            "ExecStart=-/usr/local/sbin/silvasonic-hardware inventory\n\n"
            "# Resource Limits & QoS (ADR-0020)\n"
            "MemoryHigh=64M\n"
            "MemoryMax=96M\n"
            "CPUQuota=25%\n"
            "CPUWeight=10\n"
            "IOWeight=10\n"
            "OOMScoreAdjust=500\n\n"
            "StandardOutput=journal\n"
            "StandardError=journal\n"
            "SyslogIdentifier=silvasonic-hardware-inventory\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        )
        old_root = tmp_path / "first-shipped-inv"
        shutil.copytree(_SLOT_ROOT, old_root, symlinks=True)
        (old_root / "etc/systemd/system/silvasonic-hardware-inventory.timer").unlink()
        (
            old_root / "etc/systemd/system/timers.target.wants/silvasonic-hardware-inventory.timer"
        ).unlink()
        (old_root / "etc/systemd/system/silvasonic-hardware-inventory.service").write_text(
            first_service,
            encoding="utf-8",
        )
        assert units.validate_slot_root_units(old_root) == []

        # Older slot with the first-shipped inventory timer and its updated service.
        timed_service = (
            "# Silvasonic read-only hardware inventory (ADR-0057 §2.6, hw1).\n"
            "#\n"
            "# Runs at boot after local-fs.target, NetworkManager, and systemd-timesyncd,\n"
            "# and is refreshed by silvasonic-hardware-inventory.timer once network, DHCP,\n"
            "# clock sync, and USB microphones have settled. "
            "Writes /run/silvasonic-hardware/status.json\n"
            "# (mode 0644). Never requires /data, is never ordered before a Recorder\n"
            "# (ADR-0056 rule 3), has no FailureAction=, and a failing or hanging run never\n"
            "# blocks boot, trial confirmation, commit, or recording (D6).\n\n"
            "[Unit]\n"
            "Description=Silvasonic Read-Only Hardware Inventory\n"
            f"Documentation={adr_url}\n"
            "After=local-fs.target NetworkManager.service systemd-timesyncd.service\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            "TimeoutStartSec=30s\n"
            "Environment=PYTHONDONTWRITEBYTECODE=1\n"
            "# Prefix '-' ensures a non-zero exit never marks the unit failed "
            "or affects boot (D6).\n"
            "ExecStart=-/usr/local/sbin/silvasonic-hardware inventory\n\n"
            "# Resource Limits & QoS (ADR-0020)\n"
            "MemoryHigh=64M\n"
            "MemoryMax=96M\n"
            "CPUQuota=25%\n"
            "CPUWeight=10\n"
            "IOWeight=10\n"
            "OOMScoreAdjust=500\n\n"
            "StandardOutput=journal\n"
            "StandardError=journal\n"
            "SyslogIdentifier=silvasonic-hardware-inventory\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        )
        first_timer = (
            "# Periodic refresh for Silvasonic read-only hardware inventory "
            "(ADR-0057 §2.6, hw1 M4).\n"
            "#\n"
            "# Refreshes /run/silvasonic-hardware/status.json once DHCP, NTP, and USB\n"
            "# microphones have settled after boot (OnBootSec=2min) and periodically\n"
            "# thereafter. Never ordered before a Recorder and carries no FailureAction=.\n\n"
            "[Unit]\n"
            "Description=Refresh Silvasonic Read-Only Hardware Inventory\n"
            f"Documentation={adr_url}\n\n"
            "[Timer]\n"
            "OnBootSec=2min\n"
            "OnUnitActiveSec=15min\n"
            "AccuracySec=15s\n"
            "Unit=silvasonic-hardware-inventory.service\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
        )
        timed_root = tmp_path / "first-shipped-inv-timer"
        shutil.copytree(_SLOT_ROOT, timed_root, symlinks=True)
        (timed_root / "etc/systemd/system/silvasonic-hardware-inventory.service").write_text(
            timed_service,
            encoding="utf-8",
        )
        (timed_root / "etc/systemd/system/silvasonic-hardware-inventory.timer").write_text(
            first_timer,
            encoding="utf-8",
        )
        assert units.validate_slot_root_units(timed_root) == []

    def test_first_boot_unit_keeps_present_checks(self, tmp_path: Path) -> None:
        from silvasonic_slot import units

        root = tmp_path / "first-boot-before-other"
        shutil.copytree(_SLOT_ROOT, root, symlinks=True)
        dropin = root / "etc/systemd/system/silvasonic-slot-first-boot.service.d"
        dropin.mkdir(parents=True, exist_ok=True)
        (dropin / "10-order.conf").write_text(
            "[Unit]\nBefore=multi-user.target\n", encoding="utf-8"
        )
        assert units.validate_slot_root_units(root) == []

        (dropin / "20-rec.conf").write_text(
            "[Unit]\nBefore=silvasonic-recorder@a.service\nFailureAction=reboot\n",
            encoding="utf-8",
        )
        issues = units.validate_slot_root_units(root)
        assert any("silvasonic-slot-first-boot.service" in m and "Before=" in m for m in issues)
        assert any(
            "silvasonic-slot-first-boot.service" in m and "FailureAction" in m for m in issues
        )

    def test_mic_verify_service_limits_still_enforced(self, tmp_path: Path) -> None:
        from silvasonic_slot import units

        root = tmp_path / "mic-verify-oom"
        shutil.copytree(_SLOT_ROOT, root, symlinks=True)
        dropin = root / "etc/systemd/system/silvasonic-hardware-mic-verify.service.d"
        dropin.mkdir(parents=True, exist_ok=True)
        (dropin / "10-oom.conf").write_text("[Service]\nOOMScoreAdjust=100\n", encoding="utf-8")
        issues = units.validate_slot_root_units(root)
        matching = [m for m in issues if "silvasonic-hardware-mic-verify.service" in m]
        assert any("OOMScoreAdjust" in m for m in matching), matching
        assert all("update unit" not in m.lower() for m in matching), matching
