"""Red-first reproduction and mutation-killing tests for hw1 review_2 findings."""

from __future__ import annotations

import json
import math
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np
import pytest
import soundfile as sf

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SLOT_ROOT = _REPO_ROOT / "deploy" / "slot"
_LIBEXEC = _SLOT_ROOT / "usr" / "local" / "libexec"
if str(_LIBEXEC) not in sys.path:
    sys.path.insert(0, str(_LIBEXEC))

from tests.unit.test_hardware_check import (  # noqa: E402
    BoardFixture,
    _make_pi5_4gb_sd_with_fan,
)

pytestmark = pytest.mark.unit

_TEST_USB_SERIAL = "24F3190361B2C4D5"
_TEST_INSTANCE_ID = f"0869-0389-{_TEST_USB_SERIAL}"


def _with_realistic_recorder_instance(tmp_path: Path) -> BoardFixture:
    fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
    for d in list(fx.recorder_run_dir.iterdir()):
        shutil.rmtree(d)
    for d in list(fx.recorder_data_dir.iterdir()):
        shutil.rmtree(d)
    fx.set_recorder_status(_TEST_INSTANCE_ID, segments_promoted=3, frames_dropped=0)
    fx.write_segment(_TEST_INSTANCE_ID, kind="sine")
    return fx


