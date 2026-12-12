"""Unit tests for the standalone Wi-Fi reconnect watchdog and its deployment.

Covers:
- R2: Pure decision logic, nmcli terse escaping/parsing, grace period, priority
  selection (max 3 per tick), exponential back-off (2, 4, 8, 16, 30, 30 min),
  success reset, corrupt state recovery, expected skip conditions (exit 0 + one
  line), strict nmcli command-line allowlist, and redaction of profile names.
- R3: Systemd service/timer unit parsing and resource/isolation directives, plus
  station playbook install/removal branch simulation.
"""

from __future__ import annotations

import ast
import configparser
import importlib.util
import inspect
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.unit._station_playbook import (
    REPO_ROOT as _REPO_ROOT,
)
from tests.unit._station_playbook import (
    EffectiveTask as _EffectiveTask,
)
from tests.unit._station_playbook import (
    evaluate_when as _evaluate_when,
)
from tests.unit._station_playbook import (
    load_station_play as _load_station_play,
)
from tests.unit._station_playbook import (
    station_effective_tasks as _station_effective_tasks,
)

_WATCHDOG_DIR = _REPO_ROOT / "deploy" / "wifi-watchdog"
_SCRIPT_PATH = _WATCHDOG_DIR / "silvasonic-wifi-watchdog.py"
_SERVICE_PATH = _WATCHDOG_DIR / "silvasonic-wifi-watchdog.service"
_TIMER_PATH = _WATCHDOG_DIR / "silvasonic-wifi-watchdog.timer"

_HOST_SCRIPT_PATH = "/usr/local/sbin/silvasonic-wifi-watchdog.py"
_HOST_SERVICE_PATH = "/etc/systemd/system/silvasonic-wifi-watchdog.service"
_HOST_TIMER_PATH = "/etc/systemd/system/silvasonic-wifi-watchdog.timer"
_HOST_RUNTIME_DIR = "/run/silvasonic-wifi-watchdog"

_UUID_1 = "11111111-1111-4111-8111-111111111111"
_UUID_2 = "22222222-2222-4222-8222-222222222222"
_UUID_3 = "33333333-3333-4333-8333-333333333333"
_UUID_4 = "44444444-4444-4444-8444-444444444444"
_UUID_AP = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
_UUID_ADHOC = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
_UUID_ETH = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"

_INVENTED_NAMES = (
    "Cedar:Field\\5G",
    "Moss\\Trailing\\",
    "Birch:Ridge",
    "Lichen-Camp",
    "Station-AP:Setup",
    "Meadow-Adhoc",
)


