#!/usr/bin/env python3
"""Standalone Wi-Fi reconnect watchdog for Silvasonic stations.

Talks to NetworkManager strictly via ``nmcli`` to recover from transient
handshake or band-steering failures where NetworkManager marks a saved
infrastructure Wi-Fi profile as blocked and autoconnect never retries it.

The decision logic is pure so it can be unit-tested without NetworkManager;
the thin shell executes ``nmcli`` through one replaceable runner function.
Standard library only; compatible with Python 3.11 and newer.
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
from dataclasses import dataclass, field, replace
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
_STATE_READ_ERRORS = (
    OSError,
    UnicodeDecodeError,
    json.JSONDecodeError,
    ValueError,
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
class ConnectionSummary:
    """Summary fields parsed from ``nmcli connection show`` without the profile name."""

    uuid: str
    conn_type: str
    autoconnect: bool
    autoconnect_priority: int
    active_device: str | None = None


@dataclass(frozen=True)
class WifiProfile:
    """Saved NetworkManager profile metadata relevant to reconnect selection."""

    uuid: str
    conn_type: str
    autoconnect: bool
    autoconnect_priority: int
    mode: str | None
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


@dataclass(frozen=True)
class WatchdogState:
    """Top-level runtime state persisted across oneshot ticks until reboot."""

    devices: dict[str, DeviceState] = field(default_factory=dict)


@dataclass(frozen=True)
class ReconnectAction:
    """Ordered candidate profile UUIDs to try on one disconnected Wi-Fi device."""

    device: str
    profile_uuids: tuple[str, ...]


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
        if len(fields) == 1:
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
        if len(fields) < 3:
            continue
        name = fields[0].strip()
        dev_type = fields[1].strip()
        state = fields[2].strip()
        if dev_type == "wifi" and _is_safe_token(name):
            devices.append(WifiDevice(name=name, state=state))
    return tuple(devices)


def parse_connection_summaries(
    stdout: str,
) -> tuple[tuple[ConnectionSummary, ...], tuple[str, ...]]:
    """Parse ``nmcli connection show`` rows and collect profile names for log redaction."""
    summaries: list[ConnectionSummary] = []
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
        active_device = None if active_clean in ("", "--") else active_clean
        summaries.append(
            ConnectionSummary(
                uuid=uuid_clean,
                conn_type=conn_type.strip(),
                autoconnect=autoconnect_raw.strip().lower() == "yes",
                autoconnect_priority=priority,
                active_device=active_device,
            )
        )
    return tuple(summaries), tuple(sensitive_names)


def parse_profile_details(stdout: str) -> tuple[str | None, str | None, str | None]:
    """Parse mode, ``interface-name``, and ``ssid`` (for redaction only) from profile details."""
    mode: str | None = None
    interface_name: str | None = None
    ssid: str | None = None
    for raw_line in stdout.splitlines():
        if not raw_line.strip():
            continue
        key_raw, sep, value = raw_line.partition(":")
        if not sep:
            continue
        key = key_raw.strip()
        stripped = value.strip()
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
            result = result.replace(f"'{name}'", "'<redacted>'")
            result = result.replace(f'"{name}"', '"<redacted>"')
    return result


def sanitize_stderr(
    stderr: str,
    sensitive_names: Iterable[str],
    *,
    max_chars: int = STDERR_MAX_CHARS,
) -> str:
    """Redact known profile names and SSIDs, collapse ``nmcli`` stderr to one line, and cap."""
    raw_names = sorted({name for name in sensitive_names if name}, key=len, reverse=True)
    redacted_raw = _redact_tokens(stderr, raw_names)
    collapsed = " ".join(redacted_raw.split())
    normalized_names = sorted(
        {" ".join(name.split()) for name in raw_names if name.strip()},
        key=len,
        reverse=True,
    )
    cleaned = _redact_tokens(collapsed, normalized_names)
    return cleaned[:max_chars]


def compute_backoff_seconds(failed_attempts: int) -> int:
    """Return exponential back-off (2, 4, 8, 16, capped at 30 min) in seconds."""
    if failed_attempts <= 0:
        return 0
    exponent = min(failed_attempts - 1, 10)
    return min(BACKOFF_INITIAL_S * (2**exponent), BACKOFF_MAX_S)


def eligible_profiles_for_device(
    profiles: Sequence[WifiProfile],
    device_name: str,
    *,
    excluded_uuids: frozenset[str] = frozenset(),
) -> list[WifiProfile]:
    """Select saved infrastructure autoconnect Wi-Fi profiles ordered by priority."""
    eligible = [
        profile
        for profile in profiles
        if profile.conn_type in _WIFI_CONNECTION_TYPES
        and profile.autoconnect
        and profile.mode == "infrastructure"
        and (profile.interface_name is None or profile.interface_name == device_name)
        and profile.active_device is None
        and profile.uuid not in excluded_uuids
    ]
    return sorted(eligible, key=lambda profile: (-profile.autoconnect_priority, profile.uuid))


def _reset_outage(prev: DeviceState) -> DeviceState:
    """Clear outage, round progress, and back-off while keeping boot reconnect history."""
    return replace(
        prev,
        first_seen_down=None,
        failed_attempts=0,
        next_attempt_at=None,
        tried_uuids=(),
    )


def _clear_grace_only(prev: DeviceState) -> DeviceState:
    """Restart the down-grace timer without discarding active back-off or round progress."""
    return replace(prev, first_seen_down=None)


def _clear_all_grace(state: WatchdogState) -> WatchdogState:
    """Clear ``first_seen_down`` across tracked devices while keeping back-off."""
    return WatchdogState(
        devices={name: _clear_grace_only(dev) for name, dev in state.devices.items()}
    )


def _persist_cleared_grace(
    state_path: Path,
    emit: Callable[[str], None],
    loaded: WatchdogState | None = None,
    *,
    was_corrupt: bool = False,
) -> None:
    """Clear ``first_seen_down`` on disk after a tick that could not query NetworkManager."""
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


def _is_connected_state(state: str) -> bool:
    """Return True for NetworkManager ``connected`` device states."""
    return state == "connected" or state.startswith("connected ")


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
        for dev_name in list(new_devices):
            new_devices[dev_name] = _reset_outage(new_devices[dev_name])
        return Decision(actions=(), state=WatchdogState(devices=new_devices), logs=())

    present_devices = {dev.name for dev in facts.devices}
    for dev_name in list(new_devices):
        if dev_name not in present_devices:
            new_devices[dev_name] = _reset_outage(new_devices[dev_name])

    busy_devices = {p.active_device for p in facts.profiles if p.active_device is not None}

    for dev in facts.devices:
        tracked = dev.name in new_devices
        prev = new_devices.get(dev.name, DeviceState())

        if dev.state != "disconnected":
            if _is_connected_state(dev.state):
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
                new_devices[dev.name] = _clear_grace_only(prev)
            continue

        if dev.name in busy_devices:
            if tracked:
                new_devices[dev.name] = _clear_grace_only(prev)
            continue

        candidates = eligible_profiles_for_device(facts.profiles, dev.name)
        if not candidates:
            if tracked:
                new_devices[dev.name] = _reset_outage(prev)
            continue

        if prev.first_seen_down is not None and prev.first_seen_down > now:
            prev = _reset_outage(prev)

        if prev.next_attempt_at is not None and prev.next_attempt_at - now > BACKOFF_MAX_S:
            prev = DeviceState(
                first_seen_down=prev.first_seen_down,
                failed_attempts=prev.failed_attempts,
                next_attempt_at=None,
                last_success_at=prev.last_success_at,
                reconnect_count=prev.reconnect_count,
            )

        if prev.first_seen_down is None:
            new_devices[dev.name] = DeviceState(
                first_seen_down=now,
                failed_attempts=prev.failed_attempts,
                next_attempt_at=prev.next_attempt_at,
                last_success_at=prev.last_success_at,
                reconnect_count=prev.reconnect_count,
            )
            logs.append(f"event=seen_down device={dev.name} grace_s={int(down_grace_s)}")
            continue

        if now - prev.first_seen_down < down_grace_s:
            new_devices[dev.name] = prev
            continue

        if prev.next_attempt_at is not None and now < prev.next_attempt_at:
            new_devices[dev.name] = prev
            continue

        available = [profile for profile in candidates if profile.uuid not in claimed_uuids]
        if not available:
            new_devices[dev.name] = prev
            continue

        top_uuids = tuple(profile.uuid for profile in available[:max_profiles_per_tick])
        remaining_uuids = tuple(u for u in top_uuids if u not in prev.tried_uuids)
        if not remaining_uuids:
            prev = replace(prev, tried_uuids=())
            remaining_uuids = top_uuids
        claimed_uuids.update(remaining_uuids)
        actions.append(ReconnectAction(device=dev.name, profile_uuids=remaining_uuids))
        new_devices[dev.name] = prev

    return Decision(
        actions=tuple(actions),
        state=WatchdogState(devices=new_devices),
        logs=tuple(logs),
    )


def record_partial_progress(
    state: WatchdogState,
    device: str,
    tried_uuids: Sequence[str],
) -> WatchdogState:
    """Persist profiles already tried in a budget-truncated round without starting back-off."""
    new_devices: dict[str, DeviceState] = dict(state.devices)
    prev = new_devices.get(device, DeviceState())
    merged = tuple(dict.fromkeys((*prev.tried_uuids, *tried_uuids)))
    new_devices[device] = replace(prev, tried_uuids=merged)
    return WatchdogState(devices=new_devices)


def record_attempt_result(
    state: WatchdogState,
    device: str,
    succeeded_uuid: str | None,
    now: float,
    *,
    wall_now: float | None = None,
) -> tuple[WatchdogState, tuple[str, ...]]:
    """Apply the outcome of a device's reconnect attempts to state and emit one log line."""
    new_devices: dict[str, DeviceState] = dict(state.devices)
    prev = new_devices.get(device, DeviceState())

    if succeeded_uuid is not None:
        count = prev.reconnect_count + 1
        new_devices[device] = DeviceState(
            first_seen_down=None,
            failed_attempts=0,
            next_attempt_at=None,
            last_success_at=now,
            reconnect_count=count,
            tried_uuids=(),
        )
        log = f"event=success device={device} uuid={succeeded_uuid} reconnects={count}"
        return WatchdogState(devices=new_devices), (log,)

    failed = prev.failed_attempts + 1
    delay = compute_backoff_seconds(failed)
    next_at = now + delay
    new_devices[device] = replace(
        prev,
        failed_attempts=failed,
        next_attempt_at=next_at,
        tried_uuids=(),
    )
    if wall_now is not None:
        until_label = datetime.fromtimestamp(wall_now + delay, tz=UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    else:
        until_label = f"{next_at:.0f}"
    log = (
        f"event=backoff device={device} failed_attempts={failed} "
        f"backoff_s={delay} until={until_label}"
    )
    return WatchdogState(devices=new_devices), (log,)


def _parse_optional_float(value: object) -> tuple[bool, float | None]:
    """Validate an optional finite float from deserialized JSON."""
    if value is None:
        return True, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False, None
    try:
        parsed = float(value)
    except OverflowError:
        return False, None
    if not math.isfinite(parsed):
        return False, None
    return True, parsed


def _parse_non_negative_int(value: object) -> tuple[bool, int]:
    """Validate a non-negative integer (rejecting booleans) from deserialized JSON."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return False, 0
    return True, value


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
    except _STATE_READ_ERRORS:
        return WatchdogState(), True

    if not isinstance(payload, Mapping):
        return WatchdogState(), True
    raw_devices = payload.get("devices")
    if not isinstance(raw_devices, Mapping):
        return WatchdogState(), True

    devices: dict[str, DeviceState] = {}
    for dev_name, entry in raw_devices.items():
        if not isinstance(dev_name, str) or not _is_safe_token(dev_name):
            return WatchdogState(), True
        if not isinstance(entry, Mapping):
            return WatchdogState(), True

        ok_down, first_seen_down = _parse_optional_float(entry.get("first_seen_down"))
        ok_failed, failed_attempts = _parse_non_negative_int(entry.get("failed_attempts", 0))
        ok_next, next_attempt_at = _parse_optional_float(entry.get("next_attempt_at"))
        ok_succ, last_success_at = _parse_optional_float(entry.get("last_success_at"))
        ok_count, reconnect_count = _parse_non_negative_int(entry.get("reconnect_count", 0))
        raw_tried = entry.get("tried_uuids", [])
        ok_tried = isinstance(raw_tried, list) and all(
            isinstance(item, str) and _is_safe_token(item) for item in raw_tried
        )
        if not (ok_down and ok_failed and ok_next and ok_succ and ok_count and ok_tried):
            return WatchdogState(), True

        devices[dev_name] = DeviceState(
            first_seen_down=first_seen_down,
            failed_attempts=failed_attempts,
            next_attempt_at=next_attempt_at,
            last_success_at=last_success_at,
            reconnect_count=reconnect_count,
            tried_uuids=tuple(raw_tried),
        )
    return WatchdogState(devices=devices), False


def save_state(
    state_path: Path,
    state: WatchdogState,
    emit: Callable[[str], None] | None = None,
) -> bool:
    """Write watchdog state JSON atomically; return False without raising on I/O errors."""
    serialized = {
        "version": STATE_VERSION,
        "devices": {
            dev_name: {
                "first_seen_down": dev_state.first_seen_down,
                "failed_attempts": dev_state.failed_attempts,
                "next_attempt_at": dev_state.next_attempt_at,
                "last_success_at": dev_state.last_success_at,
                "reconnect_count": dev_state.reconnect_count,
                "tried_uuids": list(dev_state.tried_uuids),
            }
            for dev_name, dev_state in sorted(state.devices.items())
        },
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
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    completed = subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        env=env,
    )
    return CommandResult(
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )


def _is_nm_not_running(result: CommandResult) -> bool:
    """Detect whether ``nmcli`` failed because NetworkManager is not running."""
    if result.returncode == 8:
        return True
    lowered = result.stderr.lower()
    return "networkmanager is not running" in lowered or "could not create nmclient" in lowered


def _query_nmcli(
    nmcli_runner: Callable[[Sequence[str], float], CommandResult],
    cmd: Sequence[str],
    label: str,
    emit: Callable[[str], None],
    *,
    allow_nonzero: bool = False,
) -> CommandResult | None:
    """Run one read-only ``nmcli`` query, emitting one skip line on expected failures."""
    try:
        result = nmcli_runner(cmd, NMCLI_QUERY_TIMEOUT_S)
    except FileNotFoundError:
        emit("event=skip reason=nmcli_missing")
        return None
    except OSError as exc:
        detail = sanitize_stderr(str(exc), ())
        emit(f"event=skip reason=nmcli_unusable cmd={label} detail={detail}")
        return None
    except subprocess.TimeoutExpired:
        emit(f"event=skip reason=nmcli_timeout cmd={label}")
        return None

    if _is_nm_not_running(result):
        emit("event=skip reason=networkmanager_not_running")
        return None
    if result.returncode != 0 and not allow_nonzero:
        detail = sanitize_stderr(result.stderr, ())
        emit(f"event=skip reason=nmcli_error cmd={label} rc={result.returncode} stderr={detail}")
        return None
    return result


def _emit_stdout(line: str) -> None:
    """Write one flushed log line to stdout for journald."""
    print(line, flush=True)


def run_tick(
    state_path: Path,
    *,
    nmcli_runner: Callable[[Sequence[str], float], CommandResult] = run_nmcli,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
    emit: Callable[[str], None] = _emit_stdout,
    down_grace_s: float = DOWN_GRACE_S,
    max_profiles_per_tick: int = MAX_PROFILES_PER_TICK,
    tick_budget_s: float = TICK_BUDGET_S,
) -> int:
    """Execute one watchdog tick and return the process exit code."""
    tick_start = clock()
    radio_res = _query_nmcli(
        nmcli_runner,
        ["nmcli", "-t", "-e", "yes", "-f", "WIFI-HW,WIFI", "radio", "all"],
        "radio",
        emit,
    )
    if radio_res is None:
        _persist_cleared_grace(state_path, emit)
        return 0
    wifi_radio_enabled = parse_radio_status(radio_res.stdout)

    device_res = _query_nmcli(
        nmcli_runner,
        ["nmcli", "-t", "-e", "yes", "-f", "DEVICE,TYPE,STATE", "device", "status"],
        "device_status",
        emit,
    )
    if device_res is None:
        _persist_cleared_grace(state_path, emit)
        return 0
    devices = parse_wifi_devices(device_res.stdout)
    loaded_state, state_was_corrupt = load_state(state_path)
    if not devices:
        cleared_devices = {
            dev_name: _reset_outage(dev_state)
            for dev_name, dev_state in loaded_state.devices.items()
        }
        cleared_state = WatchdogState(devices=cleared_devices)
        if state_was_corrupt or cleared_state != loaded_state:
            save_state(state_path, cleared_state, emit)
        emit("event=skip reason=no_wifi_device")
        return 0

    profiles: list[WifiProfile] = []
    sensitive_names: list[str] = []
    if wifi_radio_enabled and any(dev.state == "disconnected" for dev in devices):
        conn_res = _query_nmcli(
            nmcli_runner,
            [
                "nmcli",
                "-t",
                "-e",
                "yes",
                "-f",
                "NAME,UUID,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY,DEVICE",
                "connection",
                "show",
            ],
            "connection_show",
            emit,
        )
        if conn_res is None:
            _persist_cleared_grace(state_path, emit, loaded_state, was_corrupt=state_was_corrupt)
            return 0
        summaries, names = parse_connection_summaries(conn_res.stdout)
        sensitive_names.extend(names)

        for summary in summaries:
            if (
                summary.conn_type in _WIFI_CONNECTION_TYPES
                and summary.autoconnect
                and summary.active_device is None
            ):
                detail_res = _query_nmcli(
                    nmcli_runner,
                    [
                        "nmcli",
                        "-t",
                        "-e",
                        "yes",
                        "-f",
                        "802-11-wireless.mode,connection.interface-name,802-11-wireless.ssid",
                        "connection",
                        "show",
                        "uuid",
                        summary.uuid,
                    ],
                    "connection_detail",
                    emit,
                    allow_nonzero=True,
                )
                if detail_res is None:
                    _persist_cleared_grace(
                        state_path, emit, loaded_state, was_corrupt=state_was_corrupt
                    )
                    return 0
                if detail_res.returncode == 0:
                    mode, iface, ssid = parse_profile_details(detail_res.stdout)
                    if ssid:
                        sensitive_names.append(ssid)
                else:
                    mode, iface = None, None
                profiles.append(
                    WifiProfile(
                        uuid=summary.uuid,
                        conn_type=summary.conn_type,
                        autoconnect=summary.autoconnect,
                        autoconnect_priority=summary.autoconnect_priority,
                        mode=mode,
                        interface_name=iface,
                        active_device=summary.active_device,
                    )
                )
            else:
                profiles.append(
                    WifiProfile(
                        uuid=summary.uuid,
                        conn_type=summary.conn_type,
                        autoconnect=summary.autoconnect,
                        autoconnect_priority=summary.autoconnect_priority,
                        mode=None,
                        interface_name=None,
                        active_device=summary.active_device,
                    )
                )

    facts = NetworkFacts(
        wifi_radio_enabled=wifi_radio_enabled,
        devices=devices,
        profiles=tuple(profiles),
    )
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

            # Pre-save pessimistic state before each attempt so an external kill
            # preserves either round progress or the full-round back-off.
            if idx == last_idx:
                pre_state, _ = record_attempt_result(
                    current_state, action.device, None, clock(), wall_now=wall_clock()
                )
            else:
                pre_state = record_partial_progress(
                    current_state, action.device, [*tried_this_tick, uuid]
                )
            save_state(state_path, pre_state, emit)
            state_saved = True

            emit(f"event=attempt device={action.device} uuid={uuid}")
            cmd = [
                "nmcli",
                "--wait",
                str(NMCLI_UP_WAIT_S),
                "connection",
                "up",
                "uuid",
                uuid,
                "ifname",
                action.device,
            ]
            try:
                up_res = nmcli_runner(cmd, NMCLI_UP_TIMEOUT_S)
            except FileNotFoundError:
                emit("event=skip reason=nmcli_missing")
                save_state(state_path, _clear_all_grace(current_state), emit)
                return 0
            except OSError as exc:
                detail = sanitize_stderr(str(exc), sensitive_names)
                emit(f"event=skip reason=nmcli_unusable cmd=connection_up detail={detail}")
                save_state(state_path, _clear_all_grace(current_state), emit)
                return 0
            except subprocess.TimeoutExpired:
                emit(
                    f"event=failure device={action.device} uuid={uuid} "
                    "rc=timeout stderr=nmcli timed out"
                )
                tried_this_tick.append(uuid)
                continue

            if up_res.returncode == 0:
                succeeded_uuid = uuid
                break
            if _is_nm_not_running(up_res):
                emit("event=skip reason=networkmanager_not_running")
                save_state(state_path, _clear_all_grace(current_state), emit)
                return 0
            detail = sanitize_stderr(up_res.stderr, sensitive_names)
            emit(
                f"event=failure device={action.device} uuid={uuid} "
                f"rc={up_res.returncode} stderr={detail}"
            )
            tried_this_tick.append(uuid)

        if succeeded_uuid is not None or not cut_by_budget:
            current_state, outcome_logs = record_attempt_result(
                current_state, action.device, succeeded_uuid, clock(), wall_now=wall_clock()
            )
            for line in outcome_logs:
                emit(line)
            save_state(state_path, current_state, emit)
            state_saved = True
        else:
            if tried_this_tick:
                current_state = record_partial_progress(
                    current_state, action.device, tried_this_tick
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
    return run_tick(resolve_state_path())


if __name__ == "__main__":
    sys.exit(main())
