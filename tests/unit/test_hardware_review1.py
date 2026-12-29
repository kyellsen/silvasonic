"""Regression and mutation-killing tests for review_1 findings M1-M3 and L1-L6."""

from __future__ import annotations

import datetime as dt
import json
import mmap
import multiprocessing
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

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


class TestM1HandRunKeepsExpectations:
    """M1: manual bench on an accepted station without provisioned.json keeps expectations."""

    def test_hand_run_on_accepted_station_keeps_expectations(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from silvasonic_hardware import cli

        # Fanless PoE station with Wi-Fi only and 0 microphones.
        fx = BoardFixture(tmp_path)
        fx.init_dirs()
        fx.set_board(
            bootloader_date="2025-05-08",
            max_current_ma=3000,
            usb_max_current_enable=False,
        )
        fx.set_memory(total_mib=4000, available_mib=3000)
        fx.add_block_device("mmcblk0", is_boot=True)
        fx.add_net_iface("wlan0", kind="wifi", carrier=True, speed_mbps=None)
        fx.set_thermal_only(temp_c=45.0)
        fx.set_throttled(0)
        fx.cmd_responses[("nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "dev", "status")] = (
            subprocess.CompletedProcess([], 0, "wlan0:wifi:connected\n", "")
        )

        mark_path = fx.data_dir / "update" / "provisioned.json"
        mark_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "microphones_expected": 0,
                    "state": "pending",
                    "hardware_expected": {
                        "ram_gib_min": 4,
                        "fan": False,
                        "medium": "sd",
                        "network": ["wifi"],
                        "power": "poe",
                        "microphone_profile": None,
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        out_path = fx.data_dir / "update" / "hardware-check.json"

        monkeypatch.setattr(cli, "build_default_environment", lambda **_kw: fx.build_env())

        # 1. First run (during first boot, provisioned.json present) passes.
        rc1 = cli.main(["--data-dir", str(fx.data_dir), "bench", "--output", str(out_path)])
        assert rc1 == 0
        first_doc = json.loads(out_path.read_text(encoding="utf-8"))
        assert first_doc["overall"] == "ok"
        assert first_doc["expected_source"] == "provisioned.json"

        # 2. Station is accepted -> slot B commit removes provisioned.json.
        mark_path.unlink()
        capsys.readouterr()

        # 3. Operator runs `silvasonic-hardware bench` over SSH -> must keep prior expectations.
        rc2 = cli.main(["--data-dir", str(fx.data_dir), "bench", "--output", str(out_path)])
        captured = capsys.readouterr()
        assert rc2 == 0, captured.out + captured.err
        second_doc = json.loads(out_path.read_text(encoding="utf-8"))
        assert second_doc["overall"] == "ok", second_doc["checks"]
        assert second_doc["expected"]["fan"] is False
        assert second_doc["expected"]["power"] == "poe"
        assert second_doc["expected"]["network"] == ["wifi"]
        assert second_doc["expected"]["microphones_expected"] == 0
        assert second_doc["expected_source"] == "hardware-check.json"
        assert "hardware-check.json" in captured.out


class TestM2RecordingContinuityAndFreshHeartbeat:
    """M2: frozen segments_promoted and late heartbeat drops must fail recording check."""

    def test_no_segment_promoted_during_bench_fails(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        start_wall = fx.now_utc.timestamp()

        def _advance_clock_only(dur: float, _stop: Any) -> None:
            fx.clock.sleep(dur)
            # Heartbeat stays fresh, but segments_promoted is frozen at 3 across 30 s!
            fx.now_utc = dt.datetime.fromtimestamp(start_wall + 40.0, tz=dt.UTC)
            fx.set_recorder_status(segments_promoted=3, frames_dropped=0)

        env = fx.build_env(load_runner=_advance_clock_only)
        res = run_bench(
            env,
            HardwareExpected(
                ram_gib_min=4,
                fan=True,
                medium="sd",
                network=("ethernet",),
                power="supply",
                microphone_profile="ultramic_384_evo",
                microphones_expected=1,
            ),
            output_path=fx.data_dir / "update" / "hardware-check.json",
        )
        by_name = {c["name"]: c for c in res["checks"]}
        assert by_name["recording"]["status"] == "fail", by_name["recording"]

    def test_late_heartbeat_drop_caught_by_waiting_for_fresh_status(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        base_wall = fx.now_utc.timestamp()
        # Keep status.json at old timestamp until 3 seconds after active checks finish.
        load_done_mono: list[float] = []

        def _load_without_immediate_flush(dur: float, _stop: Any) -> None:
            fx.clock.sleep(dur)
            fx.now_utc = dt.datetime.fromtimestamp(base_wall + 35.0, tz=dt.UTC)
            load_done_mono.append(fx.clock.now)
            # status.json still carries the pre-load timestamp (no drop yet).

        orig_on_sleep = fx.clock.on_sleep

        def _sleep_and_flush_heartbeat(secs: float) -> None:
            if orig_on_sleep is not None:
                orig_on_sleep(secs)
            if load_done_mono and fx.clock.now >= load_done_mono[0] + 3.0:
                fx.now_utc = dt.datetime.fromtimestamp(base_wall + 39.0, tz=dt.UTC)
                fx.set_recorder_status(segments_promoted=6, frames_dropped=64)

        fx.clock.on_sleep = _sleep_and_flush_heartbeat
        env = fx.build_env(load_runner=_load_without_immediate_flush)
        res = run_bench(
            env,
            HardwareExpected(
                ram_gib_min=4,
                fan=True,
                medium="sd",
                network=("ethernet",),
                power="supply",
                microphone_profile="ultramic_384_evo",
                microphones_expected=1,
            ),
            output_path=fx.data_dir / "update" / "hardware-check.json",
        )
        by_name = {c["name"]: c for c in res["checks"]}
        assert by_name["recording"]["status"] == "fail", by_name["recording"]
        assert "dropped" in by_name["recording"]["summary"].lower()

    def test_stale_recorder_status_fails(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        base_wall = fx.now_utc.timestamp()

        def _load_and_hang_recorder(dur: float, _stop: Any) -> None:
            fx.clock.sleep(dur)
            # Wall clock moves ahead, but Recorder never writes another heartbeat.
            fx.now_utc = dt.datetime.fromtimestamp(base_wall + 40.0, tz=dt.UTC)

        env = fx.build_env(load_runner=_load_and_hang_recorder)
        res = run_bench(
            env,
            HardwareExpected(
                ram_gib_min=4,
                fan=True,
                medium="sd",
                network=("ethernet",),
                power="supply",
                microphone_profile="ultramic_384_evo",
                microphones_expected=1,
            ),
            output_path=fx.data_dir / "update" / "hardware-check.json",
        )
        by_name = {c["name"]: c for c in res["checks"]}
        assert by_name["recording"]["status"] == "fail", by_name["recording"]
        assert "stale" in by_name["recording"]["summary"].lower()


class TestL1ToL6Findings:
    """L1-L6: mic segments, slow read, unreadable flags, MAC leak, fork SIGTERM, unlink."""

    def test_l1_two_mics_one_segment_fails(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        fx.add_usb_mic(
            2,
            name="Dodotronic UltraMic 384K EVO at usb-xhci-hcd.0-2, high speed : USB Audio",
            card_id="UltraMic384K_2",
            usb_id="0869:0389",
            rates="384000",
            channels=1,
        )
        # Only workspace mic0 has a promoted segment; mic1 has none.
        env = fx.build_env()
        res = check_microphone(
            env,
            collect_inventory(env),
            HardwareExpected(microphones_expected=2, microphone_profile="ultramic_384_evo"),
        )
        assert res["status"] == "fail", res
        assert "1" in res["summary"] and "2" in res["summary"]

    def test_l2_slow_read_is_not_called_corruption(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_medium
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        # 8 monotonic calls during 2-chunk write (0.07 s -> 28.6 MiB/s), then 40 s slow read.
        ticks = iter([0.0, 0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.07, 10.0, 50.0, 50.0])
        env = fx.build_env()
        env.monotonic = lambda: next(ticks, 50.0)
        res = check_medium(env, collect_inventory(env), HardwareExpected(medium="sd"))
        assert "corruption" not in res["summary"].lower(), res
        assert "mismatch" not in res["summary"].lower(), res
        assert res["status"] == "ok", res

        # Even when a hung read exceeds the safety cap, it reports timeout, never corruption.
        ticks_hang = iter([0.0, 0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.07, 10.0, 100.0, 100.0])
        env.monotonic = lambda: next(ticks_hang, 100.0)
        res_hang = check_medium(env, collect_inventory(env), HardwareExpected(medium="sd"))
        assert res_hang["status"] == "fail", res_hang
        assert "timed out" in res_hang["summary"].lower(), res_hang
        assert "corruption" not in res_hang["summary"].lower(), res_hang
        assert "corruption" not in (res_hang.get("remedy") or "").lower(), res_hang

    def test_l3_unreadable_flags_warn_instead_of_ok(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_power, check_thermal
        from silvasonic_hardware.inventory import collect_inventory

        fx = BoardFixture(tmp_path)
        fx.init_dirs()
        fx.set_board(max_current_ma=5000, usb_max_current_enable=True)
        fx.set_thermal_only(temp_c=45.0)
        # Deliberately omit both get_throttled and rpi_volt.
        env = fx.build_env()
        inv = collect_inventory(env)

        res_pwr_supply = check_power(inv, HardwareExpected(power="supply"))
        assert res_pwr_supply["status"] == "warn", res_pwr_supply

        res_pwr_poe = check_power(inv, HardwareExpected(power="poe"))
        assert res_pwr_poe["status"] == "warn", res_pwr_poe

        res_therm = check_thermal(env)
        assert res_therm["status"] == "warn", res_therm

    def test_l4_usb_nic_name_does_not_leak_mac(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, run_bench
        from silvasonic_hardware.inventory import run_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        # Replace eth0 with predictable USB-NIC name embedding MAC 02:42:ac:11:00:02.
        eth0_dir = fx.sys_root / "class" / "net" / "eth0"
        for p in sorted(eth0_dir.rglob("*"), reverse=True):
            p.unlink() if p.is_file() else p.rmdir()
        eth0_dir.rmdir()
        mac_iface = "enx0242ac110002"
        fx.add_net_iface(mac_iface, kind="ethernet", carrier=True, speed_mbps=1000)
        fx.cmd_responses[("nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "dev", "status")] = (
            subprocess.CompletedProcess([], 0, f"{mac_iface}:ethernet:connected\n", "")
        )

        env = fx.build_env()
        inv_path = fx.run_dir / "status.json"
        run_inventory(env, output_path=inv_path)
        assert "0242ac110002" not in inv_path.read_text(encoding="utf-8")

        bench_path = fx.data_dir / "update" / "hardware-check.json"
        run_bench(env, HardwareExpected(network=("ethernet",)), output_path=bench_path)
        assert "0242ac110002" not in bench_path.read_text(encoding="utf-8")

    def test_l5_forked_cpu_workers_exit_promptly_on_sigterm(self, tmp_path: Path) -> None:
        """L5: forked thermal workers reset SIGTERM to SIG_DFL so terminate() stops them fast."""
        from silvasonic_hardware.bench import StopFlag, _run_default_cpu_load

        fx = BoardFixture(tmp_path)
        fx.init_dirs()
        fx.set_thermal_only(temp_c=45.0)
        env = fx.build_env()
        env.cpu_count = lambda: 2
        env.monotonic = time.monotonic
        env.sleep = time.sleep
        env.load_runner = None

        stop = StopFlag()
        prev = signal.getsignal(signal.SIGTERM)
        # Install parent's non-raising StopFlag handler (as run_bench does).
        signal.signal(signal.SIGTERM, stop.handle_signal)
        spawned: list[Any] = []
        try:
            # Force fork context (Debian 13 Python 3.13 default) so workers inherit handlers.
            fork_ctx = multiprocessing.get_context("fork")

            def _tracking_process(*args: Any, **kwargs: Any) -> Any:
                proc = fork_ctx.Process(*args, **kwargs)
                spawned.append(proc)
                return proc

            def _trigger_after_short_delay(secs: float) -> None:
                time.sleep(min(secs, 0.2))
                stop.requested = True

            env.sleep = _trigger_after_short_delay
            with mock.patch(
                "silvasonic_hardware.bench.multiprocessing.Process",
                side_effect=_tracking_process,
            ):
                interrupted = _run_default_cpu_load(env, 15.0, stop, [], [])
        finally:
            signal.signal(signal.SIGTERM, prev)

        assert interrupted is True
        assert len(spawned) == 2
        # Without SIG_DFL reset, workers ignore SIGTERM and get killed with SIGKILL (-9).
        # Checking exitcode == -SIGTERM proves clean SIGTERM exit with zero wall-clock checks (L7).
        for proc in spawned:
            assert not proc.is_alive()
            assert proc.exitcode == -int(signal.SIGTERM), (
                f"worker did not exit on SIGTERM (exitcode={proc.exitcode})"
            )

    def test_l6_medium_sweeps_leftovers_and_unlinks_immediately(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_medium
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        upd_dir = fx.data_dir / "update"
        leftover = upd_dir / ".hwcheck-stale-1234"
        leftover.write_bytes(b"old-partial-file")

        seen_files_during_write: list[list[str]] = []
        orig_fdatasync = os.fdatasync

        def _spy_fdatasync(fd: int) -> None:
            seen_files_during_write.append([p.name for p in upd_dir.glob(".hwcheck-*")])
            orig_fdatasync(fd)

        env = fx.build_env()
        with mock.patch("silvasonic_hardware.bench.os.fdatasync", side_effect=_spy_fdatasync):
            res = check_medium(env, collect_inventory(env), HardwareExpected(medium="sd"))

        assert res["status"] == "ok", res
        assert not leftover.exists(), "stale .hwcheck-* file was not cleaned up"
        assert seen_files_during_write, "fdatasync was not called"
        # File is unlinked right after opening so even SIGKILL leaves nothing on disk.
        assert all(files == [] for files in seen_files_during_write), seen_files_during_write


class TestM3HardwareMutationKillers:
    """M3: direct tests killing every remaining hardware bench mutation."""

    def test_medium_corrupted_readback_fails_and_calls_fadvise_dontneed(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_medium
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        env = fx.build_env()
        inv = collect_inventory(env)

        # 1. Verify POSIX_FADV_DONTNEED is called before read-back.
        fadvise_calls: list[int] = []
        orig_fadvise = getattr(os, "posix_fadvise", None)
        assert orig_fadvise is not None

        def _spy_fadvise(fd: int, offset: int, length: int, advice: int) -> None:
            fadvise_calls.append(advice)
            orig_fadvise(fd, offset, length, advice)

        with mock.patch("silvasonic_hardware.bench.os.posix_fadvise", side_effect=_spy_fadvise):
            res_ok = check_medium(env, inv, HardwareExpected(medium="sd"))
        assert res_ok["status"] == "ok"
        assert os.POSIX_FADV_DONTNEED in fadvise_calls

        # 2. Corrupt one byte on read-back -> MUST fail as corruption/mismatch.
        orig_read = os.read
        corrupted_once = False

        def _corrupt_read(fd: int, n: int) -> bytes:
            nonlocal corrupted_once
            data = orig_read(fd, n)
            if not corrupted_once and len(data) > 10:
                corrupted_once = True
                mut = bytearray(data)
                mut[5] ^= 0xFF
                return bytes(mut)
            return data

        with mock.patch("silvasonic_hardware.bench.os.read", side_effect=_corrupt_read):
            res_bad = check_medium(env, inv, HardwareExpected(medium="sd"))
        assert res_bad["status"] == "fail"
        assert "mismatch" in res_bad["summary"].lower()

    def test_memory_corrupted_block_fails(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_memory
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        env = fx.build_env()
        inv = collect_inventory(env)

        class _FaultyMmap:
            def __init__(self, _fd: int, length: int) -> None:
                self._buf = bytearray(length)
                self._reads = 0

            def __enter__(self) -> _FaultyMmap:
                return self

            def __exit__(self, *_args: Any) -> None:
                return None

            def __setitem__(self, key: slice, value: bytes) -> None:
                self._buf[key] = value

            def __getitem__(self, key: slice) -> bytes:
                data = bytearray(self._buf[key])
                if self._reads == 0 and data:
                    data[0] ^= 0xFF
                self._reads += 1
                return bytes(data)

        with mock.patch.object(mmap, "mmap", _FaultyMmap):
            res = check_memory(env, inv, HardwareExpected(ram_gib_min=4))
        assert res["status"] == "fail"
        assert "bad" in res["summary"].lower()

    def test_real_sigterm_to_child_process_restores_fan_and_governor(self, tmp_path: Path) -> None:
        """M3: real SIGTERM delivered via os.kill restores cur_state and thermal policy."""
        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        cur_state = fx.sys_root / "class" / "thermal" / "cooling_device0" / "cur_state"
        policy = fx.sys_root / "class" / "thermal" / "thermal_zone0" / "policy"
        ready_marker = tmp_path / "fan_active.flag"

        script = (
            "import sys\n"
            f"sys.path.insert(0, {str(_LIBEXEC)!r})\n"
            "from pathlib import Path\n"
            "import time\n"
            "from silvasonic_hardware.bench import HardwareExpected, run_bench\n"
            "from silvasonic_hardware.io_utils import HardwareEnvironment\n"
            f"marker = Path({str(ready_marker)!r})\n"
            "def slow_sleep(s):\n"
            "    marker.write_text('ready', encoding='utf-8')\n"
            "    time.sleep(s)\n"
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
            "    fan_sample_count=20,\n"
            "    fan_sample_interval_s=0.5,\n"
            "    mem_test_max_mib=1,\n"
            "    medium_test_mib=1,\n"
            "    medium_chunk_mib=1,\n"
            "    load_runner=lambda _d, _s: None,\n"
            ")\n"
            "run_bench(\n"
            "    env,\n"
            "    HardwareExpected(fan=True, network=(), microphones_expected=0),\n"
            f"    output_path=Path({str(fx.data_dir / 'update' / 'hardware-check.json')!r}),\n"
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
            assert policy.read_text(encoding="utf-8").strip() == "user_space"
            assert cur_state.read_text(encoding="utf-8").strip() == "4"
            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=10.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=5.0)

        assert proc.returncode == 0
        assert cur_state.read_text(encoding="utf-8").strip() == "1"
        assert policy.read_text(encoding="utf-8").strip() == "step_wise"

    def test_cpu_burn_worker_sets_lowest_cpu_and_idle_io_priority(self) -> None:
        from silvasonic_hardware import bench

        calls: list[str] = []
        with (
            mock.patch.object(
                bench, "set_lowest_cpu_priority", side_effect=lambda: calls.append("cpu")
            ),
            mock.patch.object(
                bench, "set_idle_io_priority", side_effect=lambda: calls.append("io")
            ),
        ):
            bench._cpu_burn_worker(0.0)
        assert calls == ["cpu", "io"]

    def test_network_waits_for_both_ethernet_and_wifi_simultaneously(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_network

        fx = BoardFixture(tmp_path)
        fx.init_dirs()
        fx.add_net_iface("eth0", kind="ethernet", carrier=True, speed_mbps=1000)
        fx.add_net_iface("wlan0", kind="wifi", carrier=True, speed_mbps=None)

        polls = 0

        def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            nonlocal polls
            if cmd[:1] == ["nmcli"] and "status" in cmd:
                polls += 1
                if polls < 3:
                    # First two polls: ethernet is connected, wifi still connecting.
                    return subprocess.CompletedProcess(
                        cmd, 0, "eth0:ethernet:connected\nwlan0:wifi:connecting\n", ""
                    )
                return subprocess.CompletedProcess(
                    cmd, 0, "eth0:ethernet:connected\nwlan0:wifi:connected\n", ""
                )
            if cmd[:4] == ["ip", "-j", "addr", "show"]:
                iface = cmd[-1]
                payload = [
                    {
                        "ifname": iface,
                        "addr_info": [
                            {"family": "inet", "local": "198.51.100.10", "scope": "global"}
                        ],
                    }
                ]
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        fx.cmd_handler = _handler
        res = check_network(fx.build_env(), HardwareExpected(network=("ethernet", "wifi")))
        assert res["status"] == "ok", res
        assert polls == 3, f"expected check_network to wait for both kinds, polled {polls} times"

    def test_microphone_ignores_pre_boot_segments(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        for p in fx.recorder_data_dir.rglob("*.flac"):
            p.unlink()
        # Write a segment dated 100 s BEFORE btime -> must be ignored.
        fx.write_segment(kind="sine", mtime=float(fx.btime - 100))
        env = fx.build_env()
        res = check_microphone(
            env,
            collect_inventory(env),
            HardwareExpected(microphones_expected=1, microphone_profile="ultramic_384_evo"),
        )
        assert res["status"] == "fail"
        assert "since this boot" in res["summary"].lower()

    def test_recorder_restart_during_bench_fails(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_recording_continuity

        before = {
            "mic0": {
                "state": "recording",
                "start_count": 1,
                "frames_dropped": 0,
                "segments_promoted": 3,
                "timestamp": 1000.0,
                "segment_duration_s": 10.0,
            }
        }
        after = {
            "mic0": {
                "state": "recording",
                "start_count": 2,
                "frames_dropped": 0,
                "segments_promoted": 6,
                "timestamp": 1040.0,
                "segment_duration_s": 10.0,
            }
        }
        res = check_recording_continuity(
            before, after, expected=HardwareExpected(microphones_expected=1)
        )
        assert res["status"] == "fail"
        assert "restarted" in res["summary"].lower()
