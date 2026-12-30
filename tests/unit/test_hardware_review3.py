"""Tests for hw1 review_3 fix round (L2-L6, C1, M1, E1)."""

from __future__ import annotations

import argparse
import contextlib
import io
import itertools
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SLOT_ROOT = _REPO_ROOT / "deploy" / "slot"
_LIBEXEC = _SLOT_ROOT / "usr" / "local" / "libexec"
if str(_LIBEXEC) not in sys.path:
    sys.path.insert(0, str(_LIBEXEC))

from tests.unit.test_hardware_check import _make_pi5_4gb_sd_with_fan  # noqa: E402
from tests.unit.test_slot_first_boot import _make_provisioned_harness  # noqa: E402
from tests.unit.test_slot_hardware_integration import _write_bench_doc  # noqa: E402

pytestmark = pytest.mark.unit


class TestReview3L2ProductionDefaultsAndWiring:
    """L2: pin production HardwareEnvironment defaults, root CLI wrapping, and stale-file crash."""

    def test_l2_hardware_environment_production_defaults(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import (
            HardwareExpected,
            check_bootloader,
            check_recording_continuity,
            compute_memory_test_mib,
        )
        from silvasonic_hardware.io_utils import HardwareEnvironment

        env = HardwareEnvironment()
        assert env.load_duration_s == 30.0
        assert env.network_timeout_s == 90.0
        assert env.medium_test_mib == 256
        assert env.medium_chunk_mib == 4
        assert env.mem_test_max_mib == 256
        assert env.fan_sample_count == 8
        assert env.fan_sample_interval_s == 0.5
        assert env.recorder_run_dir == Path("/run/silvasonic")
        assert env.recorder_data_dir == Path("/var/lib/silvasonic/recorder")
        assert env.profiles_dir == Path("/opt/silvasonic/current/share/config/profiles")
        assert env.release_python == Path("/opt/silvasonic/current/venv/bin/python")

        # 40 % available memory share (never 90 %), bounded by mem_test_max_mib (256 MiB).
        env_no_cg = HardwareEnvironment(proc_root=tmp_path / "p", sys_root=tmp_path / "s")
        assert compute_memory_test_mib(env_no_cg, available_mib=400) == 160
        assert compute_memory_test_mib(env_no_cg, available_mib=1000) == 256

        # Exact bootloader threshold 2025-03-10 passes (strictly `<` fails, not `<=`).
        res_bl = check_bootloader({"bootloader": {"build_date": "2025-03-10"}})
        assert res_bl["status"] == "ok", res_bl

        # A Recorder that leaves state 'recording' during the bench fails continuity.
        before = {
            "0869-0389-24F3190361B2C4D5": {
                "state": "recording",
                "start_count": 1,
                "frames_dropped": 0,
                "segments_promoted": 3,
                "timestamp": 1000.0,
                "segment_duration_s": 10.0,
            }
        }
        after = {
            "0869-0389-24F3190361B2C4D5": {
                "state": "standby",
                "start_count": 1,
                "frames_dropped": 0,
                "segments_promoted": 6,
                "timestamp": 1040.0,
                "segment_duration_s": 10.0,
            }
        }
        res_rec = check_recording_continuity(
            before, after, expected=HardwareExpected(microphones_expected=1)
        )
        assert res_rec["status"] == "fail", res_rec
        assert "left recording state" in res_rec["summary"]

    def test_l2_hardware_cli_manual_root_run_wraps_with_systemd_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from silvasonic_hardware import cli as hw_cli

        hw_bin = _SLOT_ROOT / "usr" / "local" / "sbin" / "silvasonic-hardware"
        monkeypatch.delenv("SILVASONIC_HARDWARE_NO_SYSTEMD_RUN", raising=False)
        monkeypatch.setattr(sys, "argv", [str(hw_bin), "bench"])

        seen_cmds: list[list[str]] = []

        def _fake_subproc_run(
            cmd: list[str], *, check: bool = False
        ) -> subprocess.CompletedProcess[str]:
            _ = check
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        orig_is_dir = Path.is_dir

        def _fake_is_dir(self: Path) -> bool:
            if self == Path("/run/systemd/system"):
                return True
            return orig_is_dir(self)

        with (
            mock.patch.object(os, "geteuid", return_value=0),
            mock.patch.object(hw_cli.shutil, "which", return_value="/usr/bin/systemd-run"),
            mock.patch.object(hw_cli, "_in_confined_bench_unit", return_value=False),
            mock.patch.object(Path, "is_dir", _fake_is_dir),
            mock.patch.object(hw_cli.subprocess, "run", side_effect=_fake_subproc_run),
        ):
            rc = hw_cli.main(["--data-dir", str(tmp_path), "bench"])

        assert rc == 0
        assert len(seen_cmds) == 1
        cmd = seen_cmds[0]
        assert cmd[0] == "systemd-run"
        assert "CPUWeight=1" in cmd
        assert "IOWeight=1" in cmd
        assert "TimeoutStartSec=270" in cmd
        assert "--no-systemd-run" in cmd

    def test_l2_slot_cli_manual_root_run_enables_systemd_run_for_bench(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from silvasonic_slot import cli as slot_cli

        monkeypatch.delenv("SILVASONIC_SLOT_NO_SYSTEMD_RUN", raising=False)
        args = argparse.Namespace(
            platform="rpi5-arm64",
            data_dir=tmp_path / "data",
            keyring=tmp_path / "keyring.pem",
        )

        orig_is_dir = Path.is_dir

        def _fake_is_dir(self: Path) -> bool:
            if self == Path("/run/systemd/system"):
                return True
            return orig_is_dir(self)

        with (
            mock.patch.object(os, "geteuid", return_value=0),
            mock.patch.object(slot_cli.shutil, "which", return_value="/usr/bin/systemd-run"),
            mock.patch.object(slot_cli, "_in_first_boot_unit", return_value=False),
            mock.patch.object(Path, "is_dir", _fake_is_dir),
        ):
            sw = slot_cli._build_default_switcher(args)

        assert sw._cfg.use_systemd_run_for_bench is True

    def test_l2_bench_crash_removes_stale_passing_file_and_status_handles_corrupt_file(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.cli import _emit

        h = _make_provisioned_harness(tmp_path / "stale-crash")
        stale_path = h.data_dir / "update" / "hardware-check.json"
        _write_bench_doc(stale_path, overall="ok")
        assert stale_path.is_file()

        def _crashing_runner(cmd: list[str], _timeout_s: float) -> subprocess.CompletedProcess[str]:
            # Crash without writing a new file; the stale passing file MUST be gone.
            return subprocess.CompletedProcess(cmd, 2, "", "boom")

        sw = h.make_switcher()
        sw._cfg.hardware_bench_runner = _crashing_runner
        res = sw.first_boot()
        assert res["result"] == "failed", res
        assert res["failed_check"] == "hardware_check"
        assert not stale_path.exists()

        # Corrupt hardware-check.json produces a clear plain-language status line.
        stale_path.write_text("{not-valid-json", encoding="utf-8")
        st = sw.status()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _emit(st, as_json=False)
        out = buf.getvalue()
        assert "hardware_check:" in out
        assert "silvasonic-hardware bench" in out


class TestReview3L3PlainDecodeErrors:
    """L3: corrupt FLAC or decode timeout yields one plain line without traceback or paths."""

    def test_l3_corrupt_segment_and_decode_timeout_give_plain_single_line(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware import bench
        from silvasonic_hardware.inventory import collect_inventory

        # Case 1: corrupt FLAC file (subprocess exits non-zero with Python traceback).
        fx_corrupt, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "corrupt")
        seg = next(fx_corrupt.recorder_data_dir.rglob("*.flac"))
        seg.write_bytes(b"not-a-valid-flac-stream-at-all")
        env_corrupt = fx_corrupt.build_env()
        res_corrupt = bench.check_microphone(
            env_corrupt, collect_inventory(env_corrupt), bench.HardwareExpected()
        )
        assert res_corrupt["status"] == "fail", res_corrupt
        summary_c = str(res_corrupt["summary"])
        assert "\n" not in summary_c, summary_c
        assert "Traceback" not in summary_c, summary_c
        assert "import " not in summary_c, summary_c
        assert "/" not in summary_c, summary_c

        # Case 2: subprocess decode timeout (TimeoutExpired carries embedded program text).
        fx_to, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "timeout")
        env_to = fx_to.build_env()
        with mock.patch.object(
            bench.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(
                cmd=["/opt/silvasonic/current/venv/bin/python", "-c", "import soundfile"],
                timeout=30.0,
            ),
        ):
            res_to = bench.check_microphone(
                env_to, collect_inventory(env_to), bench.HardwareExpected()
            )
        assert res_to["status"] == "fail", res_to
        summary_t = str(res_to["summary"])
        assert "\n" not in summary_t, summary_t
        assert "Traceback" not in summary_t, summary_t
        assert "import " not in summary_t, summary_t
        assert "/" not in summary_t, summary_t
        assert "timed out" in summary_t.lower(), summary_t


class TestReview3L4StrictSwitcherValidation:
    """L4: empty checks, unknown check status, or overall=fail must fail as hardware_check."""

    @pytest.mark.parametrize(
        ("label", "overall", "checks"),
        [
            ("empty-checks", "ok", []),
            (
                "unknown-status",
                "ok",
                [
                    {
                        "name": "fan",
                        "status": "mystery",
                        "summary": "unexpected",
                        "remedy": None,
                        "details": {},
                    }
                ],
            ),
            (
                "overall-fail-only",
                "fail",
                [
                    {
                        "name": "bootloader",
                        "status": "ok",
                        "summary": "ok",
                        "remedy": None,
                        "details": {},
                    }
                ],
            ),
        ],
    )
    def test_l4_invalid_or_inconsistent_bench_doc_fails_as_hardware_check_even_rc_zero(
        self,
        tmp_path: Path,
        label: str,
        overall: str,
        checks: list[dict[str, object]],
    ) -> None:
        h = _make_provisioned_harness(tmp_path / label)

        def _fake_bench(cmd: list[str], _timeout_s: float) -> subprocess.CompletedProcess[str]:
            out_idx = cmd.index("--output") + 1
            _write_bench_doc(Path(cmd[out_idx]), overall=overall, checks=checks)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        sw = h.make_switcher()
        sw._cfg.hardware_bench_runner = _fake_bench
        res = sw.first_boot()
        assert res["result"] == "failed", (label, res)
        assert res["failed_check"] == "hardware_check", (label, res)
        assert h.boot_backend.tryboot_armed is False


class TestReview3L5ControllerProfileMatching:
    """L5: ALSA-name-only match follows Controller scoring and returns warn with found USB IDs."""

    def test_l5_name_only_match_returns_warn_with_found_usb_ids(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        # Replace the microphone with a new USB product revision (0869:0399) whose ALSA name
        # still matches ultramic_384_evo's alsa_name_contains ("ultramic").
        fx.add_usb_mic(
            1,
            name="Dodotronic UltraMic 384K EVO at usb-xhci-hcd.0-1, high speed : USB Audio",
            card_id="UltraMic384K",
            usb_id="0869:0399",
            rates="384000",
            channels=1,
        )
        env = fx.build_env()
        res = check_microphone(
            env,
            collect_inventory(env),
            HardwareExpected(microphones_expected=1, microphone_profile="ultramic_384_evo"),
        )
        assert res["status"] == "warn", res
        assert "0869:0399" in res["summary"], res
        assert "0869:0399" in str(res["details"].get("found_devices")), res

    @pytest.mark.parametrize(
        ("expected_profile", "found_usb_id", "found_name"),
        [
            (
                "ultramic_384_evo",
                "0869:0308",
                "Dodotronic UltraMic 192K at usb-xhci-hcd.0-1, high speed : USB Audio",
            ),
            (
                "ultramic_192k",
                "0869:0389",
                "Dodotronic UltraMic 384K EVO at usb-xhci-hcd.0-1, high speed : USB Audio",
            ),
            (
                "ultramic_384_evo",
                "0869:0306",
                "Dodotronic UltraMic 250K at usb-xhci-hcd.0-1, high speed : USB Audio",
            ),
        ],
    )
    def test_m1_wrong_microphone_claimed_by_another_profile_fails(
        self,
        tmp_path: Path,
        expected_profile: str,
        found_usb_id: str,
        found_name: str,
    ) -> None:
        """M1: a device claimed by another profile's exact USB ID must fail, never warn."""
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        fx.add_usb_mic(
            1,
            name=found_name,
            card_id="UltraMic",
            usb_id=found_usb_id,
            rates="384000",
            channels=1,
        )
        env = fx.build_env()
        res = check_microphone(
            env,
            collect_inventory(env),
            HardwareExpected(microphones_expected=1, microphone_profile=expected_profile),
        )
        assert res["status"] == "fail", res
        assert found_usb_id in res["summary"], res


class TestReview3L6ActiveRecordingWorkspaces:
    """L6: judge all workspaces of recording Recorders; a leftover workspace cannot hide silence."""

    def test_l6_silent_active_recorder_beside_older_live_workspace_fails(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        # Case 1: microphone swapped without reboot; alphabetically earlier leftover workspace
        # has sound while the recording Recorder's workspace is silent.
        fx1, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "swapped")
        for d in list(fx1.recorder_run_dir.iterdir()):
            shutil.rmtree(d)
        for d in list(fx1.recorder_data_dir.iterdir()):
            shutil.rmtree(d)
        fx1.set_recorder_status("0869-0389-OLD0000000000001", state="standby")
        fx1.write_segment("a-old-workspace", kind="sine")

        active_id = "0869-0389-NEW0000000000002"
        fx1.set_recorder_status(active_id, state="recording")
        cfg_dir = fx1.data_dir / "silvasonic" / "config" / "recorder"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / f"{active_id}.json").write_text(
            json.dumps({"workspace_name": "z-new-workspace", "stream": {"segment_duration_s": 10}}),
            encoding="utf-8",
        )
        fx1.write_segment("z-new-workspace", kind="constant")

        env1 = fx1.build_env()
        res1 = check_microphone(env1, collect_inventory(env1), HardwareExpected())
        assert res1["status"] == "fail", res1

        # Case 2: two recording workspaces, the alphabetically second is silent -> must fail.
        fx2, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "two-active")
        for d in list(fx2.recorder_run_dir.iterdir()):
            shutil.rmtree(d)
        for d in list(fx2.recorder_data_dir.iterdir()):
            shutil.rmtree(d)
        fx2.set_recorder_status("a-live-mic", state="recording")
        fx2.set_recorder_status("z-silent-mic", state="recording")
        fx2.write_segment("a-live-mic", kind="sine")
        fx2.write_segment("z-silent-mic", kind="constant")

        env2 = fx2.build_env()
        res2 = check_microphone(
            env2, collect_inventory(env2), HardwareExpected(microphones_expected=1)
        )
        assert res2["status"] == "fail", res2


class TestReview3C1NoThermalPolicySwitch:
    """C1: fan check drives cur_state only and never touches thermal_zone0/policy."""

    def test_c1_fan_check_never_writes_thermal_policy(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_fan

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        rpm_path, cur_path, policy_path = fx.set_fan(
            rpm=1100,
            cur_state=1,
            max_state=4,
            policy="step_wise",
            available_policies="step_wise user_space",
        )
        seen_policies: list[str] = []
        seen_states: list[str] = []
        env = fx.build_env()

        def _spy_sleep(secs: float) -> None:
            fx.clock.now += secs
            seen_policies.append(policy_path.read_text(encoding="utf-8").strip())
            state_now = cur_path.read_text(encoding="utf-8").strip()
            seen_states.append(state_now)
            if state_now == "4":
                rpm_path.write_text("4200\n", encoding="utf-8")

        env.sleep = _spy_sleep
        res = check_fan(env, HardwareExpected(fan=True))
        assert res["status"] == "ok", res
        assert seen_states and all(s == "4" for s in seen_states), seen_states
        assert all(p == "step_wise" for p in seen_policies), seen_policies
        assert cur_path.read_text(encoding="utf-8").strip() == "1"
        assert policy_path.read_text(encoding="utf-8").strip() == "step_wise"


class TestReview3M1VcgencmdFallback:
    """M1: sysfs get_throttled first, else vcgencmd get_throttled with strict parse and <=1/s."""

    def test_m1_vcgencmd_fallback_ok_for_inventory_thermal_and_power(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_power, check_thermal
        from silvasonic_hardware.inventory import collect_inventory
        from silvasonic_hardware.io_utils import EXTERNAL_TOOL_PACKAGES

        assert EXTERNAL_TOOL_PACKAGES.get("vcgencmd") == "raspi-utils-core"

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        shutil.rmtree(fx.sys_root / "bus")
        fx.cmd_responses[("vcgencmd", "get_throttled")] = subprocess.CompletedProcess(
            ["vcgencmd", "get_throttled"], 0, "throttled=0x0\n", ""
        )
        env = fx.build_env()
        inv = collect_inventory(env)
        assert inv["throttling"]["raw_hex"] == "0x0", inv["throttling"]
        assert inv["throttling"]["undervoltage_now"] is False
        assert inv["throttling"]["undervoltage_occurred"] is False

        res_th = check_thermal(env)
        assert res_th["status"] == "ok", res_th
        res_pw = check_power(inv, HardwareExpected())
        assert res_pw["status"] == "ok", res_pw

    @pytest.mark.parametrize("sample_hex", ["0x1", "0x50005"])
    def test_m1_vcgencmd_transient_flag_during_load_fails_thermal_and_power(
        self, tmp_path: Path, sample_hex: str
    ) -> None:
        from silvasonic_hardware import bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / sample_hex)
        shutil.rmtree(fx.sys_root / "bus")
        ticks = [0]
        cur_output = ["throttled=0x0\n"]

        def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd == ["vcgencmd", "get_throttled"]:
                return subprocess.CompletedProcess(cmd, 0, cur_output[0], "")
            return subprocess.CompletedProcess(cmd, 1, "", "unmocked")

        fx.cmd_handler = _handler
        env = fx.build_env()
        env.load_runner = None
        env.cpu_count = lambda: 1
        env.load_duration_s = 6.0

        def _tick_sleep(secs: float) -> None:
            ticks[0] += 1
            # First 4 ticks belong to check_fan; raise flag on tick 6 inside check_thermal.
            cur_output[0] = f"throttled={sample_hex}\n" if ticks[0] == 6 else "throttled=0x0\n"
            fx.clock.sleep(secs)

        env.sleep = _tick_sleep
        fake_proc_cls = mock.MagicMock()
        fake_proc_cls.return_value.is_alive.return_value = False
        with mock.patch.object(bench.multiprocessing, "Process", fake_proc_cls):
            doc = bench.run_bench(
                env,
                bench.HardwareExpected(network=(), microphones_expected=0),
                output_path=None,
            )

        by_name = {c["name"]: c for c in doc["checks"]}
        assert by_name["thermal"]["status"] == "fail", by_name["thermal"]
        assert by_name["power"]["status"] == "fail", by_name["power"]

    @pytest.mark.parametrize(
        ("label", "proc"),
        [
            (
                "missing-tool",
                subprocess.CompletedProcess(["vcgencmd", "get_throttled"], 127, "", "not found"),
            ),
            (
                "timeout",
                subprocess.CompletedProcess(["vcgencmd", "get_throttled"], 127, "", "timed out"),
            ),
            (
                "garbage-word",
                subprocess.CompletedProcess(
                    ["vcgencmd", "get_throttled"], 0, "throttled=bogus\n", ""
                ),
            ),
            (
                "bare-hex",
                subprocess.CompletedProcess(["vcgencmd", "get_throttled"], 0, "0x0\n", ""),
            ),
            (
                "trailing-text",
                subprocess.CompletedProcess(
                    ["vcgencmd", "get_throttled"], 0, "throttled=0x0 extra\n", ""
                ),
            ),
            ("empty", subprocess.CompletedProcess(["vcgencmd", "get_throttled"], 0, "", "")),
        ],
    )
    def test_m1_vcgencmd_missing_timeout_or_garbage_warns(
        self, tmp_path: Path, label: str, proc: subprocess.CompletedProcess[str]
    ) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_power, check_thermal
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / label)
        shutil.rmtree(fx.sys_root / "bus")
        fx.cmd_responses[("vcgencmd", "get_throttled")] = proc
        env = fx.build_env()
        inv = collect_inventory(env)
        assert inv["throttling"]["raw_hex"] is None
        assert check_thermal(env)["status"] == "warn"
        assert check_power(inv, HardwareExpected())["status"] == "warn"

    def test_m1_vcgencmd_rate_limited_to_at_most_one_subprocess_per_second(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware.inventory import read_throttled_raw

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        shutil.rmtree(fx.sys_root / "bus")
        call_times: list[float] = []

        def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd == ["vcgencmd", "get_throttled"]:
                call_times.append(fx.clock.now)
                return subprocess.CompletedProcess(cmd, 0, "throttled=0x0\n", "")
            return subprocess.CompletedProcess(cmd, 1, "", "")

        fx.cmd_handler = _handler
        env = fx.build_env()
        for _ in range(8):
            assert read_throttled_raw(env) == 0
            fx.clock.now += 0.5

        # Across 8 calls spanning 4.0 s at 0.5 s intervals, at most 1 call per 1.0 s.
        assert 1 <= len(call_times) <= 4, call_times
        for prev_t, next_t in itertools.pairwise(call_times):
            assert next_t - prev_t >= 1.0, call_times


class TestReview3E1ExplicitExpectedFromErrors:
    """E1: explicit --expected-from with missing/unreadable file errors before running checks."""

    def test_e1_missing_expected_from_errors_without_running_bench(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from silvasonic_hardware import cli as hw_cli

        missing = tmp_path / "does-not-exist.json"
        with mock.patch.object(hw_cli, "run_bench") as spy_bench:
            rc = hw_cli.main(
                [
                    "--data-dir",
                    str(tmp_path),
                    "bench",
                    "--no-systemd-run",
                    "--expected-from",
                    str(missing),
                ]
            )
        assert rc == hw_cli.EXIT_FAIL
        assert spy_bench.call_count == 0
        captured = capsys.readouterr()
        assert "cannot read hardware expectations" in captured.err.lower()

        # Meanwhile, an existing mark without hardware_expected still resolves to R4 defaults.
        mark = tmp_path / "provisioned.json"
        mark.write_text(
            json.dumps({"schema_version": 1, "microphones_expected": 2, "state": "pending"}),
            encoding="utf-8",
        )
        exp, src = hw_cli._resolve_expected(
            mark, data_dir=tmp_path, out_path=tmp_path / "hardware-check.json"
        )
        assert src == "provisioned.json"
        assert exp.ram_gib_min == 4
        assert exp.fan is True
        assert exp.microphones_expected == 2


class TestReview4L1PoeWordingAndL2ClosingRead:
    """Follow-up fixes for review_1 of the R11 fix round (L1, L2, L4)."""

    def test_l1_poe_power_summary_says_reported_not_negotiated(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_power
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        fx.set_board(max_current_ma=3000, usb_max_current_enable=False)
        inv = collect_inventory(fx.build_env())
        res = check_power(inv, HardwareExpected(power="poe"))
        assert res["status"] == "ok", res
        assert "3000 mA reported" in res["summary"], res
        assert "negotiated" not in res["summary"].lower(), res

    def test_l2_flag_raised_in_last_second_of_load_is_caught(self, tmp_path: Path) -> None:
        from silvasonic_hardware import bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        shutil.rmtree(fx.sys_root / "bus")
        now_s = [0.0]
        vc_call_times: list[float] = []

        def _advancing_monotonic() -> float:
            # 2 ms drift per clock read mirrors real loop overhead so the final poll
            # falls < 1.0 s before the 30.0 s load end.
            now_s[0] += 0.002
            return now_s[0]

        def _sleep(secs: float) -> None:
            now_s[0] += secs

        def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd == ["vcgencmd", "get_throttled"]:
                vc_call_times.append(now_s[0])
                # Raise flag at 29.6 s into the 30 s load: strictly after the final
                # in-loop poll (~29.2 s) and < 1.0 s before the loop ends at ~30.0 s.
                load_start = vc_call_times[0] if vc_call_times else 0.0
                val = "0x50005" if (now_s[0] - load_start) >= 29.6 else "0x0"
                return subprocess.CompletedProcess(cmd, 0, f"throttled={val}\n", "")
            return subprocess.CompletedProcess(cmd, 1, "", "unmocked")

        fx.cmd_handler = _handler
        env = fx.build_env()
        env.monotonic = _advancing_monotonic
        env.sleep = _sleep
        env.load_runner = None
        env.cpu_count = lambda: 1
        env.load_duration_s = 30.0

        fake_proc_cls = mock.MagicMock()
        fake_proc_cls.return_value.is_alive.return_value = False
        with mock.patch.object(bench.multiprocessing, "Process", fake_proc_cls):
            doc = bench.run_bench(
                env,
                bench.HardwareExpected(fan=False, network=(), microphones_expected=0),
                output_path=None,
            )

        by_name = {c["name"]: c for c in doc["checks"]}
        assert by_name["thermal"]["status"] == "fail", by_name["thermal"]
        assert by_name["power"]["status"] == "fail", by_name["power"]
        for prev_t, next_t in itertools.pairwise(vc_call_times):
            assert next_t - prev_t >= 1.0, vc_call_times

    def test_l4_standby_recorder_workspace_with_config_is_not_judged(self, tmp_path: Path) -> None:
        """L4: a standby Recorder's configured workspace must not fail or inflate required count."""
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        for d in list(fx.recorder_run_dir.iterdir()):
            shutil.rmtree(d)
        for d in list(fx.recorder_data_dir.iterdir()):
            shutil.rmtree(d)

        cfg_dir = fx.data_dir / "silvasonic" / "config" / "recorder"
        cfg_dir.mkdir(parents=True, exist_ok=True)

        # Standby Recorder with an explicit config pointing at a-old-workspace (silent!).
        standby_id = "0869-0389-OLD0000000000001"
        fx.set_recorder_status(standby_id, state="standby")
        (cfg_dir / f"{standby_id}.json").write_text(
            json.dumps({"workspace_name": "a-old-workspace"}),
            encoding="utf-8",
        )
        fx.write_segment("a-old-workspace", kind="constant")

        # Active recording Recorder with config pointing at z-new-workspace (healthy sine).
        active_id = "0869-0389-NEW0000000000002"
        fx.set_recorder_status(active_id, state="recording")
        (cfg_dir / f"{active_id}.json").write_text(
            json.dumps({"workspace_name": "z-new-workspace"}),
            encoding="utf-8",
        )
        fx.write_segment("z-new-workspace", kind="sine")

        env = fx.build_env()
        res = check_microphone(
            env, collect_inventory(env), HardwareExpected(microphones_expected=1)
        )
        assert res["status"] == "ok", res
        assert len(res["details"]["segments"]) == 1

    def test_l4_vcgencmd_default_runner_uses_short_timeout_and_catches_timeout_expired(
        self,
    ) -> None:
        """L4: default_cmd_runner passes 2.0 s timeout for vcgencmd and handles TimeoutExpired."""
        from silvasonic_hardware import io_utils

        seen_timeouts: list[float | None] = []

        def _fake_run(
            cmd: list[str],
            *,
            capture_output: bool,
            text: bool,
            check: bool,
            timeout: float,
        ) -> subprocess.CompletedProcess[str]:
            _ = (capture_output, text, check)
            seen_timeouts.append(timeout)
            return subprocess.CompletedProcess(cmd, 0, "throttled=0x0\n", "")

        with mock.patch.object(io_utils.subprocess, "run", side_effect=_fake_run):
            res_ok = io_utils.default_cmd_runner(["vcgencmd", "get_throttled"])
        assert res_ok.returncode == 0
        assert seen_timeouts == [2.0], seen_timeouts

        with mock.patch.object(
            io_utils.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["vcgencmd", "get_throttled"], 2.0),
        ):
            res_to = io_utils.default_cmd_runner(["vcgencmd", "get_throttled"])
        assert res_to.returncode == 127
        assert res_to.stdout == ""
