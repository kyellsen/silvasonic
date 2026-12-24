#!/usr/bin/env python3
"""Standalone Wi-Fi reconnect watchdog for Silvasonic stations.

Talks to NetworkManager strictly via ``nmcli`` to recover from transient
handshake or band-steering failures where NetworkManager marks a saved
infrastructure Wi-Fi profile as blocked and autoconnect never retries it.
Pure decision logic plus a thin shell with one replaceable ``nmcli`` runner.
Standard library only; Python 3.11+.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

DOWN_GRACE_S: float = 180.0
MAX_PROFILES_PER_TICK: int = 3
NMCLI_UP_WAIT_S: int = 45
NMCLI_QUERY_TIMEOUT_S: float = 15.0
NMCLI_UP_TIMEOUT_S: float = 50.0
TICK_BUDGET_S: float = 100.0
BACKOFF_INITIAL_S: int = 120
BACKOFF_MAX_S: int = 1800
STDERR_MAX_CHARS: int = 200
STATE_VERSION: int = 1
DEFAULT_RUNTIME_DIR: str = "/run/silvasonic-wifi-watchdog"
DEFAULT_STATE_FILENAME: str = "state.json"

_WIFI_CONNECTION_TYPES: frozenset[str] = frozenset({"802-11-wireless", "wifi"})
_ALLOWED_INFRASTRUCTURE_MODES: frozenset[str] = frozenset({"infrastructure", "", "--"})
_NMCLI_TERSE: tuple[str, ...] = ("nmcli", "-t", "-e", "yes", "-f")
_NMCLI_UP: tuple[str, ...] = ("nmcli", "--wait", str(NMCLI_UP_WAIT_S), "connection", "up", "uuid")
_CONN_FIELDS: str = "NAME,UUID,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY,DEVICE"
_DETAIL_FIELDS: str = "802-11-wireless.mode,connection.interface-name,802-11-wireless.ssid"
_STATE_READ_ERRORS = (
    OSError,
    UnicodeDecodeError,
    json.JSONDecodeError,
    ValueError,
    OverflowError,
    RecursionError,
)


@dataclass(frozen=True)
class CommandResult:
    """Captured result of one ``nmcli`` subprocess call."""

    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class WifiDevice:
    """One Wi-Fi device reported by ``nmcli device status``."""

    name: str
    state: str


@dataclass(frozen=True)
class WifiProfile:
    """Saved NetworkManager profile metadata relevant to reconnect selection."""

    uuid: str
    conn_type: str
    autoconnect: bool
    autoconnect_priority: int
    mode: str | None = None
    interface_name: str | None = None
    active_device: str | None = None


@dataclass(frozen=True)
class NetworkFacts:
    """Parsed NetworkManager state for a single watchdog tick."""

    wifi_radio_enabled: bool
    devices: tuple[WifiDevice, ...]
    profiles: tuple[WifiProfile, ...]


@dataclass(frozen=True)
class DeviceState:
    """Runtime watchdog state persisted per Wi-Fi device in tmpfs."""

    first_seen_down: float | None = None
    failed_attempts: int = 0
    next_attempt_at: float | None = None
    last_success_at: float | None = None
    reconnect_count: int = 0
    tried_uuids: tuple[str, ...] = ()
    round_remaining: tuple[str, ...] = ()


@dataclass(frozen=True)
class WatchdogState:
    """Top-level runtime state persisted across oneshot ticks until reboot."""

    devices: dict[str, DeviceState] = field(default_factory=dict)


@dataclass(frozen=True)
class ReconnectAction:
    """Ordered candidate profile UUIDs to try on one disconnected Wi-Fi device."""

    device: str
    profile_uuids: tuple[str, ...]
    has_more: bool = False


@dataclass(frozen=True)
class Decision:
    """Output of the pure decision step: actions to run, updated state, and log lines."""

    actions: tuple[ReconnectAction, ...]
    state: WatchdogState
    logs: tuple[str, ...]


def parse_terse_line(line: str) -> list[str]:
    """Split one ``nmcli -t -e yes`` line on unescaped colons and unescape values."""
    fields: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in line:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            fields.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if escaped:
        buf.append("\\")
    fields.append("".join(buf))
    return fields


def parse_radio_status(stdout: str) -> bool:
    """Return True only when both hardware and software Wi-Fi radio switches are enabled."""
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        fields = parse_terse_line(line)
        if len(fields) >= 2:
            return fields[0].strip() == "enabled" and fields[1].strip() == "enabled"
        return fields[0].strip() == "enabled"
    return False


def _is_safe_token(value: str) -> bool:
    """Reject empty, whitespace-containing, or option-like tokens before passing to ``nmcli``."""
    return bool(value) and not value.startswith("-") and not any(ch.isspace() for ch in value)


def parse_wifi_devices(stdout: str) -> tuple[WifiDevice, ...]:
    """Extract Wi-Fi devices (exact type ``wifi``) from ``nmcli device status`` output."""
    devices: list[WifiDevice] = []
    for raw_line in stdout.splitlines():
        if not raw_line.strip():
            continue
        fields = parse_terse_line(raw_line)
        if len(fields) >= 3 and fields[1].strip() == "wifi":
            name = fields[0].strip()
            if _is_safe_token(name):
                devices.append(WifiDevice(name, fields[2].strip()))
    return tuple(devices)


def parse_connection_summaries(
    stdout: str,
) -> tuple[tuple[WifiProfile, ...], tuple[str, ...]]:
    """Parse ``nmcli connection show`` rows and collect profile names for log redaction."""
    summaries: list[WifiProfile] = []
    sensitive_names: list[str] = []
    for raw_line in stdout.splitlines():
        if not raw_line.strip():
            continue
        fields = parse_terse_line(raw_line)
        if len(fields) != 6:
            continue
        name, uuid, conn_type, autoconnect_raw, priority_raw, active_raw = fields
        if name:
            sensitive_names.append(name)
        uuid_clean = uuid.strip()
        if not _is_safe_token(uuid_clean):
            continue
        try:
            priority = int(priority_raw.strip()) if priority_raw.strip() else 0
        except ValueError:
            priority = 0
        active_clean = active_raw.strip()
        summaries.append(
            WifiProfile(
                uuid=uuid_clean,
                conn_type=conn_type.strip(),
                autoconnect=autoconnect_raw.strip().lower() == "yes",
                autoconnect_priority=priority,
                active_device=None if active_clean in ("", "--") else active_clean,
            )
        )
    return tuple(summaries), tuple(sensitive_names)


def parse_profile_details(stdout: str) -> tuple[str | None, str | None, str | None]:
    """Parse mode, ``interface-name``, and ``ssid`` (for redaction only) from profile details."""
    mode: str | None = None
    interface_name: str | None = None
    ssid: str | None = None
    for raw_line in stdout.splitlines():
        key_raw, sep, value = raw_line.partition(":")
        if not sep:
            continue
        key, stripped = key_raw.strip(), value.strip()
        if key == "802-11-wireless.mode":
            mode = "infrastructure" if stripped in _ALLOWED_INFRASTRUCTURE_MODES else stripped
        elif key == "connection.interface-name":
            interface_name = None if stripped in ("", "--") else stripped
        elif key == "802-11-wireless.ssid":
            ssid = None if stripped in ("", "--") else value
    return mode, interface_name, ssid


def _redact_tokens(text: str, tokens: Sequence[str]) -> str:
    """Replace sensitive network names in ``text`` longest-first."""
    result = text
    for name in tokens:
        if len(name) >= 2:
            result = result.replace(name, "<redacted>")
            escaped = name.replace("\\", "\\\\").replace(":", "\\:")
            if escaped != name:
                result = result.replace(escaped, "<redacted>")
        else:
            result = result.replace(f"'{name}'", "'<redacted>'").replace(
                f'"{name}"', '"<redacted>"'
            )
    return result


def sanitize_stderr(
    stderr: str,
    sensitive_names: Iterable[str],
    *,
    max_chars: int = STDERR_MAX_CHARS,
) -> str:
    """Redact known profile names and SSIDs, collapse ``nmcli`` stderr to one line, and cap."""
    raw_names = sorted({name for name in sensitive_names if name}, key=len, reverse=True)
    collapsed = " ".join(_redact_tokens(stderr, raw_names).split())
    normalized = sorted(
        {" ".join(name.split()) for name in raw_names if name.strip()},
        key=len,
        reverse=True,
    )
    return _redact_tokens(collapsed, normalized)[:max_chars]


def compute_backoff_seconds(failed_attempts: int) -> int:
    """Return exponential back-off (2, 4, 8, 16, capped at 30 min) in seconds."""
    if failed_attempts <= 0:
        return 0
    return min(BACKOFF_INITIAL_S * (2 ** min(failed_attempts - 1, 10)), BACKOFF_MAX_S)


def eligible_profiles_for_device(
    profiles: Sequence[WifiProfile],
    device_name: str,
    *,
    excluded_uuids: frozenset[str] = frozenset(),
) -> list[WifiProfile]:
    """Select saved infrastructure autoconnect Wi-Fi profiles ordered by priority."""
    eligible = [
        p
        for p in profiles
        if p.conn_type in _WIFI_CONNECTION_TYPES
        and p.autoconnect
        and p.mode == "infrastructure"
        and p.interface_name in (None, device_name)
        and p.active_device is None
        and p.uuid not in excluded_uuids
    ]
    return sorted(eligible, key=lambda p: (-p.autoconnect_priority, p.uuid))


def _reset_outage(prev: DeviceState) -> DeviceState:
    return replace(
        prev,
        first_seen_down=None,
        failed_attempts=0,
        next_attempt_at=None,
        tried_uuids=(),
        round_remaining=(),
    )


def _clear_all_grace(state: WatchdogState) -> WatchdogState:
    return WatchdogState(
        devices={k: replace(v, first_seen_down=None) for k, v in state.devices.items()}
    )


def _persist_cleared_grace(
    state_path: Path,
    emit: Callable[[str], None],
    loaded: WatchdogState | None = None,
    *,
    was_corrupt: bool = False,
) -> None:
    if loaded is None:
        try:
            exists = state_path.exists()
        except OSError:
            return
        if not exists:
            return
        loaded, was_corrupt = load_state(state_path)
    cleared = _clear_all_grace(loaded)
    if was_corrupt or cleared != loaded:
        save_state(state_path, cleared, emit)


def decide(
    facts: NetworkFacts,
    state: WatchdogState,
    now: float,
    *,
    down_grace_s: float = DOWN_GRACE_S,
    max_profiles_per_tick: int = MAX_PROFILES_PER_TICK,
) -> Decision:
    """Compute reconnect actions, next state, and state-transition logs without I/O."""
    new_devices: dict[str, DeviceState] = dict(state.devices)
    actions: list[ReconnectAction] = []
    logs: list[str] = []
    claimed_uuids: set[str] = set()

    if not facts.wifi_radio_enabled:
        return Decision(
            (), WatchdogState({k: _reset_outage(v) for k, v in new_devices.items()}), ()
        )

    present = {dev.name for dev in facts.devices}
    for dev_name in list(new_devices):
        if dev_name not in present:
            new_devices[dev_name] = _reset_outage(new_devices[dev_name])

    busy_devices = {p.active_device for p in facts.profiles if p.active_device is not None}

    for dev in facts.devices:
        tracked = dev.name in new_devices
        prev = new_devices.get(dev.name, DeviceState())

        if dev.state != "disconnected":
            if dev.state == "connected" or dev.state.startswith("connected "):
                was_down = (
                    prev.first_seen_down is not None
                    or prev.failed_attempts > 0
                    or prev.next_attempt_at is not None
                )
                if tracked:
                    new_devices[dev.name] = _reset_outage(prev)
                if was_down:
                    logs.append(f"event=recovered device={dev.name}")
            elif tracked:
                new_devices[dev.name] = replace(prev, first_seen_down=None)
            continue

        if dev.name in busy_devices:
            if tracked:
                new_devices[dev.name] = replace(prev, first_seen_down=None)
            continue

        candidates = eligible_profiles_for_device(facts.profiles, dev.name)
        if not candidates:
            if tracked:
                new_devices[dev.name] = _reset_outage(prev)
            continue

        if prev.first_seen_down is not None and prev.first_seen_down > now:
            prev = _reset_outage(prev)
        if prev.next_attempt_at is not None and prev.next_attempt_at - now > BACKOFF_MAX_S:
            prev = replace(prev, next_attempt_at=None)

        if prev.first_seen_down is None:
            new_devices[dev.name] = replace(prev, first_seen_down=now)
            logs.append(f"event=seen_down device={dev.name} grace_s={int(down_grace_s)}")
            continue

        if now - prev.first_seen_down < down_grace_s or (
            prev.next_attempt_at is not None and now < prev.next_attempt_at
        ):
            new_devices[dev.name] = prev
            continue

        available = [p for p in candidates if p.uuid not in claimed_uuids]
        if not available:
            new_devices[dev.name] = prev
            continue

        all_uuids = tuple(p.uuid for p in available)
        resume = tuple(u for u in prev.round_remaining if u in all_uuids)
        if resume:
            chosen = resume[:max_profiles_per_tick]
            after_tried = set(prev.tried_uuids) | set(chosen)
            has_more = len(all_uuids) > max_profiles_per_tick and any(
                u not in after_tried for u in all_uuids[1:]
            )
        elif len(all_uuids) <= max_profiles_per_tick:
            prev = replace(prev, tried_uuids=(), round_remaining=())
            chosen = all_uuids
            has_more = False
        else:
            prev = replace(prev, round_remaining=())
            best, rest = all_uuids[0], all_uuids[1:]
            untried_rest = tuple(u for u in rest if u not in prev.tried_uuids)
            if not untried_rest:
                prev = replace(prev, tried_uuids=())
                untried_rest = rest
            rest_slots = max(0, max_profiles_per_tick - 1)
            chosen = (best, *untried_rest[:rest_slots])
            has_more = len(untried_rest) > rest_slots
        claimed_uuids.update(chosen)
        actions.append(ReconnectAction(dev.name, chosen, has_more=has_more))
        new_devices[dev.name] = prev

    return Decision(tuple(actions), WatchdogState(new_devices), tuple(logs))


def record_partial_progress(
    state: WatchdogState,
    device: str,
    tried_uuids: Sequence[str],
    round_remaining: Sequence[str] = (),
) -> WatchdogState:
    """Persist profiles already tried in a budget-truncated round without starting back-off."""
    new_devices = dict(state.devices)
    prev = new_devices.get(device, DeviceState())
    merged = tuple(dict.fromkeys((*prev.tried_uuids, *tried_uuids)))
    new_devices[device] = replace(prev, tried_uuids=merged, round_remaining=tuple(round_remaining))
    return WatchdogState(new_devices)


def record_attempt_result(
    state: WatchdogState,
    device: str,
    succeeded_uuid: str | None,
    now: float,
    *,
    wall_now: float | None = None,
    keep_tried: Sequence[str] = (),
) -> tuple[WatchdogState, tuple[str, ...]]:
    """Apply the outcome of a device's reconnect attempts to state and emit one log line."""
    new_devices = dict(state.devices)
    prev = new_devices.get(device, DeviceState())

    if succeeded_uuid is not None:
        count = prev.reconnect_count + 1
        new_devices[device] = DeviceState(last_success_at=now, reconnect_count=count)
        return WatchdogState(new_devices), (
            f"event=success device={device} uuid={succeeded_uuid} reconnects={count}",
        )

    failed = prev.failed_attempts + 1
    delay = compute_backoff_seconds(failed)
    next_at = now + delay
    next_tried = tuple(dict.fromkeys((*prev.tried_uuids, *keep_tried))) if keep_tried else ()
    new_devices[device] = replace(
        prev,
        failed_attempts=failed,
        next_attempt_at=next_at,
        tried_uuids=next_tried,
        round_remaining=(),
    )
    until_label = (
        datetime.fromtimestamp(wall_now + delay, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        if wall_now is not None
        else f"{next_at:.0f}"
    )
    return WatchdogState(new_devices), (
        f"event=backoff device={device} failed_attempts={failed} "
        f"backoff_s={delay} until={until_label}",
    )


def _opt_float(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError
    return parsed


def _non_neg_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError
    return value


def _token_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and _is_safe_token(item) for item in value
    ):
        raise ValueError
    return tuple(value)


def load_state(state_path: Path) -> tuple[WatchdogState, bool]:
    """Load watchdog state JSON; return ``(WatchdogState(), was_corrupt)`` on bad files."""
    try:
        raw_text = state_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return WatchdogState(), False
    except _STATE_READ_ERRORS:
        return WatchdogState(), True
    try:
        payload = json.loads(raw_text)
        if not isinstance(payload, Mapping) or not isinstance(payload.get("devices"), Mapping):
            return WatchdogState(), True
        devices: dict[str, DeviceState] = {}
        for dev_name, entry in payload["devices"].items():
            if not isinstance(dev_name, str) or not _is_safe_token(dev_name):
                return WatchdogState(), True
            if not isinstance(entry, Mapping):
                return WatchdogState(), True
            devices[dev_name] = DeviceState(
                first_seen_down=_opt_float(entry.get("first_seen_down")),
                failed_attempts=_non_neg_int(entry.get("failed_attempts", 0)),
                next_attempt_at=_opt_float(entry.get("next_attempt_at")),
                last_success_at=_opt_float(entry.get("last_success_at")),
                reconnect_count=_non_neg_int(entry.get("reconnect_count", 0)),
                tried_uuids=_token_tuple(entry.get("tried_uuids", [])),
                round_remaining=_token_tuple(entry.get("round_remaining", [])),
            )
    except _STATE_READ_ERRORS:
        return WatchdogState(), True
    return WatchdogState(devices), False


def save_state(
    state_path: Path,
    state: WatchdogState,
    emit: Callable[[str], None] | None = None,
) -> bool:
    """Write watchdog state JSON atomically; return False without raising on I/O errors."""
    serialized = {
        "version": STATE_VERSION,
        "devices": {k: asdict(v) for k, v in sorted(state.devices.items())},
    }
    tmp_path = state_path.with_name(f".{state_path.name}.tmp.{os.getpid()}")
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(
            json.dumps(serialized, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.replace(tmp_path, state_path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        if emit is not None:
            emit(f"event=state_write_error detail={sanitize_stderr(str(exc), ())}")
        return False
    return True


def run_nmcli(cmd: Sequence[str], timeout: float) -> CommandResult:
    """Invoke ``nmcli`` under the C locale with an explicit timeout."""
    completed = subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        env={**os.environ, "LC_ALL": "C", "LANG": "C"},
    )
    return CommandResult(completed.returncode, completed.stdout, completed.stderr)


def _is_nm_not_running(result: CommandResult) -> bool:
    lowered = result.stderr.lower()
    return (
        result.returncode == 8
        or "networkmanager is not running" in lowered
        or "could not create nmclient" in lowered
    )


def _call_nmcli(
    nmcli_runner: Callable[[Sequence[str], float], CommandResult],
    cmd: Sequence[str],
    label: str,
    emit: Callable[[str], None],
    *,
    timeout: float = NMCLI_QUERY_TIMEOUT_S,
    allow_nonzero: bool = False,
    propagate_timeout: bool = False,
    sensitive_names: Sequence[str] = (),
) -> CommandResult | None:
    """Run one ``nmcli`` command, emitting one skip line on fatal/unavailable errors."""
    try:
        result = nmcli_runner(cmd, timeout)
    except FileNotFoundError:
        emit("event=skip reason=nmcli_missing")
        return None
    except OSError as exc:
        detail = sanitize_stderr(str(exc), sensitive_names)
        emit(f"event=skip reason=nmcli_unusable cmd={label} detail={detail}")
        return None
    except subprocess.TimeoutExpired:
        if propagate_timeout:
            raise
        emit(f"event=skip reason=nmcli_timeout cmd={label}")
        return None

    if _is_nm_not_running(result):
        emit("event=skip reason=networkmanager_not_running")
        return None
    if result.returncode != 0 and not allow_nonzero:
        detail = sanitize_stderr(result.stderr, sensitive_names)
        emit(f"event=skip reason=nmcli_error cmd={label} rc={result.returncode} stderr={detail}")
        return None
    return result


def _collect_profiles(
    nmcli_runner: Callable[[Sequence[str], float], CommandResult],
    emit: Callable[[str], None],
) -> tuple[list[WifiProfile], list[str]] | None:
    """Read saved connections and infrastructure details; return None if NM cannot be queried."""
    conn_res = _call_nmcli(
        nmcli_runner, [*_NMCLI_TERSE, _CONN_FIELDS, "connection", "show"], "connection_show", emit
    )
    if conn_res is None:
        return None
    summaries, names = parse_connection_summaries(conn_res.stdout)
    sensitive_names = list(names)
    profiles: list[WifiProfile] = []
    for profile in summaries:
        if (
            profile.conn_type in _WIFI_CONNECTION_TYPES
            and profile.autoconnect
            and profile.active_device is None
        ):
            detail_cmd = [*_NMCLI_TERSE, _DETAIL_FIELDS, "connection", "show", "uuid", profile.uuid]
            detail_res = _call_nmcli(
                nmcli_runner, detail_cmd, "connection_detail", emit, allow_nonzero=True
            )
            if detail_res is None:
                return None
            if detail_res.returncode == 0:
                mode, iface, ssid = parse_profile_details(detail_res.stdout)
                if ssid:
                    sensitive_names.append(ssid)
                profile = replace(profile, mode=mode, interface_name=iface)
        profiles.append(profile)
    return profiles, sensitive_names


def _emit_stdout(line: str) -> None:
    print(line, flush=True)


def run_tick(
    state_path: Path,
    *,
    nmcli_runner: Callable[[Sequence[str], float], CommandResult] | None = None,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
    emit: Callable[[str], None] = _emit_stdout,
    down_grace_s: float = DOWN_GRACE_S,
    max_profiles_per_tick: int = MAX_PROFILES_PER_TICK,
    tick_budget_s: float = TICK_BUDGET_S,
) -> int:
    """Execute one watchdog tick and return the process exit code."""
    runner = run_nmcli if nmcli_runner is None else nmcli_runner
    tick_start = clock()
    radio_res = _call_nmcli(runner, [*_NMCLI_TERSE, "WIFI-HW,WIFI", "radio", "all"], "radio", emit)
    if radio_res is None:
        _persist_cleared_grace(state_path, emit)
        return 0
    wifi_radio_enabled = parse_radio_status(radio_res.stdout)

    dev_cmd = [*_NMCLI_TERSE, "DEVICE,TYPE,STATE", "device", "status"]
    device_res = _call_nmcli(runner, dev_cmd, "device_status", emit)
    if device_res is None:
        _persist_cleared_grace(state_path, emit)
        return 0
    devices = parse_wifi_devices(device_res.stdout)
    loaded_state, state_was_corrupt = load_state(state_path)
    if not devices:
        cleared = WatchdogState({k: _reset_outage(v) for k, v in loaded_state.devices.items()})
        if state_was_corrupt or cleared != loaded_state:
            save_state(state_path, cleared, emit)
        emit("event=skip reason=no_wifi_device")
        return 0

    profiles: list[WifiProfile] = []
    sensitive_names: list[str] = []
    if wifi_radio_enabled and any(dev.state == "disconnected" for dev in devices):
        collected = _collect_profiles(runner, emit)
        if collected is None:
            _persist_cleared_grace(state_path, emit, loaded_state, was_corrupt=state_was_corrupt)
            return 0
        profiles, sensitive_names = collected

    facts = NetworkFacts(wifi_radio_enabled, devices, tuple(profiles))
    decision = decide(
        facts,
        loaded_state,
        clock(),
        down_grace_s=down_grace_s,
        max_profiles_per_tick=max_profiles_per_tick,
    )
    for line in decision.logs:
        emit(line)

    current_state = decision.state
    state_saved = False
    for action in decision.actions:
        succeeded_uuid: str | None = None
        tried_this_tick: list[str] = []
        cut_by_budget = False
        last_idx = len(action.profile_uuids) - 1

        for idx, uuid in enumerate(action.profile_uuids):
            remaining = tick_budget_s - (clock() - tick_start)
            if remaining < NMCLI_UP_TIMEOUT_S:
                emit(
                    f"event=budget_exceeded device={action.device} "
                    f"remaining_s={max(0, int(remaining))}"
                )
                cut_by_budget = True
                break

            # Pre-save pessimistic state so an external kill preserves round progress or back-off.
            if idx == last_idx:
                pre_state, _ = record_attempt_result(
                    current_state,
                    action.device,
                    None,
                    clock(),
                    wall_now=wall_clock(),
                    keep_tried=[*tried_this_tick, uuid] if action.has_more else (),
                )
            else:
                pre_state = record_partial_progress(
                    current_state,
                    action.device,
                    [*tried_this_tick, uuid],
                    round_remaining=action.profile_uuids[idx + 1 :],
                )
            save_state(state_path, pre_state, emit)
            state_saved = True

            emit(f"event=attempt device={action.device} uuid={uuid}")
            try:
                up_res = _call_nmcli(
                    runner,
                    [*_NMCLI_UP, uuid, "ifname", action.device],
                    "connection_up",
                    emit,
                    timeout=NMCLI_UP_TIMEOUT_S,
                    allow_nonzero=True,
                    propagate_timeout=True,
                    sensitive_names=sensitive_names,
                )
            except subprocess.TimeoutExpired:
                emit(
                    f"event=failure device={action.device} uuid={uuid} "
                    "rc=timeout stderr=nmcli timed out"
                )
                tried_this_tick.append(uuid)
                continue

            if up_res is None:
                save_state(state_path, _clear_all_grace(current_state), emit)
                return 0
            if up_res.returncode == 0:
                succeeded_uuid = uuid
                break
            detail = sanitize_stderr(up_res.stderr, sensitive_names)
            emit(
                f"event=failure device={action.device} uuid={uuid} "
                f"rc={up_res.returncode} stderr={detail}"
            )
            tried_this_tick.append(uuid)

        if succeeded_uuid is not None or not cut_by_budget:
            current_state, outcome_logs = record_attempt_result(
                current_state,
                action.device,
                succeeded_uuid,
                clock(),
                wall_now=wall_clock(),
                keep_tried=tried_this_tick if action.has_more else (),
            )
            for line in outcome_logs:
                emit(line)
            save_state(state_path, current_state, emit)
            state_saved = True
        else:
            if tried_this_tick:
                current_state = record_partial_progress(
                    current_state,
                    action.device,
                    tried_this_tick,
                    round_remaining=action.profile_uuids[len(tried_this_tick) :],
                )
                save_state(state_path, current_state, emit)
                state_saved = True
            break

    if not state_saved and (state_was_corrupt or current_state != loaded_state):
        save_state(state_path, current_state, emit)
    return 0


def resolve_state_path() -> Path:
    """Resolve the state JSON path under systemd's ``RUNTIME_DIRECTORY``."""
    runtime_dir = os.environ.get("RUNTIME_DIRECTORY", "").strip() or DEFAULT_RUNTIME_DIR
    return Path(runtime_dir) / DEFAULT_STATE_FILENAME


def main() -> int:
    """Entry point for the oneshot Wi-Fi reconnect watchdog."""
    return run_tick(resolve_state_path(), nmcli_runner=run_nmcli)


if __name__ == "__main__":
    sys.exit(main())