class TestReview2M1MicrophoneSerialPrivacy:
    """M1: full USB microphone serial must never appear in hardware-check.json or status lines."""

    def test_m1_no_microphone_serial_in_passing_bench_file(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx = _with_realistic_recorder_instance(tmp_path)
        out = fx.data_dir / "update" / "hardware-check.json"
        doc = run_bench(fx.build_env(), HardwareExpected(), output_path=out)
        assert doc["overall"] == "ok", doc["checks"]
        assert _TEST_USB_SERIAL not in out.read_text(encoding="utf-8")

    def test_m1_no_microphone_serial_in_failing_status_lines(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import (
            HardwareExpected,
            format_hardware_check_lines,
            run_bench,
        )

        fx = _with_realistic_recorder_instance(tmp_path)

        def _drop_frames(dur: float, _stop: Any) -> None:
            fx.clock.sleep(dur)
            fx.set_recorder_status(_TEST_INSTANCE_ID, segments_promoted=6, frames_dropped=5)

        out = fx.data_dir / "update" / "hardware-check.json"
        doc = run_bench(
            fx.build_env(load_runner=_drop_frames),
            HardwareExpected(),
            output_path=out,
        )
        assert doc["overall"] == "fail"
        lines = format_hardware_check_lines(doc)
        assert lines
        assert _TEST_USB_SERIAL not in out.read_text(encoding="utf-8")
        assert _TEST_USB_SERIAL not in "\n".join(f"{k}: {v}" for k, v in lines)


class TestReview2M2TransientThrottlingFlags:
    """M2: throttling/undervoltage flags raised and cleared during load must fail both checks."""

    def test_m2_flag_raised_and_cleared_during_load_fails_thermal(self, tmp_path: Path) -> None:
        from silvasonic_hardware import bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        env = fx.build_env()
        env.load_runner = None
        env.cpu_count = lambda: 1
        env.load_duration_s = 6.0
        ticks = [0]

        def _tick_sleep(secs: float) -> None:
            ticks[0] += 1
            fx.set_throttled(0x50005 if ticks[0] == 2 else 0x0)
            fx.clock.sleep(secs)

        env.sleep = _tick_sleep
        fake_proc_cls = mock.MagicMock()
        fake_proc_cls.return_value.is_alive.return_value = False
        with mock.patch.object(bench.multiprocessing, "Process", fake_proc_cls):
            res = bench.check_thermal(env)

        assert ticks[0] >= 3
        assert res["status"] == "fail", res

    def test_m2_flag_raised_and_cleared_during_load_also_fails_power_in_run_bench(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware import bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        env = fx.build_env()
        env.load_runner = None
        env.cpu_count = lambda: 1
        env.load_duration_s = 6.0
        ticks = [0]

        def _tick_sleep(secs: float) -> None:
            ticks[0] += 1
            # First 4 ticks belong to check_fan; raise undervoltage during check_thermal
            # (tick 6), then clear back to 0 before the load finishes.
            fx.set_throttled(0x50005 if ticks[0] == 6 else 0x0)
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


class TestReview2M3MutationKillers:
    """M3: kill all eight surviving mutations listed in review_2."""

    def test_m3_fan_blocked_at_zero_rpm_fails(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_fan

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        rpm_path, _, _ = fx.set_fan(rpm=0, cur_state=1, max_state=4)
        env = fx.build_env()
        # Keep RPM stuck at 0 even when cur_state is set to max_state.
        env.sleep = lambda s: setattr(fx.clock, "now", fx.clock.now + s)
        res = check_fan(env, HardwareExpected(fan=True))
        assert rpm_path.read_text(encoding="utf-8").strip() == "0"
        assert res["status"] == "fail", res

    def test_m3_fan_fixed_at_3000_rpm_without_rising_fails(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_fan

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        fx.set_fan(rpm=3000, cur_state=1, max_state=4)
        env = fx.build_env()
        env.sleep = lambda s: setattr(fx.clock, "now", fx.clock.now + s)
        res = check_fan(env, HardwareExpected(fan=True))
        assert res["status"] == "fail", res

    def test_m3_fan_rising_only_to_1900_rpm_fails(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_fan

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        rpm_path, cur_path, _ = fx.set_fan(rpm=1000, cur_state=1, max_state=4)
        env = fx.build_env()

        def _slow_fan_sleep(secs: float) -> None:
            fx.clock.now += secs
            if cur_path.read_text(encoding="utf-8").strip() == "4":
                rpm_path.write_text("1900\n", encoding="utf-8")

        env.sleep = _slow_fan_sleep
        res = check_fan(env, HardwareExpected(fan=True))
        assert res["status"] == "fail", res

    def test_m3_undervoltage_caused_by_bench_itself_fails_power_check(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        fx.set_throttled(0x0)

        def _cause_uv_during_load(dur: float, _stop: Any) -> None:
            fx.clock.sleep(dur)
            fx.set_throttled(0x50005)

        doc = run_bench(
            fx.build_env(load_runner=_cause_uv_during_load),
            HardwareExpected(network=(), microphones_expected=0),
            output_path=None,
        )
        by_name = {c["name"]: c for c in doc["checks"]}
        assert by_name["power"]["status"] == "fail", by_name["power"]

    def test_m3_one_of_two_expected_microphones_missing_from_usb_fails(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        env = fx.build_env()
        # Only 1 USB audio capture device is connected, but 2 are expected.
        res = check_microphone(
            env, collect_inventory(env), HardwareExpected(microphones_expected=2)
        )
        assert res["status"] == "fail", res
        assert "found 1" in res["summary"].lower()

    def test_m3_thermal_exact_80_0_c_fails_and_79_9_c_passes(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import check_thermal

        fx_fail = BoardFixture(tmp_path / "at_80")
        fx_fail.init_dirs()
        temp_fail = fx_fail.set_thermal_only(temp_c=45.0)
        fx_fail.set_throttled(0x0)

        def _heat_to_80(dur: float, _stop: Any) -> None:
            fx_fail.clock.sleep(dur)
            temp_fail.write_text("80000\n", encoding="utf-8")

        res_fail = check_thermal(fx_fail.build_env(load_runner=_heat_to_80))
        assert res_fail["status"] == "fail", res_fail

        fx_ok = BoardFixture(tmp_path / "below_80")
        fx_ok.init_dirs()
        temp_ok = fx_ok.set_thermal_only(temp_c=45.0)
        fx_ok.set_throttled(0x0)

        def _heat_to_79_9(dur: float, _stop: Any) -> None:
            fx_ok.clock.sleep(dur)
            temp_ok.write_text("79900\n", encoding="utf-8")

        res_ok = check_thermal(fx_ok.build_env(load_runner=_heat_to_79_9))
        assert res_ok["status"] == "ok", res_ok

    def test_m3_network_activates_disconnected_interface_via_nmcli_dev_connect(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_network

        fx = BoardFixture(tmp_path)
        fx.init_dirs()
        fx.add_net_iface("wlan0", kind="wifi", carrier=False, speed_mbps=None)

        connect_calls: list[list[str]] = []
        connected = False

        def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            nonlocal connected
            if cmd[:1] == ["nmcli"] and "connect" in cmd:
                connect_calls.append(cmd)
                connected = True
                return subprocess.CompletedProcess(cmd, 0, "activated\n", "")
            if cmd[:1] == ["nmcli"] and "status" in cmd:
                state = "connected" if connected else "disconnected"
                return subprocess.CompletedProcess(cmd, 0, f"wlan0:wifi:{state}\n", "")
            if cmd[:4] == ["ip", "-j", "addr", "show"]:
                if not connected:
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")
                payload = [
                    {
                        "ifname": "wlan0",
                        "addr_info": [
                            {"family": "inet", "local": "198.51.100.77", "scope": "global"}
                        ],
                    }
                ]
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        fx.cmd_handler = _handler
        res = check_network(fx.build_env(), HardwareExpected(network=("wifi",)))
        assert res["status"] == "ok", res
        assert any("dev" in c and "connect" in c and "wlan0" in c for c in connect_calls), (
            f"expected nmcli dev connect wlan0 call, got {connect_calls}"
        )

    def test_m3_check_medium_calls_set_idle_io_priority(self, tmp_path: Path) -> None:
        from silvasonic_hardware import bench
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        env = fx.build_env()
        inv = collect_inventory(env)
        with mock.patch.object(bench, "set_idle_io_priority") as spy_io:
            res = bench.check_medium(env, inv, bench.HardwareExpected(medium="sd"))
        assert res["status"] == "ok", res
        assert spy_io.call_count == 1


class TestReview2L1ToL4AndL6L8L9:
    """L1-L4, L6, L8 (CLI), L9: remaining hardware findings from review_2."""

    def test_l1_sighup_restores_fan_state(self, tmp_path: Path) -> None:
        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        policy = fx.sys_root / "class" / "thermal" / "thermal_zone0" / "policy"
        cur_state = fx.sys_root / "class" / "thermal" / "cooling_device0" / "cur_state"
        ready_marker = tmp_path / "fan_started"
        script = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGHUP, signal.SIG_DFL)\n"
            f"sys.path.insert(0, {str(_LIBEXEC)!r})\n"
            "from pathlib import Path\n"
            "from silvasonic_hardware.bench import HardwareExpected, run_bench\n"
            "from silvasonic_hardware.io_utils import HardwareEnvironment\n"
            f"ready = Path({str(ready_marker)!r})\n"
            "def slow_sleep(s):\n"
            "    ready.write_text('1')\n"
            "    time.sleep(min(s, 0.5))\n"
            "env = HardwareEnvironment(\n"
            f"    dt_root=Path({str(fx.dt_root)!r}),\n"
            f"    proc_root=Path({str(fx.proc_root)!r}),\n"
            f"    sys_root=Path({str(fx.sys_root)!r}),\n"
            f"    data_dir=Path({str(fx.data_dir)!r}),\n"
            f"    run_dir=Path({str(fx.run_dir)!r}),\n"
            f"    recorder_run_dir=Path({str(fx.recorder_run_dir)!r}),\n"
            f"    recorder_data_dir=Path({str(fx.recorder_data_dir)!r}),\n"
            f"    profiles_dir=Path({str(_REPO_ROOT / 'config' / 'profiles')!r}),\n"
            "    sleep=slow_sleep,\n"
            "    fan_sample_count=40,\n"
            "    fan_sample_interval_s=0.5,\n"
            "    mem_test_max_mib=1,\n"
            "    medium_test_mib=1,\n"
            "    medium_chunk_mib=1,\n"
            "    load_runner=lambda _d, _s: None,\n"
            ")\n"
            "run_bench(\n"
            "    env,\n"
            "    HardwareExpected(fan=True, network=(), microphones_expected=0),\n"
            "    output_path=None,\n"
            "    install_signal_handlers=True,\n"
            ")\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not ready_marker.exists() and time.monotonic() < deadline:
                assert proc.poll() is None, proc.communicate()
                time.sleep(0.05)
            assert ready_marker.exists(), "child never entered fan check"
            assert policy.read_text(encoding="utf-8").strip() == "step_wise"
            assert cur_state.read_text(encoding="utf-8").strip() == "4"
            proc.send_signal(signal.SIGHUP)
            proc.communicate(timeout=10.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=5.0)

        assert proc.returncode == 0
        assert cur_state.read_text(encoding="utf-8").strip() == "1"
        assert policy.read_text(encoding="utf-8").strip() == "step_wise"

    def test_l2_stuck_stereo_channels_different_offsets_and_one_dead_channel_fail(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        # Case 1: two constant channels with different DC offsets.
        fx1, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "both_stuck")
        seg1 = next(fx1.recorder_data_dir.rglob("*.flac"))
        sf.write(
            str(seg1),
            np.tile(np.array([[0.0, 0.01]], dtype=np.float32), (9600, 1)),
            48000,
            subtype="PCM_16",
        )
        env1 = fx1.build_env()
        res1 = check_microphone(env1, collect_inventory(env1), HardwareExpected())
        assert res1["status"] == "fail", res1

        # Case 2: one dead constant channel beside one live sine channel.
        fx2, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "one_dead")
        seg2 = next(fx2.recorder_data_dir.rglob("*.flac"))
        t = np.arange(9600, dtype=np.float32) / 48000.0
        live = 0.25 * np.sin(2.0 * math.pi * 1000.0 * t)
        dead = np.zeros_like(live)
        stereo = np.column_stack([dead, live])
        sf.write(str(seg2), stereo, 48000, subtype="PCM_16")
        env2 = fx2.build_env()
        res2 = check_microphone(env2, collect_inventory(env2), HardwareExpected())
        assert res2["status"] == "fail", res2

    def test_l3_clock_step_waits_bounded_for_newly_promoted_segment(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        new_btime = fx.btime + 86400
        fx.set_stat_btime(new_btime)

        env = fx.build_env()
        sleeps = [0]

        def _sleep_and_promote(secs: float) -> None:
            sleeps[0] += 1
            fx.clock.sleep(secs)
            if sleeps[0] == 3:
                # Recorder promotes a fresh segment stamped after the NTP step.
                fx.write_segment(
                    filename="20261230T120000Z_11223344_00000002.flac",
                    kind="sine",
                    mtime=float(new_btime + 10),
                )

        env.sleep = _sleep_and_promote
        res = check_microphone(env, collect_inventory(env), HardwareExpected())
        assert res["status"] == "ok", res
        assert sleeps[0] == 3

    def test_l4_shared_150s_active_budget_caps_slow_read_and_names_medium(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        env = fx.build_env()
        env.medium_test_mib = 8
        env.medium_chunk_mib = 1

        # Simulate a slow storage medium: each read call advances the fake clock by 25 s,
        # and each write call by 5 s (write 40 s + slow read 100 s + 30 s thermal load = 170 s
        # without a shared 150 s active budget across medium + thermal + mic + recorder wait).
        orig_read = os.read
        orig_write = os.write

        def _slow_write(fd: int, data: Any) -> int:
            res = orig_write(fd, data)
            if len(data) >= 1024 * 1024:
                fx.clock.now += 5.0
            return res

        def _slow_read(fd: int, n: int) -> bytes:
            data = orig_read(fd, n)
            if n >= 1024 * 1024:
                fx.clock.now += 25.0
            return data

        out = fx.data_dir / "update" / "hardware-check.json"
        with (
            mock.patch("silvasonic_hardware.bench.os.write", side_effect=_slow_write),
            mock.patch("silvasonic_hardware.bench.os.read", side_effect=_slow_read),
        ):
            doc = run_bench(
                env,
                HardwareExpected(network=(), microphones_expected=1),
                output_path=out,
            )

        by_name = {c["name"]: c for c in doc["checks"]}
        assert by_name["medium"]["status"] == "fail", by_name["medium"]
        assert doc["duration_s"] <= 150.0, doc

    def test_l6_unreadable_inventory_lists_are_null_not_empty(self, tmp_path: Path) -> None:
        from silvasonic_hardware.inventory import collect_inventory

        fx = BoardFixture(tmp_path / "missing")
        env = fx.build_env()
        doc = collect_inventory(env)

        assert doc["nvme_devices"] is None
        assert doc["network_interfaces"] is None
        assert doc["audio_devices"] is None
        assert doc["other_silvasonic_media"] is None

    def test_l8_manual_bench_systemd_run_command_sets_lowest_weights(self, tmp_path: Path) -> None:
        from silvasonic_hardware.cli import build_bench_systemd_run_cmd

        cmd = build_bench_systemd_run_cmd(
            hardware_bin=Path("/usr/local/sbin/silvasonic-hardware"),
            data_dir=Path("/data"),
            run_dir=Path("/run/silvasonic-hardware"),
            output=Path("/data/update/hardware-check.json"),
            expected_from=None,
            as_json=False,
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
        sep_idx = cmd.index("--")
        inner = cmd[sep_idx + 1 :]
        assert inner[0] == "/usr/local/sbin/silvasonic-hardware"
        assert "bench" in inner
        assert "--no-systemd-run" in inner

    def test_l9_clipping_threshold_edge_0_1_percent(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        # 10000 samples at 48 kHz: 5 samples at 1.0 = 0.05 % (< 0.1 %) -> ok.
        fx_ok, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "below_clip_edge")
        seg_ok = next(fx_ok.recorder_data_dir.rglob("*.flac"))
        t = np.arange(10000, dtype=np.float32) / 48000.0
        sig_ok = 0.25 * np.sin(2.0 * math.pi * 1000.0 * t)
        sig_ok[:5] = 1.0
        sf.write(str(seg_ok), sig_ok, 48000, subtype="PCM_16")
        env_ok = fx_ok.build_env()
        res_ok = check_microphone(env_ok, collect_inventory(env_ok), HardwareExpected())
        assert res_ok["status"] == "ok", res_ok

        # 15 samples at 1.0 = 0.15 % (>= 0.1 %) -> warn.
        fx_warn, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "above_clip_edge")
        seg_warn = next(fx_warn.recorder_data_dir.rglob("*.flac"))
        sig_warn = 0.25 * np.sin(2.0 * math.pi * 1000.0 * t)
        sig_warn[:15] = 1.0
        sf.write(str(seg_warn), sig_warn, 48000, subtype="PCM_16")
        env_warn = fx_warn.build_env()
        res_warn = check_microphone(env_warn, collect_inventory(env_warn), HardwareExpected())
        assert res_warn["status"] == "warn", res_warn