def _load_watchdog() -> Any:
    """Load the standalone watchdog script directly by file path."""
    assert _SCRIPT_PATH.is_file(), f"Watchdog script missing: {_SCRIPT_PATH}"
    spec = importlib.util.spec_from_file_location("silvasonic_wifi_watchdog", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _escape_terse(value: str) -> str:
    """Escape a field value the way ``nmcli -t -e yes`` does."""
    return value.replace("\\", "\\\\").replace(":", "\\:")


@pytest.fixture(autouse=True, scope="module")
def _nmcli_path_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Shadow ``nmcli`` on PATH so no unit test can ever spawn the host binary."""
    guard_dir = tmp_path_factory.mktemp("nmcli_guard")
    log_file = guard_dir / "invocations.log"
    fake_nmcli = guard_dir / "nmcli"
    fake_nmcli.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {shlex.quote(str(log_file))}\n"
        "echo 'FORBIDDEN: unit test invoked real nmcli' >&2\n"
        "exit 99\n",
        encoding="utf-8",
    )
    fake_nmcli.chmod(0o755)
    old_path = os.environ.get("PATH")
    os.environ["PATH"] = f"{guard_dir}{os.pathsep}{old_path}" if old_path else str(guard_dir)
    try:
        yield log_file
    finally:
        if old_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = old_path
        invocations = log_file.read_text(encoding="utf-8").splitlines() if log_file.exists() else []
        assert invocations == [], f"Unit test invoked real nmcli subprocess: {invocations!r}"


class _FakeNmcli:
    """Deterministic in-memory ``nmcli`` stub recording every invocation."""

    def __init__(
        self,
        mod: Any,
        *,
        radio_out: str = "enabled:enabled\n",
        device_out: str = "wlan0:wifi:disconnected\n",
        connections_out: str = "",
        details: Mapping[str, str] | None = None,
        up_results: Mapping[str, tuple[int, str] | Exception] | None = None,
    ) -> None:
        self._mod = mod
        self.radio_out = radio_out
        self.device_out = device_out
        self.connections_out = connections_out
        self.details = dict(details or {})
        self.up_results = dict(up_results or {})
        self.calls: list[tuple[list[str], float]] = []

    def __call__(self, cmd: Sequence[str], timeout: float) -> Any:
        argv = list(cmd)
        self.calls.append((argv, timeout))
        if argv[-2:] == ["radio", "all"]:
            return self._mod.CommandResult(0, self.radio_out, "")
        if argv[-2:] == ["device", "status"]:
            return self._mod.CommandResult(0, self.device_out, "")
        if argv[-2:] == ["connection", "show"]:
            return self._mod.CommandResult(0, self.connections_out, "")
        if len(argv) >= 4 and argv[-4:-1] == ["connection", "show", "uuid"]:
            uuid = argv[-1]
            if uuid in self.details:
                return self._mod.CommandResult(0, self.details[uuid], "")
            return self._mod.CommandResult(10, "", "Error: unknown connection")
        if "up" in argv and "uuid" in argv:
            uuid = argv[argv.index("uuid") + 1]
            outcome = self.up_results.get(uuid, (4, "Error: Connection activation failed"))
            if isinstance(outcome, Exception):
                raise outcome
            rc, stderr = outcome
            return self._mod.CommandResult(rc, "", stderr)
        raise AssertionError(f"Unexpected nmcli invocation: {argv!r}")


def _assert_allowed_commands(
    calls: Sequence[tuple[list[str], float]],
    *,
    allowed_uuids: set[str],
    allowed_devices: set[str],
    forbidden_substrings: Sequence[str] = (),
) -> None:
    """Verify every recorded nmcli command uses only fixed args, known UUIDs and devices."""
    forbidden_flags = {"--ask", "-a", "--show-secrets", "-s", "modify", "add", "delete", "edit"}
    for argv, timeout in calls:
        assert timeout > 0
        assert argv[0] == "nmcli"
        assert not (forbidden_flags & set(argv)), f"Forbidden token in {argv!r}"
        joined = " ".join(argv)
        for forbidden in forbidden_substrings:
            assert forbidden not in joined, f"Leaked {forbidden!r} in command {argv!r}"

        if argv == ["nmcli", "-t", "-e", "yes", "-f", "WIFI-HW,WIFI", "radio", "all"]:
            continue
        if argv == ["nmcli", "-t", "-e", "yes", "-f", "DEVICE,TYPE,STATE", "device", "status"]:
            continue
        if argv == [
            "nmcli",
            "-t",
            "-e",
            "yes",
            "-f",
            "NAME,UUID,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY,DEVICE",
            "connection",
            "show",
        ]:
            continue
        if (
            len(argv) == 10
            and argv[:9]
            == [
                "nmcli",
                "-t",
                "-e",
                "yes",
                "-f",
                "802-11-wireless.mode,connection.interface-name,802-11-wireless.ssid",
                "connection",
                "show",
                "uuid",
            ]
            and argv[9] in allowed_uuids
        ):
            continue
        if (
            len(argv) == 9
            and argv[:5] == ["nmcli", "--wait", "45", "connection", "up"]
            and argv[5] == "uuid"
            and argv[6] in allowed_uuids
            and argv[7] == "ifname"
            and argv[8] in allowed_devices
        ):
            continue
        raise AssertionError(f"Disallowed nmcli command shape: {argv!r}")


@pytest.mark.unit
class TestWifiWatchdogDecisions:
    def test_script_parses_as_python_311_and_uses_stdlib_only(self) -> None:
        assert _SCRIPT_PATH.is_file()
        source = _SCRIPT_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(_SCRIPT_PATH), feature_version=(3, 11))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                imported.add(node.module.split(".")[0])
        non_stdlib = imported - sys.stdlib_module_names
        assert not non_stdlib, f"Non-stdlib imports found: {sorted(non_stdlib)}"

    @pytest.mark.parametrize("state_str", ["connected", "connected (externally)"])
    def test_connected_does_nothing(self, state_str: str) -> None:
        mod = _load_watchdog()
        facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", state_str),),
            profiles=(mod.WifiProfile(_UUID_1, "802-11-wireless", True, 10, "infrastructure"),),
        )
        decision = mod.decide(facts, mod.WatchdogState(), now=1000.0)
        assert decision.actions == ()
        assert decision.logs == ()
        assert decision.state == mod.WatchdogState()

    @pytest.mark.parametrize("state_str", ["connected", "connected (externally)"])
    def test_connected_after_down_resets_outage_and_keeps_history(self, state_str: str) -> None:
        mod = _load_watchdog()
        facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", state_str),),
            profiles=(mod.WifiProfile(_UUID_1, "802-11-wireless", True, 10, "infrastructure"),),
        )
        prev = mod.WatchdogState(
            devices={
                "wlan0": mod.DeviceState(
                    first_seen_down=400.0,
                    failed_attempts=2,
                    next_attempt_at=800.0,
                    last_success_at=100.0,
                    reconnect_count=3,
                )
            }
        )
        decision = mod.decide(facts, prev, now=900.0)
        assert decision.actions == ()
        assert decision.logs == ("event=recovered device=wlan0",)
        dev_state = decision.state.devices["wlan0"]
        assert dev_state.first_seen_down is None
        assert dev_state.failed_attempts == 0
        assert dev_state.next_attempt_at is None
        assert dev_state.last_success_at == 100.0
        assert dev_state.reconnect_count == 3

    def test_first_tick_down_records_time_without_attempt(self) -> None:
        mod = _load_watchdog()
        facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", "disconnected"),),
            profiles=(mod.WifiProfile(_UUID_1, "802-11-wireless", True, 10, "infrastructure"),),
        )
        decision = mod.decide(facts, mod.WatchdogState(), now=500.0)
        assert decision.actions == ()
        assert decision.state.devices["wlan0"].first_seen_down == 500.0
        assert decision.state.devices["wlan0"].failed_attempts == 0
        assert decision.state.devices["wlan0"].next_attempt_at is None
        assert len(decision.logs) == 1
        assert "seen_down" in decision.logs[0]

    def test_down_less_than_grace_does_nothing(self) -> None:
        mod = _load_watchdog()
        facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", "disconnected"),),
            profiles=(mod.WifiProfile(_UUID_1, "802-11-wireless", True, 10, "infrastructure"),),
        )
        initial = mod.WatchdogState(devices={"wlan0": mod.DeviceState(first_seen_down=500.0)})
        decision = mod.decide(facts, initial, now=679.0)
        assert decision.actions == ()
        assert decision.logs == ()
        assert decision.state == initial

    def test_down_for_grace_attempts_highest_priority_first(self) -> None:
        mod = _load_watchdog()
        facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", "disconnected"),),
            profiles=(
                mod.WifiProfile(_UUID_1, "802-11-wireless", True, 5, "infrastructure"),
                mod.WifiProfile(_UUID_2, "802-11-wireless", True, 50, "infrastructure"),
                mod.WifiProfile(_UUID_3, "802-11-wireless", True, 20, "infrastructure"),
            ),
        )
        initial = mod.WatchdogState(devices={"wlan0": mod.DeviceState(first_seen_down=500.0)})
        decision = mod.decide(facts, initial, now=680.0)
        assert len(decision.actions) == 1
        assert decision.actions[0].device == "wlan0"
        assert decision.actions[0].profile_uuids == (_UUID_2, _UUID_3, _UUID_1)

        # Equal priorities tie-break deterministically by ascending UUID.
        tied = mod.eligible_profiles_for_device(
            (
                mod.WifiProfile(_UUID_2, "802-11-wireless", True, 10, "infrastructure"),
                mod.WifiProfile(_UUID_1, "802-11-wireless", True, 10, "infrastructure"),
            ),
            "wlan0",
        )
        assert [p.uuid for p in tied] == [_UUID_1, _UUID_2]

    def test_first_fails_tries_second_and_caps_at_three_profiles(self, tmp_path: Path) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        connections = "\n".join(
            [
                f"LowNet:{_UUID_4}:802-11-wireless:yes:1:",
                f"ThirdNet:{_UUID_3}:802-11-wireless:yes:10:",
                f"SecondNet:{_UUID_2}:802-11-wireless:yes:20:",
                f"TopNet:{_UUID_1}:802-11-wireless:yes:30:",
            ]
        )
        details = {
            uuid: "802-11-wireless.mode:infrastructure\nconnection.interface-name:--\n"
            for uuid in (_UUID_1, _UUID_2, _UUID_3, _UUID_4)
        }

        fake_succeed_second = _FakeNmcli(
            mod,
            connections_out=connections,
            details=details,
            up_results={
                _UUID_1: (4, "Error: Connection activation failed: no secrets"),
                _UUID_2: (0, ""),
            },
        )
        logs: list[str] = []
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake_succeed_second,
                clock=lambda: 100.0,
                wall_clock=lambda: 1700000100.0,
                emit=logs.append,
            )
            == 0
        )
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake_succeed_second,
                clock=lambda: 280.0,
                wall_clock=lambda: 1700000280.0,
                emit=logs.append,
            )
            == 0
        )
        up_calls = [cmd for cmd, _ in fake_succeed_second.calls if "up" in cmd]
        assert up_calls == [
            ["nmcli", "--wait", "45", "connection", "up", "uuid", _UUID_1, "ifname", "wlan0"],
            ["nmcli", "--wait", "45", "connection", "up", "uuid", _UUID_2, "ifname", "wlan0"],
        ]
        assert all(t <= 30.0 for cmd, t in fake_succeed_second.calls if "up" not in cmd)

        state_file_all_fail = tmp_path / "state_all_fail.json"
        fake_all_fail = _FakeNmcli(
            mod,
            connections_out=connections,
            details=details,
            up_results={
                uuid: (4, "Error: Connection activation failed")
                for uuid in (_UUID_1, _UUID_2, _UUID_3, _UUID_4)
            },
        )
        logs_fail: list[str] = []
        assert (
            mod.run_tick(
                state_file_all_fail,
                nmcli_runner=fake_all_fail,
                clock=lambda: 100.0,
                wall_clock=lambda: 1700000100.0,
                emit=logs_fail.append,
            )
            == 0
        )
        assert (
            mod.run_tick(
                state_file_all_fail,
                nmcli_runner=fake_all_fail,
                clock=lambda: 280.0,
                wall_clock=lambda: 1700000280.0,
                emit=logs_fail.append,
            )
            == 0
        )
        up_calls_fail = [cmd for cmd, _ in fake_all_fail.calls if "up" in cmd]
        assert up_calls_fail == [
            ["nmcli", "--wait", "45", "connection", "up", "uuid", _UUID_1, "ifname", "wlan0"],
            ["nmcli", "--wait", "45", "connection", "up", "uuid", _UUID_2, "ifname", "wlan0"],
            ["nmcli", "--wait", "45", "connection", "up", "uuid", _UUID_3, "ifname", "wlan0"],
        ]

    def test_four_profiles_rotate_across_rounds_without_starving_fourth(
        self, tmp_path: Path
    ) -> None:
        mod = _load_watchdog()
        connections = "\n".join(
            [
                f"LowNet:{_UUID_4}:802-11-wireless:yes:1:",
                f"ThirdNet:{_UUID_3}:802-11-wireless:yes:10:",
                f"SecondNet:{_UUID_2}:802-11-wireless:yes:20:",
                f"TopNet:{_UUID_1}:802-11-wireless:yes:30:",
            ]
        )
        details = {
            uuid: "802-11-wireless.mode:infrastructure\nconnection.interface-name:--\n"
            for uuid in (_UUID_1, _UUID_2, _UUID_3, _UUID_4)
        }

        # Case 1: all four fail -> round 1 tries 1..3, round 2 tries [1, 4] (best network is
        # never skipped), round 3 wraps to 1..3.
        state_fail = tmp_path / "rotate_fail.json"
        fake_fail = _FakeNmcli(
            mod,
            connections_out=connections,
            details=details,
            up_results={
                uuid: (4, "Error: Connection activation failed")
                for uuid in (_UUID_1, _UUID_2, _UUID_3, _UUID_4)
            },
        )
        per_tick_uuids: list[list[str]] = []
        for now in (100.0, 280.0, 400.0, 640.0):
            before = len(fake_fail.calls)
            assert (
                mod.run_tick(
                    state_fail,
                    nmcli_runner=fake_fail,
                    clock=lambda t=now: t,
                    wall_clock=lambda t=now: 1700000000.0 + t,
                    emit=lambda _line: None,
                )
                == 0
            )
            per_tick_uuids.append(
                [cmd[cmd.index("uuid") + 1] for cmd, _ in fake_fail.calls[before:] if "up" in cmd]
            )
        assert per_tick_uuids == [
            [],
            [_UUID_1, _UUID_2, _UUID_3],
            [_UUID_1, _UUID_4],
            [_UUID_1, _UUID_2, _UUID_3],
        ]

        # Case 2: only the fourth profile succeeds -> connects on round 2 after checking #1.
        state_ok = tmp_path / "rotate_ok.json"
        fake_ok = _FakeNmcli(
            mod,
            connections_out=connections,
            details=details,
            up_results={
                _UUID_1: (4, "Error: Connection activation failed"),
                _UUID_2: (4, "Error: Connection activation failed"),
                _UUID_3: (4, "Error: Connection activation failed"),
                _UUID_4: (0, ""),
            },
        )
        logs_ok: list[str] = []
        for now in (100.0, 280.0, 400.0):
            assert (
                mod.run_tick(
                    state_ok,
                    nmcli_runner=fake_ok,
                    clock=lambda t=now: t,
                    wall_clock=lambda t=now: 1700000000.0 + t,
                    emit=logs_ok.append,
                )
                == 0
            )
        assert [cmd[cmd.index("uuid") + 1] for cmd, _ in fake_ok.calls if "up" in cmd] == [
            _UUID_1,
            _UUID_2,
            _UUID_3,
            _UUID_1,
            _UUID_4,
        ]
        assert any(f"event=success device=wlan0 uuid={_UUID_4}" in line for line in logs_ok)
        saved, was_corrupt = mod.load_state(state_ok)
        assert not was_corrupt
        assert saved.devices["wlan0"].reconnect_count == 1
        assert saved.devices["wlan0"].failed_attempts == 0
        assert saved.devices["wlan0"].tried_uuids == ()

        # Case 3: best network returns after round 1 -> connects immediately on round 2.
        state_top_back = tmp_path / "top_returns.json"
        fake_top_back = _FakeNmcli(
            mod,
            connections_out=connections,
            details=details,
            up_results={
                uuid: (4, "Error: Connection activation failed")
                for uuid in (_UUID_1, _UUID_2, _UUID_3, _UUID_4)
            },
        )
        for now in (100.0, 280.0):
            assert (
                mod.run_tick(
                    state_top_back,
                    nmcli_runner=fake_top_back,
                    clock=lambda t=now: t,
                    wall_clock=lambda t=now: 1700000000.0 + t,
                    emit=lambda _line: None,
                )
                == 0
            )
        fake_top_back.up_results[_UUID_1] = (0, "")
        before_r2 = len(fake_top_back.calls)
        assert (
            mod.run_tick(
                state_top_back,
                nmcli_runner=fake_top_back,
                clock=lambda: 400.0,
                wall_clock=lambda: 1700000400.0,
                emit=lambda _line: None,
            )
            == 0
        )
        r2_ups = [
            cmd[cmd.index("uuid") + 1] for cmd, _ in fake_top_back.calls[before_r2:] if "up" in cmd
        ]
        assert r2_ups == [_UUID_1]

    def test_slow_six_profile_rounds_cap_at_three_and_backoff_each_round(
        self, tmp_path: Path
    ) -> None:
        mod = _load_watchdog()
        uuids = [f"{i:08d}-0000-4000-8000-000000000000" for i in range(1, 7)]
        connections = "\n".join(
            f"SiteNet{i}:{uuid}:802-11-wireless:yes:{60 - i * 10}:" for i, uuid in enumerate(uuids)
        )
        details = {
            uuid: "802-11-wireless.mode:infrastructure\nconnection.interface-name:--\n"
            for uuid in uuids
        }
        now = [100.0]
        base = _FakeNmcli(
            mod,
            connections_out=connections,
            details=details,
            up_results={uuid: (4, "Error: not found") for uuid in uuids},
        )

        def slow_runner(cmd: Sequence[str], timeout: float) -> Any:
            res = base(cmd, timeout)
            now[0] += 28.0 if "up" in cmd else 0.3
            return res

        state_file = tmp_path / "six_slow.json"
        # Initial seen_down tick.
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=slow_runner,
                clock=lambda: now[0],
                wall_clock=lambda: 1700000000.0 + now[0],
                emit=lambda _line: None,
            )
            == 0
        )
        # Advance across 3 complete rounds (2 + 2 + 1 ticks), verifying each round tries
        # at most 3 profiles, starts with uuids[0], backs off 2m / 4m / 8m, and stays < 120 s.
        now[0] = 280.0
        schedule_gaps = [0.0, 120.0, 240.0, 120.0, 360.0]
        expected_ticks = [
            ([uuids[0], uuids[1]], 0),
            ([uuids[2]], 1),
            ([uuids[0], uuids[3]], 1),
            ([uuids[4]], 2),
            ([uuids[0], uuids[5]], 3),
        ]
        for gap, (expected_uuids, expected_failed) in zip(
            schedule_gaps, expected_ticks, strict=True
        ):
            now[0] += gap
            tick_start = now[0]
            before = len(base.calls)
            assert (
                mod.run_tick(
                    state_file,
                    nmcli_runner=slow_runner,
                    clock=lambda: now[0],
                    wall_clock=lambda: 1700000000.0 + now[0],
                    emit=lambda _line: None,
                )
                == 0
            )
            assert now[0] - tick_start < 120.0
            tick_uuids = [
                cmd[cmd.index("uuid") + 1] for cmd, _ in base.calls[before:] if "up" in cmd
            ]
            assert tick_uuids == expected_uuids
            saved, was_corrupt = mod.load_state(state_file)
            assert not was_corrupt
            assert saved.devices["wlan0"].failed_attempts == expected_failed

        saved, _ = mod.load_state(state_file)
        assert saved.devices["wlan0"].tried_uuids == ()

    def test_all_profiles_already_tried_wraps_and_schedules_attempts(self) -> None:
        mod = _load_watchdog()
        facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", "disconnected"),),
            profiles=(
                mod.WifiProfile(_UUID_1, "802-11-wireless", True, 30, "infrastructure"),
                mod.WifiProfile(_UUID_2, "802-11-wireless", True, 20, "infrastructure"),
                mod.WifiProfile(_UUID_3, "802-11-wireless", True, 10, "infrastructure"),
            ),
        )
        prev = mod.WatchdogState(
            devices={
                "wlan0": mod.DeviceState(
                    first_seen_down=100.0,
                    tried_uuids=(_UUID_1, _UUID_2, _UUID_3),
                )
            }
        )
        decision = mod.decide(facts, prev, now=300.0)
        assert decision.actions == (mod.ReconnectAction("wlan0", (_UUID_1, _UUID_2, _UUID_3)),)
        assert decision.state.devices["wlan0"].tried_uuids == ()

    @pytest.mark.parametrize(
        "radio_out",
        ["enabled:disabled\n", "disabled:enabled\n", "disabled:disabled\n"],
    )
    def test_radio_off_does_nothing(self, tmp_path: Path, radio_out: str) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        fake = _FakeNmcli(
            mod,
            radio_out=radio_out,
            device_out="wlan0:wifi:disconnected\n",
            connections_out=f"Cedar:{_UUID_1}:802-11-wireless:yes:10:\n",
            details={_UUID_1: "802-11-wireless.mode:infrastructure\n"},
        )
        logs: list[str] = []
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 500.0,
                wall_clock=lambda: 1700000500.0,
                emit=logs.append,
            )
            == 0
        )
        assert logs == []
        assert not any("up" in cmd for cmd, _ in fake.calls)
        assert not any("connection" in cmd for cmd, _ in fake.calls)

        # Even across a second tick well past the 3-minute grace window, radio off makes no attempt.
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 900.0,
                wall_clock=lambda: 1700000900.0,
                emit=logs.append,
            )
            == 0
        )
        assert logs == []
        assert not any("up" in cmd for cmd, _ in fake.calls)
        assert not any("connection" in cmd for cmd, _ in fake.calls)

    @pytest.mark.parametrize(
        "dev_state",
        [
            "unavailable",
            "unmanaged",
            "connecting",
            "connecting (prepare)",
            "connecting (getting IP configuration)",
            "deactivating",
        ],
    )
    def test_non_disconnected_device_states_do_nothing(self, dev_state: str) -> None:
        mod = _load_watchdog()
        profiles = (mod.WifiProfile(_UUID_1, "802-11-wireless", True, 10, "infrastructure"),)
        facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", dev_state),),
            profiles=profiles,
        )
        initial = mod.WatchdogState(
            devices={
                "wlan0": mod.DeviceState(
                    first_seen_down=100.0,
                    failed_attempts=5,
                    next_attempt_at=2300.0,
                    last_success_at=50.0,
                    reconnect_count=2,
                )
            }
        )
        decision = mod.decide(facts, initial, now=500.0)
        assert decision.actions == ()
        dev_after = decision.state.devices["wlan0"]
        assert dev_after.first_seen_down is None
        assert dev_after.failed_attempts == 5
        assert dev_after.next_attempt_at == 2300.0
        assert dev_after.last_success_at == 50.0
        assert dev_after.reconnect_count == 2

        # Next disconnected tick restarts grace only, preserving the backoff window.
        down_facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", "disconnected"),),
            profiles=profiles,
        )
        d_seen = mod.decide(down_facts, decision.state, now=600.0)
        assert d_seen.actions == ()
        assert d_seen.state.devices["wlan0"].first_seen_down == 600.0
        assert d_seen.state.devices["wlan0"].failed_attempts == 5
        assert d_seen.state.devices["wlan0"].next_attempt_at == 2300.0

        # After grace has elapsed but before next_attempt_at, backoff still holds.
        d_wait = mod.decide(down_facts, d_seen.state, now=800.0)
        assert d_wait.actions == ()

        # Once next_attempt_at is reached, an attempt is scheduled.
        d_due = mod.decide(down_facts, d_wait.state, now=2300.0)
        assert len(d_due.actions) == 1

    def test_impossible_future_next_attempt_is_reset_in_state(self) -> None:
        mod = _load_watchdog()
        facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", "disconnected"),),
            profiles=(mod.WifiProfile(_UUID_1, "802-11-wireless", True, 10, "infrastructure"),),
        )
        initial = mod.WatchdogState(
            devices={
                "wlan0": mod.DeviceState(
                    first_seen_down=100.0,
                    failed_attempts=2,
                    next_attempt_at=99999.0,
                )
            }
        )
        decision = mod.decide(facts, initial, now=500.0)
        assert len(decision.actions) == 1
        assert decision.state.devices["wlan0"].next_attempt_at is None

    def test_impossible_future_first_seen_down_resets_outage(self) -> None:
        mod = _load_watchdog()
        facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", "disconnected"),),
            profiles=(mod.WifiProfile(_UUID_1, "802-11-wireless", True, 10, "infrastructure"),),
        )
        initial = mod.WatchdogState(
            devices={
                "wlan0": mod.DeviceState(
                    first_seen_down=9999.0,
                    failed_attempts=3,
                    next_attempt_at=500.0,
                    last_success_at=50.0,
                    reconnect_count=2,
                )
            }
        )
        decision = mod.decide(facts, initial, now=500.0)
        assert decision.actions == ()
        dev_after = decision.state.devices["wlan0"]
        assert dev_after.first_seen_down == 500.0
        assert dev_after.failed_attempts == 0
        assert dev_after.next_attempt_at is None
        assert dev_after.reconnect_count == 2
        assert decision.logs == ("event=seen_down device=wlan0 grace_s=180",)

    def test_no_infrastructure_autoconnect_profile_does_nothing(self) -> None:
        mod = _load_watchdog()
        facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", "disconnected"),),
            profiles=(
                mod.WifiProfile(_UUID_1, "802-11-wireless", False, 100, "infrastructure"),
                mod.WifiProfile(_UUID_ETH, "802-3-ethernet", True, 100, "infrastructure"),
                mod.WifiProfile(_UUID_2, "802-11-wireless", True, 100, "infrastructure", "wlan1"),
            ),
        )
        decision = mod.decide(facts, mod.WatchdogState(), now=500.0)
        assert decision.actions == ()
        assert decision.logs == ()
        assert decision.state == mod.WatchdogState()

        # Losing the last eligible profile (e.g. autoconnect set to no) resets outage & back-off.
        tracked_down = mod.WatchdogState(
            devices={
                "wlan0": mod.DeviceState(
                    first_seen_down=100.0,
                    failed_attempts=3,
                    next_attempt_at=900.0,
                    last_success_at=50.0,
                    reconnect_count=2,
                    tried_uuids=(_UUID_1,),
                )
            }
        )
        decision_cleared = mod.decide(facts, tracked_down, now=500.0)
        assert decision_cleared.actions == ()
        assert decision_cleared.logs == ()
        dev_after = decision_cleared.state.devices["wlan0"]
        assert dev_after.first_seen_down is None
        assert dev_after.failed_attempts == 0
        assert dev_after.next_attempt_at is None
        assert dev_after.tried_uuids == ()
        assert dev_after.last_success_at == 50.0
        assert dev_after.reconnect_count == 2

    def test_ap_and_adhoc_profiles_are_never_chosen(self) -> None:
        mod = _load_watchdog()
        facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", "disconnected"),),
            profiles=(
                mod.WifiProfile(_UUID_AP, "802-11-wireless", True, 999, "ap"),
                mod.WifiProfile(_UUID_ADHOC, "802-11-wireless", True, 500, "adhoc"),
                mod.WifiProfile(_UUID_3, "802-11-wireless", True, 400, "mesh"),
                mod.WifiProfile(_UUID_4, "802-11-wireless", True, 300, None),
                mod.WifiProfile(_UUID_1, "802-11-wireless", True, 1, "infrastructure"),
            ),
        )
        initial = mod.WatchdogState(devices={"wlan0": mod.DeviceState(first_seen_down=100.0)})
        decision = mod.decide(facts, initial, now=300.0)
        assert len(decision.actions) == 1
        assert decision.actions[0].profile_uuids == (_UUID_1,)

        ap_only = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", "disconnected"),),
            profiles=(
                mod.WifiProfile(_UUID_AP, "802-11-wireless", True, 999, "ap"),
                mod.WifiProfile(_UUID_ADHOC, "802-11-wireless", True, 500, "adhoc"),
            ),
        )
        decision_ap_only = mod.decide(ap_only, mod.WatchdogState(), now=500.0)
        assert decision_ap_only.actions == ()
        assert decision_ap_only.logs == ()

    def test_two_wifi_devices_do_not_steal_active_profile(self, tmp_path: Path) -> None:
        mod = _load_watchdog()
        facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(
                mod.WifiDevice("wlan0", "connected"),
                mod.WifiDevice("wlan1", "disconnected"),
            ),
            profiles=(
                mod.WifiProfile(
                    _UUID_1,
                    "802-11-wireless",
                    True,
                    10,
                    "infrastructure",
                    interface_name=None,
                    active_device="wlan0",
                ),
            ),
        )
        initial = mod.WatchdogState(devices={"wlan1": mod.DeviceState(first_seen_down=100.0)})
        decision = mod.decide(facts, initial, now=500.0)
        assert decision.actions == ()

        # End-to-end check: connection show reports DEVICE=wlan0 on the active profile.
        state_file = tmp_path / "state.json"
        fake = _FakeNmcli(
            mod,
            device_out="wlan0:wifi:connected\nwlan1:wifi:disconnected\n",
            connections_out=f"Cedar:{_UUID_1}:802-11-wireless:yes:10:wlan0\n",
            details={
                _UUID_1: "802-11-wireless.mode:infrastructure\nconnection.interface-name:--\n"
            },
        )
        logs: list[str] = []
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 100.0,
                wall_clock=lambda: 1700000100.0,
                emit=logs.append,
            )
            == 0
        )
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 400.0,
                wall_clock=lambda: 1700000400.0,
                emit=logs.append,
            )
            == 0
        )
        assert not any("up" in cmd for cmd, _ in fake.calls)
        assert logs == []

    def test_device_named_in_connection_show_is_skipped_as_busy(self, tmp_path: Path) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        # Tick 1: wlan0 is disconnected and both profiles are inactive -> seen_down recorded.
        fake = _FakeNmcli(
            mod,
            device_out="wlan0:wifi:disconnected\n",
            connections_out=(
                f"Primary:{_UUID_1}:802-11-wireless:yes:20:\n"
                f"Backup:{_UUID_2}:802-11-wireless:yes:10:\n"
            ),
            details={
                _UUID_1: "802-11-wireless.mode:infrastructure\nconnection.interface-name:--\n",
                _UUID_2: "802-11-wireless.mode:infrastructure\nconnection.interface-name:--\n",
            },
        )
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 100.0,
                wall_clock=lambda: 1700000100.0,
                emit=lambda _line: None,
            )
            == 0
        )

        # Tick 2: between device status and connection show, NM begins activating Primary on wlan0.
        fake.connections_out = (
            f"Primary:{_UUID_1}:802-11-wireless:yes:20:wlan0\n"
            f"Backup:{_UUID_2}:802-11-wireless:yes:10:\n"
        )
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 300.0,
                wall_clock=lambda: 1700000300.0,
                emit=lambda _line: None,
            )
            == 0
        )
        assert not any("up" in cmd for cmd, _ in fake.calls)
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        assert saved["devices"]["wlan0"]["first_seen_down"] is None

    def test_two_disconnected_wifi_devices_use_each_uuid_once_per_tick(self) -> None:
        mod = _load_watchdog()
        initial = mod.WatchdogState(
            devices={
                "wlan0": mod.DeviceState(first_seen_down=100.0),
                "wlan1": mod.DeviceState(first_seen_down=100.0),
            }
        )

        # Single shared profile: only one device may activate it in this tick.
        one_profile = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(
                mod.WifiDevice("wlan0", "disconnected"),
                mod.WifiDevice("wlan1", "disconnected"),
            ),
            profiles=(mod.WifiProfile(_UUID_1, "802-11-wireless", True, 10, "infrastructure"),),
        )
        decision = mod.decide(one_profile, initial, now=500.0)
        assert len(decision.actions) == 1
        assert decision.actions[0].device == "wlan0"
        assert decision.actions[0].profile_uuids == (_UUID_1,)

        # Two shared profiles: each UUID appears in at most one device's action.
        two_profiles = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(
                mod.WifiDevice("wlan0", "disconnected"),
                mod.WifiDevice("wlan1", "disconnected"),
            ),
            profiles=(
                mod.WifiProfile(_UUID_1, "802-11-wireless", True, 20, "infrastructure"),
                mod.WifiProfile(_UUID_2, "802-11-wireless", True, 10, "infrastructure"),
            ),
        )
        decision_two = mod.decide(two_profiles, initial, now=500.0)
        all_uuids = [uuid for action in decision_two.actions for uuid in action.profile_uuids]
        assert len(all_uuids) == len(set(all_uuids))

    def test_missing_device_resets_outage_so_replug_starts_fresh_grace(
        self, tmp_path: Path
    ) -> None:
        mod = _load_watchdog()
        profiles = (mod.WifiProfile(_UUID_1, "802-11-wireless", True, 10, "infrastructure"),)
        initial = mod.WatchdogState(
            devices={
                "wlan1": mod.DeviceState(
                    first_seen_down=100.0,
                    failed_attempts=2,
                    next_attempt_at=500.0,
                    last_success_at=50.0,
                    reconnect_count=1,
                )
            }
        )
        # wlan1 disappears (unplugged) while wlan0 stays present.
        unplugged_facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", "connected"),),
            profiles=profiles,
        )
        d_unplugged = mod.decide(unplugged_facts, initial, now=200.0)
        wlan1_state = d_unplugged.state.devices["wlan1"]
        assert wlan1_state.first_seen_down is None
        assert wlan1_state.failed_attempts == 0
        assert wlan1_state.next_attempt_at is None
        assert wlan1_state.reconnect_count == 1

        # Replugging wlan1 at t=400 starts a fresh grace window instead of acting immediately.
        replugged_facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan1", "disconnected"),),
            profiles=profiles,
        )
        d_replugged = mod.decide(replugged_facts, d_unplugged.state, now=400.0)
        assert d_replugged.actions == ()
        assert d_replugged.state.devices["wlan1"].first_seen_down == 400.0

        # End-to-end: when the sole Wi-Fi adapter is unplugged (no_wifi_device),
        # its stored outage state is also cleared so replug waits for grace.
        state_file = tmp_path / "state.json"
        fake_down = _FakeNmcli(
            mod,
            device_out="wlan0:wifi:disconnected\n",
            connections_out=f"Cedar:{_UUID_1}:802-11-wireless:yes:10:\n",
            details={_UUID_1: "802-11-wireless.mode:infrastructure\n"},
        )
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake_down,
                clock=lambda: 100.0,
                wall_clock=lambda: 1700000100.0,
                emit=lambda _line: None,
            )
            == 0
        )
        fake_gone = _FakeNmcli(mod, device_out="eth0:ethernet:connected\n")
        gone_logs: list[str] = []
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake_gone,
                clock=lambda: 200.0,
                wall_clock=lambda: 1700000200.0,
                emit=gone_logs.append,
            )
            == 0
        )
        assert len(gone_logs) == 1 and "no_wifi_device" in gone_logs[0]
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake_down,
                clock=lambda: 400.0,
                wall_clock=lambda: 1700000400.0,
                emit=lambda _line: None,
            )
            == 0
        )
        assert not any("up" in cmd for cmd, _ in fake_down.calls)

    def test_backoff_schedule_2_4_8_16_30_30_min_and_never_gives_up(self) -> None:
        mod = _load_watchdog()
        facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", "disconnected"),),
            profiles=(mod.WifiProfile(_UUID_1, "802-11-wireless", True, 10, "infrastructure"),),
        )
        now = 1000.0
        state = mod.WatchdogState()
        d0 = mod.decide(facts, state, now=now)
        assert d0.actions == ()
        state = d0.state

        now += 180.0
        expected_backoffs = [120, 240, 480, 960, 1800, 1800]
        for attempt_idx, expected_delay in enumerate(expected_backoffs, start=1):
            d_attempt = mod.decide(facts, state, now=now)
            assert len(d_attempt.actions) == 1, f"Expected attempt #{attempt_idx} at t={now}"
            state, outcome_logs = mod.record_attempt_result(
                d_attempt.state,
                "wlan0",
                succeeded_uuid=None,
                now=now,
                wall_now=1700000000.0 + now,
            )
            dev_state = state.devices["wlan0"]
            assert dev_state.failed_attempts == attempt_idx
            assert dev_state.next_attempt_at == now + expected_delay
            expected_until = datetime.fromtimestamp(
                1700000000.0 + now + expected_delay, tz=UTC
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            assert outcome_logs == (
                f"event=backoff device=wlan0 failed_attempts={attempt_idx} "
                f"backoff_s={expected_delay} until={expected_until}",
            )

            d_early = mod.decide(facts, state, now=now + expected_delay - 1.0)
            assert d_early.actions == ()
            assert d_early.logs == ()

            now += expected_delay

        d_seventh = mod.decide(facts, state, now=now)
        assert len(d_seventh.actions) == 1

        # Literal UTC check and monotonic fallback (wall_now=None).
        _, wall_logs = mod.record_attempt_result(
            mod.WatchdogState(), "wlan0", None, now=1000.0, wall_now=1700000000.0
        )
        assert wall_logs == (
            "event=backoff device=wlan0 failed_attempts=1 backoff_s=120 until=2023-11-14T22:15:20Z",
        )
        _, mono_logs = mod.record_attempt_result(
            mod.WatchdogState(), "wlan0", None, now=1000.0, wall_now=None
        )
        assert mono_logs == (
            "event=backoff device=wlan0 failed_attempts=1 backoff_s=120 until=1120",
        )

    def test_success_resets_outage_and_backoff_state(self) -> None:
        mod = _load_watchdog()
        facts = mod.NetworkFacts(
            wifi_radio_enabled=True,
            devices=(mod.WifiDevice("wlan0", "disconnected"),),
            profiles=(mod.WifiProfile(_UUID_1, "802-11-wireless", True, 10, "infrastructure"),),
        )
        backed_off = mod.WatchdogState(
            devices={
                "wlan0": mod.DeviceState(
                    first_seen_down=100.0,
                    failed_attempts=4,
                    next_attempt_at=1500.0,
                    last_success_at=50.0,
                    reconnect_count=2,
                )
            }
        )
        new_state, logs = mod.record_attempt_result(
            backed_off, "wlan0", succeeded_uuid=_UUID_1, now=1600.0
        )
        dev_state = new_state.devices["wlan0"]
        assert dev_state.first_seen_down is None
        assert dev_state.failed_attempts == 0
        assert dev_state.next_attempt_at is None
        assert dev_state.last_success_at == 1600.0
        assert dev_state.reconnect_count == 3
        assert len(logs) == 1
        assert "event=success" in logs[0]
        assert _UUID_1 in logs[0]

        d_next = mod.decide(facts, new_state, now=2000.0)
        assert d_next.actions == ()
        assert d_next.state.devices["wlan0"].first_seen_down == 2000.0
        assert d_next.state.devices["wlan0"].reconnect_count == 3

    @pytest.mark.parametrize(
        "corrupt_payload",
        [
            "{not valid json",
            "[]",
            json.dumps({"version": 1, "devices": "not-a-dict"}),
            json.dumps({"version": 1, "devices": {"wlan0": "bad"}}),
            json.dumps({"version": 1, "devices": {"wlan0": {"failed_attempts": True}}}),
            json.dumps({"version": 1, "devices": {"wlan0": {"failed_attempts": -3}}}),
            json.dumps({"version": 1, "devices": {"wlan0": {"first_seen_down": "yesterday"}}}),
            '{"version": 1, "devices": {"wlan0": {"first_seen_down": NaN}}}',
            '{"version": 1, "devices": {"wlan0": {"first_seen_down": ' + "9" * 400 + "}}}",
            pytest.param("[" * 100000 + "]" * 100000, id="deeply_nested"),
        ],
    )
    def test_corrupt_state_file_starts_fresh(self, tmp_path: Path, corrupt_payload: str) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        state_file.write_text(corrupt_payload, encoding="utf-8")

        fake = _FakeNmcli(
            mod,
            device_out="wlan0:wifi:disconnected\n",
            connections_out=f"Birch:{_UUID_1}:802-11-wireless:yes:10:\n",
            details={_UUID_1: "802-11-wireless.mode:infrastructure\n"},
        )
        logs: list[str] = []
        rc = mod.run_tick(
            state_file,
            nmcli_runner=fake,
            clock=lambda: 900.0,
            wall_clock=lambda: 1700000900.0,
            emit=logs.append,
        )
        assert rc == 0
        assert not any("up" in cmd for cmd, _ in fake.calls)
        repaired = json.loads(state_file.read_text(encoding="utf-8"))
        assert repaired["devices"]["wlan0"]["first_seen_down"] == 900.0
        assert repaired["devices"]["wlan0"]["failed_attempts"] == 0

        # A corrupt state file is also rewritten when the link is connected (no state delta).
        connected_state = tmp_path / "corrupt_connected.json"
        connected_state.write_text("{corrupt", encoding="utf-8")
        fake_connected = _FakeNmcli(mod, device_out="wlan0:wifi:connected\n")
        assert mod.run_tick(connected_state, nmcli_runner=fake_connected, emit=lambda _: None) == 0
        assert json.loads(connected_state.read_text(encoding="utf-8")) == {
            "devices": {},
            "version": 1,
        }

    def test_unwritable_state_file_exits_zero_without_traceback(self, tmp_path: Path) -> None:
        mod = _load_watchdog()
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("file", encoding="utf-8")
        unwritable = blocker / "state.json"

        assert mod.save_state(unwritable, mod.WatchdogState()) is False

        fake = _FakeNmcli(
            mod,
            device_out="wlan0:wifi:disconnected\n",
            connections_out=f"Birch:{_UUID_1}:802-11-wireless:yes:10:\n",
            details={_UUID_1: "802-11-wireless.mode:infrastructure\n"},
        )
        logs: list[str] = []
        rc = mod.run_tick(
            unwritable,
            nmcli_runner=fake,
            clock=lambda: 100.0,
            wall_clock=lambda: 1700000100.0,
            emit=logs.append,
        )
        assert rc == 0
        assert any("event=state_write_error" in line for line in logs)

    def test_expected_conditions_exit_zero_with_one_line(self, tmp_path: Path) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"

        def missing_nmcli(_cmd: Sequence[str], _timeout: float) -> Any:
            raise FileNotFoundError("nmcli")

        logs_missing: list[str] = []
        assert mod.run_tick(state_file, nmcli_runner=missing_nmcli, emit=logs_missing.append) == 0
        assert len(logs_missing) == 1
        assert "nmcli_missing" in logs_missing[0]

        def timeout_nmcli(cmd: Sequence[str], timeout: float) -> Any:
            raise subprocess.TimeoutExpired(cmd=list(cmd), timeout=timeout)

        logs_timeout: list[str] = []
        assert mod.run_tick(state_file, nmcli_runner=timeout_nmcli, emit=logs_timeout.append) == 0
        assert len(logs_timeout) == 1
        assert "nmcli_timeout" in logs_timeout[0]

        for nm_res in (
            mod.CommandResult(8, "", ""),
            mod.CommandResult(1, "", "Error: NetworkManager is not running.\n"),
            mod.CommandResult(1, "", "Error: Could not create NMClient object.\n"),
        ):
            logs_stopped: list[str] = []
            assert (
                mod.run_tick(
                    state_file,
                    nmcli_runner=lambda _c, _t, r=nm_res: r,
                    emit=logs_stopped.append,
                )
                == 0
            )
            assert len(logs_stopped) == 1
            assert "networkmanager_not_running" in logs_stopped[0]

        fake_no_wifi = _FakeNmcli(
            mod,
            device_out="eth0:ethernet:connected\np2p-dev-wlan0:wifi-p2p:disconnected\n",
        )
        logs_no_wifi: list[str] = []
        assert mod.run_tick(state_file, nmcli_runner=fake_no_wifi, emit=logs_no_wifi.append) == 0
        assert len(logs_no_wifi) == 1
        assert "no_wifi_device" in logs_no_wifi[0]

        def permission_denied_nmcli(_cmd: Sequence[str], _timeout: float) -> Any:
            raise PermissionError("nmcli not executable")

        logs_perm: list[str] = []
        assert (
            mod.run_tick(state_file, nmcli_runner=permission_denied_nmcli, emit=logs_perm.append)
            == 0
        )
        assert len(logs_perm) == 1
        assert "nmcli_unusable" in logs_perm[0]

        query_calls = 0

        def nmcli_nonzero(_cmd: Sequence[str], _timeout: float) -> Any:
            nonlocal query_calls
            query_calls += 1
            return mod.CommandResult(1, "", "Error: D-Bus failure\n" + ("z" * 300))

        logs_err: list[str] = []
        assert mod.run_tick(state_file, nmcli_runner=nmcli_nonzero, emit=logs_err.append) == 0
        assert query_calls == 1
        assert len(logs_err) == 1
        assert "\n" not in logs_err[0]
        assert len(logs_err[0]) <= 260
        assert "reason=nmcli_error" in logs_err[0]
        assert "cmd=radio" in logs_err[0]
        assert "rc=1" in logs_err[0]

    def test_run_tick_emits_seen_down_attempt_and_recovered_logs(self, tmp_path: Path) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        fake = _FakeNmcli(
            mod,
            connections_out=f"Cedar:{_UUID_1}:802-11-wireless:yes:10:\n",
            details={_UUID_1: "802-11-wireless.mode:infrastructure\n"},
            up_results={_UUID_1: (0, "")},
        )
        logs_t1: list[str] = []
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 100.0,
                wall_clock=lambda: 1700000100.0,
                emit=logs_t1.append,
            )
            == 0
        )
        assert logs_t1 == ["event=seen_down device=wlan0 grace_s=180"]

        logs_t2: list[str] = []
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 280.0,
                wall_clock=lambda: 1700000280.0,
                emit=logs_t2.append,
            )
            == 0
        )
        assert f"event=attempt device=wlan0 uuid={_UUID_1}" in logs_t2
        assert f"event=success device=wlan0 uuid={_UUID_1} reconnects=1" in logs_t2

        # Down again, then recovered on its own before grace elapses.
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 400.0,
                wall_clock=lambda: 1700000400.0,
                emit=lambda _line: None,
            )
            == 0
        )
        fake.device_out = "wlan0:wifi:connected\n"
        logs_t4: list[str] = []
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 460.0,
                wall_clock=lambda: 1700000460.0,
                emit=logs_t4.append,
            )
            == 0
        )
        assert logs_t4 == ["event=recovered device=wlan0"]

    def test_unreadable_profile_details_are_skipped_as_ineligible(self, tmp_path: Path) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        # details={} causes _FakeNmcli to return rc=10 for `connection show uuid`.
        fake = _FakeNmcli(
            mod,
            connections_out=f"Mystery:{_UUID_1}:802-11-wireless:yes:50:\n",
            details={},
        )
        for now in (100.0, 300.0):
            assert (
                mod.run_tick(
                    state_file,
                    nmcli_runner=fake,
                    clock=lambda t=now: t,
                    wall_clock=lambda t=now: 1700000000.0 + t,
                    emit=lambda _line: None,
                )
                == 0
            )
        assert [cmd for cmd, _ in fake.calls if "up" in cmd] == []

    def test_timeout_on_first_profile_still_tries_second_profile(self, tmp_path: Path) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        current_t = 100.0
        base = _FakeNmcli(
            mod,
            connections_out=(
                f"Primary:{_UUID_1}:802-11-wireless:yes:20:\n"
                f"Backup:{_UUID_2}:802-11-wireless:yes:10:\n"
            ),
            details={
                _UUID_1: "802-11-wireless.mode:infrastructure\n",
                _UUID_2: "802-11-wireless.mode:infrastructure\n",
            },
            up_results={
                _UUID_1: subprocess.TimeoutExpired(
                    cmd=["nmcli", "--wait", "45", "connection", "up", "uuid", _UUID_1],
                    timeout=50.0,
                ),
                _UUID_2: (0, ""),
            },
        )

        def advancing_runner(cmd: Sequence[str], timeout: float) -> Any:
            nonlocal current_t
            if "up" in cmd:
                current_t += 45.0
            return base(cmd, timeout)

        logs: list[str] = []
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=advancing_runner,
                clock=lambda: current_t,
                wall_clock=lambda: 1700000000.0 + current_t,
                emit=logs.append,
            )
            == 0
        )
        current_t = 280.0
        logs.clear()
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=advancing_runner,
                clock=lambda: current_t,
                wall_clock=lambda: 1700000000.0 + current_t,
                emit=logs.append,
            )
            == 0
        )
        up_uuids = [cmd[cmd.index("uuid") + 1] for cmd, _ in base.calls if "up" in cmd]
        assert up_uuids == [_UUID_1, _UUID_2]
        assert any("rc=timeout" in line for line in logs)
        assert any(f"event=success device=wlan0 uuid={_UUID_2}" in line for line in logs)
        saved, was_corrupt = mod.load_state(state_file)
        assert not was_corrupt
        assert saved.devices["wlan0"].failed_attempts == 0
        assert saved.devices["wlan0"].reconnect_count == 1

    def test_two_disconnected_devices_both_attempted_in_one_tick(self, tmp_path: Path) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        fake = _FakeNmcli(
            mod,
            device_out="wlan0:wifi:disconnected\nwlan1:wifi:disconnected\n",
            connections_out=(
                f"NetZero:{_UUID_1}:802-11-wireless:yes:20:\n"
                f"NetOne:{_UUID_2}:802-11-wireless:yes:10:\n"
            ),
            details={
                _UUID_1: "802-11-wireless.mode:infrastructure\nconnection.interface-name:wlan0\n",
                _UUID_2: "802-11-wireless.mode:infrastructure\nconnection.interface-name:wlan1\n",
            },
            up_results={_UUID_1: (0, ""), _UUID_2: (0, "")},
        )
        logs: list[str] = []
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 100.0,
                wall_clock=lambda: 1700000100.0,
                emit=logs.append,
            )
            == 0
        )
        logs.clear()
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 280.0,
                wall_clock=lambda: 1700000280.0,
                emit=logs.append,
            )
            == 0
        )
        up_pairs = [
            (cmd[cmd.index("ifname") + 1], cmd[cmd.index("uuid") + 1])
            for cmd, _ in fake.calls
            if "up" in cmd
        ]
        assert up_pairs == [("wlan0", _UUID_1), ("wlan1", _UUID_2)]
        saved, was_corrupt = mod.load_state(state_file)
        assert not was_corrupt
        assert saved.devices["wlan0"].reconnect_count == 1
        assert saved.devices["wlan1"].reconnect_count == 1

    def test_grace_restarts_after_networkmanager_outage_while_preserving_backoff(
        self, tmp_path: Path
    ) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        mod.save_state(
            state_file,
            mod.WatchdogState(
                devices={
                    "wlan0": mod.DeviceState(
                        failed_attempts=2,
                        next_attempt_at=350.0,
                        last_success_at=50.0,
                        reconnect_count=1,
                    )
                }
            ),
        )
        fake = _FakeNmcli(
            mod,
            connections_out=f"Cedar:{_UUID_1}:802-11-wireless:yes:10:\n",
            details={_UUID_1: "802-11-wireless.mode:infrastructure\n"},
            up_results={_UUID_1: (0, "")},
        )

        def nm_stopped(_cmd: Sequence[str], _timeout: float) -> Any:
            return mod.CommandResult(8, "", "Error: NetworkManager is not running.\n")

        logs: list[str] = []
        # Tick 1: down observed, grace starts at t=100.
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 100.0,
                wall_clock=lambda: 1700000100.0,
                emit=logs.append,
            )
            == 0
        )
        # Ticks 2 & 3: NetworkManager is away (exit 8).
        for now in (220.0, 340.0):
            assert (
                mod.run_tick(
                    state_file,
                    nmcli_runner=nm_stopped,
                    clock=lambda t=now: t,
                    wall_clock=lambda t=now: 1700000000.0 + t,
                    emit=logs.append,
                )
                == 0
            )
        # Tick 4: NM returns at t=400 (> 100+180 and > next_attempt_at=350).
        # Grace must restart instead of attempting immediately; back-off stays intact.
        logs.clear()
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 400.0,
                wall_clock=lambda: 1700000400.0,
                emit=logs.append,
            )
            == 0
        )
        assert [cmd for cmd, _ in fake.calls if "up" in cmd] == []
        saved, was_corrupt = mod.load_state(state_file)
        assert not was_corrupt
        assert saved.devices["wlan0"].first_seen_down == 400.0
        assert saved.devices["wlan0"].failed_attempts == 2
        assert saved.devices["wlan0"].next_attempt_at == 350.0
        assert any("event=seen_down" in line for line in logs)

        # Tick 5: after full 180 s grace since NM came back, reconnect runs.
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 580.0,
                wall_clock=lambda: 1700000580.0,
                emit=logs.append,
            )
            == 0
        )
        assert len([cmd for cmd, _ in fake.calls if "up" in cmd]) == 1

    @pytest.mark.parametrize(
        "fail_stage", ["device_status", "connection_show", "connection_detail"]
    )
    def test_grace_clears_when_later_nmcli_query_fails(
        self, tmp_path: Path, fail_stage: str
    ) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        mod.save_state(
            state_file,
            mod.WatchdogState(
                devices={
                    "wlan0": mod.DeviceState(
                        first_seen_down=100.0,
                        failed_attempts=2,
                        next_attempt_at=350.0,
                    )
                }
            ),
        )
        base = _FakeNmcli(
            mod,
            connections_out=f"Cedar:{_UUID_1}:802-11-wireless:yes:10:\n",
            details={_UUID_1: "802-11-wireless.mode:infrastructure\n"},
        )

        def fail_on_stage(cmd: Sequence[str], timeout: float) -> Any:
            argv = list(cmd)
            if fail_stage == "device_status" and argv[-2:] == ["device", "status"]:
                return mod.CommandResult(8, "", "Error: NetworkManager is not running.\n")
            if fail_stage == "connection_show" and argv[-2:] == ["connection", "show"]:
                return mod.CommandResult(8, "", "Error: NetworkManager is not running.\n")
            if fail_stage == "connection_detail" and argv[-4:-1] == ["connection", "show", "uuid"]:
                return mod.CommandResult(8, "", "Error: NetworkManager is not running.\n")
            return base(cmd, timeout)

        logs: list[str] = []
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fail_on_stage,
                clock=lambda: 220.0,
                wall_clock=lambda: 1700000220.0,
                emit=logs.append,
            )
            == 0
        )
        assert logs == ["event=skip reason=networkmanager_not_running"]
        saved, was_corrupt = mod.load_state(state_file)
        assert not was_corrupt
        assert saved.devices["wlan0"].first_seen_down is None
        assert saved.devices["wlan0"].failed_attempts == 2
        assert saved.devices["wlan0"].next_attempt_at == 350.0

    def test_connection_up_timeout_backs_off_and_exits_zero(self, tmp_path: Path) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        fake = _FakeNmcli(
            mod,
            connections_out=f"Lichen-Camp:{_UUID_1}:802-11-wireless:yes:10:\n",
            details={_UUID_1: "802-11-wireless.mode:infrastructure\n"},
            up_results={
                _UUID_1: subprocess.TimeoutExpired(
                    cmd=["nmcli", "--wait", "45", "connection", "up", "uuid", _UUID_1],
                    timeout=55.0,
                )
            },
        )
        logs: list[str] = []
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 100.0,
                wall_clock=lambda: 1700000100.0,
                emit=logs.append,
            )
            == 0
        )
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 280.0,
                wall_clock=lambda: 1700000280.0,
                emit=logs.append,
            )
            == 0
        )
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        assert saved["devices"]["wlan0"]["failed_attempts"] == 1
        assert saved["devices"]["wlan0"]["next_attempt_at"] == 400.0
        assert any("event=failure" in line and "timeout" in line for line in logs)
        assert any("event=backoff" in line for line in logs)

    def test_slow_attempts_stop_within_tick_budget_and_record_backoff(self, tmp_path: Path) -> None:
        mod = _load_watchdog()
        connections = "\n".join(
            [
                f"TopNet:{_UUID_1}:802-11-wireless:yes:30:",
                f"MidNet:{_UUID_2}:802-11-wireless:yes:20:",
                f"LowNet:{_UUID_3}:802-11-wireless:yes:10:",
            ]
        )
        details = {
            uuid: "802-11-wireless.mode:infrastructure\nconnection.interface-name:--\n"
            for uuid in (_UUID_1, _UUID_2, _UUID_3)
        }

        # (step_s, expected_per_tick_counts) across the ticks needed to try all 3 profiles
        for step_s, expected_counts in ((55.0, [1, 1, 1]), (45.0, [2, 1])):
            state_file = tmp_path / f"state_{int(step_s)}.json"
            now = [100.0]

            base_fake = _FakeNmcli(
                mod,
                connections_out=connections,
                details=details,
                up_results={
                    uuid: (3, "Error: Timeout 45 sec expired.")
                    for uuid in (_UUID_1, _UUID_2, _UUID_3)
                },
            )

            def slow_runner(
                cmd: Sequence[str],
                timeout: float,
                *,
                _fake: _FakeNmcli = base_fake,
                _now: list[float] = now,
                _step: float = step_s,
            ) -> Any:
                res = _fake(cmd, timeout)
                if "up" in cmd:
                    _now[0] += _step
                return res

            logs: list[str] = []
            assert (
                mod.run_tick(
                    state_file,
                    nmcli_runner=slow_runner,
                    clock=lambda _n=now: _n[0],
                    wall_clock=lambda _n=now: 1700000000.0 + _n[0],
                    emit=logs.append,
                )
                == 0
            )
            now[0] += 180.0
            seen_uuids: list[str] = []
            for tick_idx, expected_count in enumerate(expected_counts):
                if tick_idx > 0:
                    now[0] += 120.0
                calls_before = len(base_fake.calls)
                tick_start = now[0]
                assert (
                    mod.run_tick(
                        state_file,
                        nmcli_runner=slow_runner,
                        clock=lambda _n=now: _n[0],
                        wall_clock=lambda _n=now: 1700000000.0 + _n[0],
                        emit=logs.append,
                    )
                    == 0
                )
                tick_up_calls = [cmd for cmd, _ in base_fake.calls[calls_before:] if "up" in cmd]
                assert len(tick_up_calls) == expected_count
                assert now[0] - tick_start < 120.0
                seen_uuids.extend(cmd[cmd.index("uuid") + 1] for cmd in tick_up_calls)

                saved = json.loads(state_file.read_text(encoding="utf-8"))
                if tick_idx < len(expected_counts) - 1:
                    assert saved["devices"]["wlan0"]["failed_attempts"] == 0
                    assert saved["devices"]["wlan0"]["next_attempt_at"] is None
                    assert any("event=budget_exceeded" in line for line in logs)
                else:
                    assert saved["devices"]["wlan0"]["failed_attempts"] == 1
                    assert saved["devices"]["wlan0"]["next_attempt_at"] == now[0] + 120.0
                    assert saved["devices"]["wlan0"]["tried_uuids"] == []
                    assert any("event=backoff" in line for line in logs)

            assert seen_uuids == [_UUID_1, _UUID_2, _UUID_3]

    @pytest.mark.parametrize(
        ("query_cost_s", "expected_ticks_to_connect"),
        [(0.3, 2), (1.0, 3)],
    )
    def test_slow_first_profiles_do_not_starve_lower_priority_profiles(
        self,
        tmp_path: Path,
        query_cost_s: float,
        expected_ticks_to_connect: int,
    ) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        connections = "\n".join(
            [
                f"TopNet:{_UUID_1}:802-11-wireless:yes:30:",
                f"MidNet:{_UUID_2}:802-11-wireless:yes:20:",
                f"LowNet:{_UUID_3}:802-11-wireless:yes:10:",
            ]
        )
        details = {
            uuid: "802-11-wireless.mode:infrastructure\nconnection.interface-name:--\n"
            for uuid in (_UUID_1, _UUID_2, _UUID_3)
        }
        now = [100.0]
        base_fake = _FakeNmcli(
            mod,
            connections_out=connections,
            details=details,
            up_results={
                _UUID_1: (3, "Error: Timeout 45 sec expired."),
                _UUID_2: (3, "Error: Timeout 45 sec expired."),
                _UUID_3: (0, ""),
            },
        )

        def timed_runner(cmd: Sequence[str], timeout: float) -> Any:
            res = base_fake(cmd, timeout)
            if "up" in cmd:
                uuid = cmd[cmd.index("uuid") + 1]
                now[0] += 2.0 if uuid == _UUID_3 else 45.0
            else:
                now[0] += query_cost_s
            return res

        logs: list[str] = []
        # Initial seen_down tick.
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=timed_runner,
                clock=lambda: now[0],
                wall_clock=lambda: 1700000000.0 + now[0],
                emit=logs.append,
            )
            == 0
        )
        now[0] += 180.0
        for tick_idx in range(expected_ticks_to_connect):
            if tick_idx > 0:
                now[0] += 120.0
            tick_start = now[0]
            assert (
                mod.run_tick(
                    state_file,
                    nmcli_runner=timed_runner,
                    clock=lambda: now[0],
                    wall_clock=lambda: 1700000000.0 + now[0],
                    emit=logs.append,
                )
                == 0
            )
            assert now[0] - tick_start < 120.0

        up_uuids = [cmd[cmd.index("uuid") + 1] for cmd, _ in base_fake.calls if "up" in cmd]
        assert up_uuids == [_UUID_1, _UUID_2, _UUID_3]
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        assert saved["devices"]["wlan0"]["reconnect_count"] == 1
        assert saved["devices"]["wlan0"]["failed_attempts"] == 0
        assert saved["devices"]["wlan0"]["first_seen_down"] is None
        assert saved["devices"]["wlan0"]["tried_uuids"] == []
        assert any("event=success" in line and _UUID_3 in line for line in logs)

    def test_killed_attempt_already_persisted_backoff_state(self, tmp_path: Path) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        connections = "\n".join(
            [
                f"TopNet:{_UUID_1}:802-11-wireless:yes:30:",
                f"MidNet:{_UUID_2}:802-11-wireless:yes:20:",
            ]
        )
        details = {uuid: "802-11-wireless.mode:infrastructure\n" for uuid in (_UUID_1, _UUID_2)}
        fake = _FakeNmcli(
            mod,
            connections_out=connections,
            details=details,
            up_results={
                _UUID_1: (4, "Error: Connection activation failed"),
            },
        )

        def killing_runner(cmd: Sequence[str], timeout: float) -> Any:
            if "up" in cmd and _UUID_2 in cmd:
                raise SystemExit(143)
            return fake(cmd, timeout)

        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=killing_runner,
                clock=lambda: 100.0,
                wall_clock=lambda: 1700000100.0,
                emit=lambda _line: None,
            )
            == 0
        )
        with pytest.raises(SystemExit):
            mod.run_tick(
                state_file,
                nmcli_runner=killing_runner,
                clock=lambda: 280.0,
                wall_clock=lambda: 1700000280.0,
                emit=lambda _line: None,
            )
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        assert saved["devices"]["wlan0"]["failed_attempts"] == 1
        assert saved["devices"]["wlan0"]["next_attempt_at"] == 400.0

    def test_terse_escaping_and_log_and_command_redaction(self, tmp_path: Path) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        tricky_name_1 = "Cedar:Field\\5G"
        tricky_name_2 = "Moss\\Trailing\\"
        tricky_name_ap = "Station-AP:Setup"

        parsed_line = mod.parse_terse_line(
            f"{_escape_terse(tricky_name_2)}:{_UUID_2}:802-11-wireless:yes:15"
        )
        assert parsed_line == [tricky_name_2, _UUID_2, "802-11-wireless", "yes", "15"]

        connections = "\n".join(
            [
                f"{_escape_terse(tricky_name_ap)}:{_UUID_AP}:802-11-wireless:yes:99:",
                f"{_escape_terse(tricky_name_2)}:{_UUID_2}:802-11-wireless:yes:15:",
                f"{_escape_terse(tricky_name_1)}:{_UUID_1}:802-11-wireless:yes:25:",
            ]
        )
        details = {
            _UUID_AP: "802-11-wireless.mode:ap\nconnection.interface-name:--\n",
            _UUID_1: "802-11-wireless.mode:infrastructure\nconnection.interface-name:wlan0\n",
            _UUID_2: "802-11-wireless.mode:infrastructure\nconnection.interface-name:\n",
        }
        long_stderr = (
            f"Error: Connection '{tricky_name_1}' failed on line 1\n"
            + ("x" * 300)
            + f" mentioning {tricky_name_2}"
        )
        fake = _FakeNmcli(
            mod,
            device_out="eth0:ethernet:connected\nwlan0:wifi:disconnected\n",
            connections_out=connections,
            details=details,
            up_results={
                _UUID_1: (4, long_stderr),
                _UUID_2: (4, f"Error: '{tricky_name_2}' secrets missing"),
            },
        )
        logs: list[str] = []
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 10.0,
                wall_clock=lambda: 1700000010.0,
                emit=logs.append,
            )
            == 0
        )
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 200.0,
                wall_clock=lambda: 1700000200.0,
                emit=logs.append,
            )
            == 0
        )

        _assert_allowed_commands(
            fake.calls,
            allowed_uuids={_UUID_1, _UUID_2, _UUID_AP},
            allowed_devices={"wlan0"},
            forbidden_substrings=_INVENTED_NAMES,
        )
        up_cmds = [cmd for cmd, _ in fake.calls if "up" in cmd]
        assert up_cmds == [
            ["nmcli", "--wait", "45", "connection", "up", "uuid", _UUID_1, "ifname", "wlan0"],
            ["nmcli", "--wait", "45", "connection", "up", "uuid", _UUID_2, "ifname", "wlan0"],
        ]

        assert logs, "Expected log lines for seen_down, attempts, failures, and backoff"
        for line in logs:
            assert "\n" not in line and "\r" not in line
            for name in _INVENTED_NAMES:
                assert name not in line, f"Profile name {name!r} leaked into log line: {line!r}"
            if "event=failure" in line:
                assert "rc=4" in line
                stderr_part = line.split("stderr=", 1)[1]
                assert len(stderr_part) <= 200

        state_text = state_file.read_text(encoding="utf-8")
        for name in _INVENTED_NAMES:
            assert name not in state_text

    def test_redaction_handles_double_spaces_and_distinct_ssid(self, tmp_path: Path) -> None:
        mod = _load_watchdog()
        spaced_name = "Camp  North"
        sanitized = mod.sanitize_stderr(
            f"Error: Connection '{spaced_name}' failed to activate",
            [spaced_name],
        )
        assert "Camp  North" not in sanitized
        assert "Camp North" not in sanitized
        assert "<redacted>" in sanitized

        # Single-char names redact quoted forms only; overlapping names match longest-first.
        assert (
            mod.sanitize_stderr("Error: Activation failed for 'a'", ["a"])
            == "Error: Activation failed for '<redacted>'"
        )
        assert (
            mod.sanitize_stderr("Error: 'Camp North' failed", ["Camp", "Camp North"])
            == "Error: '<redacted>' failed"
        )

        # Profile name differs from 802-11-wireless.ssid (multiline output is not escaped);
        # both must be redacted from stderr even with colons, backslashes, and double spaces.
        profile_alias = "StationAlias"
        distinct_ssid = "Hidden:Moss\\Trail  5G"
        state_file = tmp_path / "state.json"
        fake = _FakeNmcli(
            mod,
            connections_out=f"{profile_alias}:{_UUID_1}:802-11-wireless:yes:10:\n",
            details={
                _UUID_1: (
                    "802-11-wireless.mode:infrastructure\n"
                    "connection.interface-name:--\n"
                    f"802-11-wireless.ssid:{distinct_ssid}\n"
                )
            },
            up_results={
                _UUID_1: (
                    4,
                    f"Error: No network with SSID '{distinct_ssid}' for '{profile_alias}'.",
                )
            },
        )
        logs: list[str] = []
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 100.0,
                wall_clock=lambda: 1700000100.0,
                emit=logs.append,
            )
            == 0
        )
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 300.0,
                wall_clock=lambda: 1700000300.0,
                emit=logs.append,
            )
            == 0
        )
        assert any("event=failure" in line for line in logs)
        for line in logs:
            assert profile_alias not in line
            assert distinct_ssid not in line
            assert "Hidden:Moss\\Trail 5G" not in line

    def test_profile_detail_parsing_handles_blank_as_infrastructure_and_rejects_missing(
        self,
    ) -> None:
        mod = _load_watchdog()
        assert mod.parse_profile_details(
            "802-11-wireless.mode:infrastructure\n"
            "connection.interface-name:wlan0\n"
            "802-11-wireless.ssid:Birch:Moss\\Trail\n"
        ) == ("infrastructure", "wlan0", "Birch:Moss\\Trail")
        assert mod.parse_profile_details(
            "802-11-wireless.mode:\nconnection.interface-name:--\n"
        ) == ("infrastructure", None, None)
        assert mod.parse_profile_details(
            "802-11-wireless.mode:--\nconnection.interface-name:\n802-11-wireless.ssid:--\n"
        ) == ("infrastructure", None, None)
        assert mod.parse_profile_details(
            "802-11-wireless.mode:ap\nconnection.interface-name:wlan0\n"
        ) == ("ap", "wlan0", None)
        assert mod.parse_profile_details("connection.interface-name:wlan0\n") == (
            None,
            "wlan0",
            None,
        )

    def test_runtime_directory_resolution(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        mod = _load_watchdog()
        monkeypatch.setenv("RUNTIME_DIRECTORY", str(tmp_path))
        assert mod.resolve_state_path() == tmp_path / "state.json"

        monkeypatch.delenv("RUNTIME_DIRECTORY", raising=False)
        assert mod.resolve_state_path() == Path("/run/silvasonic-wifi-watchdog/state.json")

    def test_decide_radio_off_with_eligible_profiles_clears_outage_state(self) -> None:
        mod = _load_watchdog()
        facts = mod.NetworkFacts(
            wifi_radio_enabled=False,
            devices=(mod.WifiDevice("wlan0", "disconnected"),),
            profiles=(mod.WifiProfile(_UUID_1, "802-11-wireless", True, 10, "infrastructure"),),
        )
        prev = mod.WatchdogState(
            devices={
                "wlan0": mod.DeviceState(
                    first_seen_down=100.0,
                    failed_attempts=3,
                    next_attempt_at=900.0,
                    last_success_at=50.0,
                    reconnect_count=2,
                )
            }
        )
        decision = mod.decide(facts, prev, now=500.0)
        assert decision.actions == ()
        assert decision.logs == ()
        dev_after = decision.state.devices["wlan0"]
        assert dev_after.first_seen_down is None
        assert dev_after.failed_attempts == 0
        assert dev_after.next_attempt_at is None
        assert dev_after.last_success_at == 50.0
        assert dev_after.reconnect_count == 2

    def test_run_nmcli_sets_c_locale_and_passes_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_watchdog()
        recorded: dict[str, Any] = {}

        def fake_subprocess_run(
            cmd: list[str],
            *,
            capture_output: bool,
            text: bool,
            timeout: float,
            check: bool,
            env: dict[str, str],
            encoding: str | None = None,
            errors: str | None = None,
        ) -> subprocess.CompletedProcess[str]:
            recorded["cmd"] = cmd
            recorded["capture_output"] = capture_output
            recorded["text"] = text
            recorded["timeout"] = timeout
            recorded["check"] = check
            recorded["env"] = env
            recorded["encoding"] = encoding
            recorded["errors"] = errors
            return subprocess.CompletedProcess(cmd, 0, "enabled:enabled\n", "")

        monkeypatch.setattr(mod.subprocess, "run", fake_subprocess_run)
        result = mod.run_nmcli(["nmcli", "radio", "all"], 12.5)
        assert result == mod.CommandResult(0, "enabled:enabled\n", "")
        assert recorded["cmd"] == ["nmcli", "radio", "all"]
        assert recorded["timeout"] == 12.5
        assert recorded["capture_output"] is True
        assert recorded["text"] is True
        assert recorded["check"] is False
        assert recorded["env"]["LC_ALL"] == "C"
        assert recorded["env"]["LANG"] == "C"
        assert recorded["encoding"] == "utf-8"
        assert recorded["errors"] == "replace"

    def test_run_nmcli_replaces_non_utf8_output(self) -> None:
        mod = _load_watchdog()
        result = mod.run_nmcli(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(b'ok\\xff\\n'); "
                "sys.stderr.buffer.write(b'err\\xfe\\n')",
            ],
            5.0,
        )
        assert result.returncode == 0
        assert result.stdout == "ok\ufffd\n"
        assert result.stderr == "err\ufffd\n"

    def test_main_exits_zero_and_run_tick_defaults_to_monotonic_clock(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        mod = _load_watchdog()
        assert inspect.signature(mod.run_tick).parameters["clock"].default is time.monotonic

        monkeypatch.setenv("RUNTIME_DIRECTORY", str(tmp_path))
        calls: list[tuple[list[str], float]] = []

        def fake_run_nmcli(cmd: Sequence[str], timeout: float) -> Any:
            calls.append((list(cmd), timeout))
            return mod.CommandResult(8, "", "NetworkManager is not running.")

        monkeypatch.setattr(mod, "run_nmcli", fake_run_nmcli)
        assert mod.main() == 0
        assert len(calls) == 1
        assert calls[0][0][-2:] == ["radio", "all"]
        assert capsys.readouterr().out.strip() == "event=skip reason=networkmanager_not_running"

    def test_parsers_reject_option_like_device_names_and_uuids(self) -> None:
        mod = _load_watchdog()
        devices = mod.parse_wifi_devices(
            "-wlan0:wifi:disconnected\n--evil:wifi:disconnected\nwlan0:wifi:disconnected\n"
        )
        assert devices == (mod.WifiDevice("wlan0", "disconnected"),)

        summaries, _names = mod.parse_connection_summaries(
            f"BadNet:--bad-uuid:802-11-wireless:yes:10:\n"
            f"GoodNet:{_UUID_1}:802-11-wireless:yes:not-an-int:\n"
        )
        assert [s.uuid for s in summaries] == [_UUID_1]
        assert summaries[0].autoconnect_priority == 0

    @pytest.mark.parametrize(
        ("up_outcome", "expected_reason"),
        [
            (FileNotFoundError("nmcli"), "nmcli_missing"),
            (PermissionError("nmcli"), "nmcli_unusable"),
            ((8, "Error: NetworkManager is not running.\n"), "networkmanager_not_running"),
        ],
    )
    def test_nmcli_unavailable_during_connection_up_exits_zero_and_rolls_back_presave(
        self, tmp_path: Path, up_outcome: tuple[int, str] | Exception, expected_reason: str
    ) -> None:
        mod = _load_watchdog()
        state_file = tmp_path / "state.json"
        fake = _FakeNmcli(
            mod,
            connections_out=f"Cedar:{_UUID_1}:802-11-wireless:yes:10:\n",
            details={_UUID_1: "802-11-wireless.mode:infrastructure\n"},
            up_results={_UUID_1: up_outcome},
        )
        logs: list[str] = []
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 100.0,
                wall_clock=lambda: 1700000100.0,
                emit=logs.append,
            )
            == 0
        )
        logs.clear()
        assert (
            mod.run_tick(
                state_file,
                nmcli_runner=fake,
                clock=lambda: 300.0,
                wall_clock=lambda: 1700000300.0,
                emit=logs.append,
            )
            == 0
        )
        assert any(f"reason={expected_reason}" in line for line in logs)
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        assert saved["devices"]["wlan0"]["failed_attempts"] == 0
        assert saved["devices"]["wlan0"]["first_seen_down"] is None

    def test_no_unit_test_reaches_real_nmcli_subprocess(self, _nmcli_path_guard: Path) -> None:
        assert shutil.which("nmcli") == str(_nmcli_path_guard.parent / "nmcli")
        invocations = (
            _nmcli_path_guard.read_text(encoding="utf-8").splitlines()
            if _nmcli_path_guard.exists()
            else []
        )
        assert invocations == []


# --- R3: systemd unit files & station playbook checks -----------------------


class _CasePreservingConfigParser(configparser.ConfigParser):
    """``ConfigParser`` that keeps systemd directive names case-sensitive."""

    def optionxform(self, optionstr: str) -> str:
        return optionstr


def _parse_unit(path: Path) -> _CasePreservingConfigParser:
    assert path.is_file(), f"Missing systemd unit file: {path}"
    parser = _CasePreservingConfigParser(interpolation=None)
    parser.read_string(path.read_text(encoding="utf-8"), source=str(path))
    return parser


def _assert_names_no_silvasonic_unit(parser: _CasePreservingConfigParser) -> None:
    forbidden_dep_keys = {"Requires", "PartOf", "BindsTo", "Requisite", "Conflicts", "Wants"}
    if parser.has_section("Unit"):
        for key in forbidden_dep_keys:
            assert not parser.has_option("Unit", key), f"Forbidden unit dependency key: {key}"
    for section in parser.sections():
        for key, value in parser.items(section):
            if key in {"Description", "ExecStart", "RuntimeDirectory"}:
                continue
            lowered = value.lower()
            assert "silvasonic" not in lowered, (
                f"Unit file references a Silvasonic unit in [{section}] {key}={value!r}"
            )


def _watchdog_tasks(tasks: list[_EffectiveTask]) -> list[_EffectiveTask]:
    return [item for item in tasks if "wifi-watchdog" in item.tags]


def _mentions_watchdog(task: dict[str, Any]) -> bool:
    serialized = yaml.safe_dump(task)
    return "wifi-watchdog" in serialized or "wifi_watchdog" in serialized


def _is_install_action(task: dict[str, Any]) -> bool:
    if "ansible.builtin.copy" in task:
        dest = str(task["ansible.builtin.copy"].get("dest", ""))
        return dest in {_HOST_SCRIPT_PATH, _HOST_SERVICE_PATH, _HOST_TIMER_PATH}
    if "ansible.builtin.systemd_service" in task:
        params = task["ansible.builtin.systemd_service"]
        return params.get("state") in {"started", "restarted"} or params.get("enabled") is True
    return False


def _is_removal_action(task: dict[str, Any]) -> bool:
    if "ansible.builtin.systemd_service" in task:
        params = task["ansible.builtin.systemd_service"]
        if params.get("state") == "stopped" or params.get("enabled") is False:
            return True
        if params.get("daemon_reload") is True and "state" not in params:
            return True
    if "ansible.builtin.file" in task:
        params = task["ansible.builtin.file"]
        path = str(params.get("path", ""))
        return params.get("state") == "absent" and path in {
            _HOST_SCRIPT_PATH,
            _HOST_SERVICE_PATH,
            _HOST_TIMER_PATH,
            _HOST_RUNTIME_DIR,
        }
    return False


def _simulate_watchdog_tasks(
    play: dict[str, Any],
    *,
    extra_vars: Mapping[str, Any] | None = None,
    repo_files_exist: bool = True,
    host_script_exists: bool = False,
    host_service_exists: bool = False,
    host_timer_exists: bool = False,
    host_runtime_dir_exists: bool = False,
    timer_unit_changed: bool = False,
    timer_started_changed: bool = False,
) -> list[_EffectiveTask]:
    play_vars = play.get("vars", {})
    assert isinstance(play_vars, Mapping)
    context: dict[str, Any] = dict(play_vars)
    if extra_vars:
        context.update(extra_vars)

    ran: list[_EffectiveTask] = []
    for effective in _watchdog_tasks(_station_effective_tasks(play)):
        task = effective.task
        register = task.get("register")
        if not _evaluate_when(effective.when_clauses, context):
            if isinstance(register, str):
                context[register] = {"skipped": True, "changed": False}
            continue

        ran.append(effective)
        if not isinstance(register, str):
            continue

        if "ansible.builtin.stat" in task:
            path = str(task["ansible.builtin.stat"].get("path", ""))
            if "deploy/wifi-watchdog/" in path:
                exists = repo_files_exist
            elif path == _HOST_SCRIPT_PATH:
                exists = host_script_exists
            elif path == _HOST_SERVICE_PATH:
                exists = host_service_exists
            elif path == _HOST_TIMER_PATH:
                exists = host_timer_exists
            elif path == _HOST_RUNTIME_DIR:
                exists = host_runtime_dir_exists
            else:
                exists = False
            context[register] = {"changed": False, "stat": {"exists": exists}}
        elif "ansible.builtin.copy" in task:
            dest = str(task["ansible.builtin.copy"].get("dest", ""))
            changed = timer_unit_changed if dest == _HOST_TIMER_PATH else False
            context[register] = {"changed": changed}
        elif "ansible.builtin.file" in task:
            params = task["ansible.builtin.file"]
            path = str(params.get("path", ""))
            if params.get("state") == "absent":
                exists_map = {
                    _HOST_SCRIPT_PATH: host_script_exists,
                    _HOST_SERVICE_PATH: host_service_exists,
                    _HOST_TIMER_PATH: host_timer_exists,
                    _HOST_RUNTIME_DIR: host_runtime_dir_exists,
                }
                changed = exists_map.get(path, False)
            else:
                changed = False
            context[register] = {"changed": changed}
        elif "ansible.builtin.systemd_service" in task:
            state = task["ansible.builtin.systemd_service"].get("state")
            context[register] = {"changed": timer_started_changed if state == "started" else False}
        else:
            context[register] = {"changed": False}
    return ran


@pytest.mark.unit
class TestWifiWatchdogSystemdUnits:
    def test_service_unit_directives_and_isolation(self) -> None:
        unit = _parse_unit(_SERVICE_PATH)
        _assert_names_no_silvasonic_unit(unit)

        assert unit.has_section("Unit")
        assert unit.has_section("Service")
        assert not unit.has_section("Install")
        assert "NetworkManager.service" in unit.get("Unit", "After").split()

        expected_service = {
            "Type": "oneshot",
            "User": "root",
            "TimeoutStartSec": "120",
            "MemoryMax": "64M",
            "CPUQuota": "20%",
            "Nice": "10",
            "OOMScoreAdjust": "500",
            "NoNewPrivileges": "yes",
            "ProtectSystem": "strict",
            "ProtectHome": "yes",
            "PrivateTmp": "yes",
            "RuntimeDirectory": "silvasonic-wifi-watchdog",
            "RuntimeDirectoryPreserve": "yes",
        }
        for key, value in expected_service.items():
            assert unit.get("Service", key) == value

        exec_start = unit.get("Service", "ExecStart")
        assert exec_start == f"/usr/bin/python3 {_HOST_SCRIPT_PATH}"

    def test_service_unit_documents_radio_off_switch_and_device_disconnect_behavior(self) -> None:
        raw_text = _SERVICE_PATH.read_text(encoding="utf-8")
        assert "silvasonic_wifi: false" in raw_text
        assert "nmcli radio wifi off" in raw_text
        assert "device-level disconnect" in raw_text
        assert "reconnected on purpose" in raw_text

    def test_timer_unit_schedule_and_isolation(self) -> None:
        unit = _parse_unit(_TIMER_PATH)
        _assert_names_no_silvasonic_unit(unit)

        assert unit.has_section("Unit")
        assert unit.has_section("Timer")
        assert unit.has_section("Install")
        assert unit.get("Timer", "OnBootSec") == "3min"
        assert unit.get("Timer", "OnUnitActiveSec") == "2min"
        assert unit.get("Timer", "AccuracySec") == "30s"
        assert unit.get("Install", "WantedBy") == "timers.target"


@pytest.mark.unit
class TestWifiWatchdogPlaybook:
    def test_default_variable_is_true_and_all_tasks_tagged(self) -> None:
        play = _load_station_play()
        assert play["vars"]["silvasonic_wifi_watchdog"] is True

        all_tasks = _station_effective_tasks(play)
        tagged = _watchdog_tasks(all_tasks)
        assert tagged, "Expected wifi-watchdog tasks in deploy/prototype/station.yml"
        assert [t for t in all_tasks if _mentions_watchdog(t.task)] == tagged
        for item in tagged:
            assert {"wifi-watchdog", "wifi"}.issubset(item.tags)

    def test_default_true_installs_script_units_and_enables_timer(self) -> None:
        play = _load_station_play()
        ran = _simulate_watchdog_tasks(
            play,
            repo_files_exist=True,
            timer_unit_changed=False,
            timer_started_changed=True,
        )
        tasks = [item.task for item in ran]
        assert not [t for t in tasks if _is_removal_action(t)]

        copies = {
            t["ansible.builtin.copy"]["dest"]: t for t in tasks if "ansible.builtin.copy" in t
        }
        assert set(copies) == {_HOST_SCRIPT_PATH, _HOST_SERVICE_PATH, _HOST_TIMER_PATH}
        assert (
            copies[_HOST_SCRIPT_PATH]["ansible.builtin.copy"]["src"]
            == "{{ silvasonic_dir }}/deploy/wifi-watchdog/silvasonic-wifi-watchdog.py"
        )
        assert (
            copies[_HOST_SERVICE_PATH]["ansible.builtin.copy"]["src"]
            == "{{ silvasonic_dir }}/deploy/wifi-watchdog/silvasonic-wifi-watchdog.service"
        )
        assert (
            copies[_HOST_TIMER_PATH]["ansible.builtin.copy"]["src"]
            == "{{ silvasonic_dir }}/deploy/wifi-watchdog/silvasonic-wifi-watchdog.timer"
        )
        assert copies[_HOST_SCRIPT_PATH]["ansible.builtin.copy"]["mode"] == "0755"
        assert copies[_HOST_SERVICE_PATH]["ansible.builtin.copy"]["mode"] == "0644"
        assert copies[_HOST_TIMER_PATH]["ansible.builtin.copy"]["mode"] == "0644"
        for copy_task in copies.values():
            assert copy_task.get("become") is True
            assert copy_task["ansible.builtin.copy"].get("remote_src") is True
            assert copy_task["ansible.builtin.copy"].get("owner") == "root"
            assert copy_task["ansible.builtin.copy"].get("group") == "root"

        start_tasks = [
            t
            for t in tasks
            if "ansible.builtin.systemd_service" in t
            and t["ansible.builtin.systemd_service"].get("name") == "silvasonic-wifi-watchdog.timer"
            and t["ansible.builtin.systemd_service"].get("state") == "started"
        ]
        assert len(start_tasks) == 1
        assert start_tasks[0].get("become") is True
        assert start_tasks[0]["ansible.builtin.systemd_service"].get("enabled") is True
        assert start_tasks[0]["ansible.builtin.systemd_service"].get("daemon_reload") is True
        assert not any(
            "ansible.builtin.systemd_service" in t
            and t["ansible.builtin.systemd_service"].get("state") == "restarted"
            for t in tasks
        )

    def test_timer_change_restarts_timer_while_unchanged_run_is_idempotent(self) -> None:
        play = _load_station_play()
        ran_changed = _simulate_watchdog_tasks(
            play,
            repo_files_exist=True,
            timer_unit_changed=True,
            timer_started_changed=False,
        )
        assert any(
            "ansible.builtin.systemd_service" in item.task
            and item.task["ansible.builtin.systemd_service"].get("state") == "restarted"
            for item in ran_changed
        )

        ran_unchanged = _simulate_watchdog_tasks(
            play,
            repo_files_exist=True,
            timer_unit_changed=False,
            timer_started_changed=False,
        )
        assert not any(
            "ansible.builtin.systemd_service" in item.task
            and item.task["ansible.builtin.systemd_service"].get("state") == "restarted"
            for item in ran_unchanged
        )

    @pytest.mark.parametrize("disabled_val", [False, "false"])
    def test_false_stops_disables_and_removes_installed_watchdog(
        self, disabled_val: bool | str
    ) -> None:
        play = _load_station_play()
        ran = _simulate_watchdog_tasks(
            play,
            extra_vars={"silvasonic_wifi_watchdog": disabled_val},
            repo_files_exist=True,
            host_script_exists=True,
            host_service_exists=True,
            host_timer_exists=True,
            host_runtime_dir_exists=True,
        )
        tasks = [item.task for item in ran]
        assert not [t for t in tasks if _is_install_action(t)]

        stop_timer = [
            t
            for t in tasks
            if "ansible.builtin.systemd_service" in t
            and t["ansible.builtin.systemd_service"].get("name") == "silvasonic-wifi-watchdog.timer"
            and t["ansible.builtin.systemd_service"].get("state") == "stopped"
            and t["ansible.builtin.systemd_service"].get("enabled") is False
        ]
        assert len(stop_timer) == 1
        assert stop_timer[0].get("become") is True

        stop_service = [
            t
            for t in tasks
            if "ansible.builtin.systemd_service" in t
            and t["ansible.builtin.systemd_service"].get("name")
            == "silvasonic-wifi-watchdog.service"
            and t["ansible.builtin.systemd_service"].get("state") == "stopped"
        ]
        assert len(stop_service) == 1
        assert stop_service[0].get("become") is True

        removed = {
            t["ansible.builtin.file"]["path"]
            for t in tasks
            if "ansible.builtin.file" in t and t["ansible.builtin.file"].get("state") == "absent"
        }
        assert removed == {
            _HOST_SCRIPT_PATH,
            _HOST_SERVICE_PATH,
            _HOST_TIMER_PATH,
            _HOST_RUNTIME_DIR,
        }

        reloads = [
            t
            for t in tasks
            if "ansible.builtin.systemd_service" in t
            and t["ansible.builtin.systemd_service"].get("daemon_reload") is True
            and "state" not in t["ansible.builtin.systemd_service"]
        ]
        assert len(reloads) == 1
        assert reloads[0].get("become") is True

    def test_false_on_clean_station_is_noop_and_downgrade_cleans_up(self) -> None:
        play = _load_station_play()
        ran_clean = _simulate_watchdog_tasks(
            play,
            extra_vars={"silvasonic_wifi_watchdog": False},
            repo_files_exist=True,
            host_script_exists=False,
            host_service_exists=False,
            host_timer_exists=False,
        )
        assert ran_clean
        assert all("ansible.builtin.stat" in item.task for item in ran_clean)
        assert all(not item.task.get("become") for item in ran_clean)

        ran_downgrade = _simulate_watchdog_tasks(
            play,
            extra_vars={"silvasonic_wifi_watchdog": True},
            repo_files_exist=False,
            host_script_exists=True,
            host_service_exists=True,
            host_timer_exists=True,
            host_runtime_dir_exists=True,
        )
        tasks = [item.task for item in ran_downgrade]
        assert not [t for t in tasks if _is_install_action(t)]
        removed = {
            t["ansible.builtin.file"]["path"]
            for t in tasks
            if "ansible.builtin.file" in t and t["ansible.builtin.file"].get("state") == "absent"
        }
        assert removed == {
            _HOST_SCRIPT_PATH,
            _HOST_SERVICE_PATH,
            _HOST_TIMER_PATH,
            _HOST_RUNTIME_DIR,
        }

    def test_false_removes_orphaned_script_without_touching_missing_units(self) -> None:
        play = _load_station_play()
        ran = _simulate_watchdog_tasks(
            play,
            extra_vars={"silvasonic_wifi_watchdog": False},
            repo_files_exist=True,
            host_script_exists=True,
            host_service_exists=False,
            host_timer_exists=False,
        )
        tasks = [item.task for item in ran]
        assert not any("ansible.builtin.systemd_service" in t for t in tasks)
        removed = [
            t["ansible.builtin.file"]["path"]
            for t in tasks
            if "ansible.builtin.file" in t and t["ansible.builtin.file"].get("state") == "absent"
        ]
        assert removed == [_HOST_SCRIPT_PATH]

    def test_watchdog_runs_after_stack_start(self) -> None:
        tasks = _station_effective_tasks()
        start_idx = next(
            item.top_level_index for item in tasks if item.task.get("name") == "Start the stack"
        )
        wd_indices = [item.top_level_index for item in _watchdog_tasks(tasks)]
        assert wd_indices
        assert min(wd_indices) > start_idx
