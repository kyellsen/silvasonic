"""Static unit, hardening, Caddyfile, drop-in, and ADR-0020 budget checks for Stage 2 native units.

Verifies every Stage 2 systemd unit and host drop-in under ``deploy/native/`` against:
- ADR-0042 (§2.2, §2.4, §2.6, §2.10)
- ADR-0020 (§2.1-§2.3: 4 GB Pi 5 native memory budget <= 2720 MiB and OOM priority hierarchy)
- Chief Addendum (2026-12-12): runtime directory ownership, prototype network-helper parity,
  station-user rendering via ``deploy/native/install.py``, slice isolation, plain-HTTP-now /
  HTTPS-later Caddyfile invariants, and per-unit directory enumeration with named exceptions.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from silvasonic.api.auth import middleware as api_middleware
from silvasonic.api.settings import parse_trusted_proxies
from silvasonic.core.schemas import network
from starlette.requests import Request

_ROOT = Path(__file__).resolve().parents[2]
_NATIVE_DIR = _ROOT / "deploy" / "native"
_SYSTEMD_DIR = _NATIVE_DIR / "systemd"
_STAGE2_DIR = _NATIVE_DIR / "stage2"
_STAGE2_SYSTEMD_DIR = _STAGE2_DIR / "systemd"
_CADDY_DIR = _STAGE2_DIR / "caddy"
_CADDYFILE = _CADDY_DIR / "Caddyfile"
_CADDY_DROPIN = _CADDY_DIR / "caddy.service.d" / "silvasonic.conf"
_JOURNALD_CONF = _STAGE2_DIR / "journald" / "50-silvasonic.conf"
_TMPFILES_CONF = _NATIVE_DIR / "tmpfiles" / "silvasonic.conf"
_INSTALL_PY = _NATIVE_DIR / "install.py"
_BUILD_RELEASE_PY = _ROOT / "scripts" / "build_release.py"
_PROTOTYPE_HELPER_UNIT = _ROOT / "deploy" / "network-helper" / "silvasonic-network-helper.service"
_WIFI_WATCHDOG_UNIT = _ROOT / "deploy" / "wifi-watchdog" / "silvasonic-wifi-watchdog.service"
_API_APP_PY = _ROOT / "services" / "api" / "src" / "silvasonic" / "api" / "app.py"
_ADR_0042 = _ROOT / "docs" / "adr" / "0042-native-units-rust-first.md"

_EXPECTED_STAGE1_SYSTEMD_FILES: frozenset[str] = frozenset(
    {
        "silvasonic-recorder@.service",
        "silvasonic-capture.slice",
        "silvasonic.slice",
    }
)

_VERIFY_FATAL_WARNING_MARKERS: tuple[str, ...] = (
    "Unknown key name",
    "Unknown key ",
    "Failed to parse",
    "ignoring",
)

_VERIFY_EXTERNAL_HOST_UNITS: frozenset[str] = frozenset(
    {
        "multi-user.target",
        "local-fs.target",
        "sound.target",
        "slices.target",
        "network-online.target",
        "systemd-tmpfiles-setup.service",
        "NetworkManager.service",
        "dbus.service",
        "system.slice",
        "sysinit.target",
        "basic.target",
        "shutdown.target",
    }
)

_VERIFY_MISSING_UNIT_MARKERS: tuple[str, ...] = (
    "not found",
    "does not exist",
    "No such file or directory",
    "is not loaded",
)

_EXPECTED_STAGE2_UNITS: frozenset[str] = frozenset(
    {
        "silvasonic.target",
        "silvasonic-memory-class.service",
        "silvasonic-database-recover.service",
        "silvasonic-database-migrate.service",
        "silvasonic-controller.service",
        "silvasonic-processor.service",
        "silvasonic-api.service",
        "silvasonic-birdnet.service",
        "silvasonic-bats.service",
        "silvasonic-fleet-agent.service",
        "silvasonic-network-helper.service",
    }
)

_STAGE2_PYTHON_SERVICES: frozenset[str] = frozenset(
    {
        "silvasonic-database-recover.service",
        "silvasonic-database-migrate.service",
        "silvasonic-controller.service",
        "silvasonic-processor.service",
        "silvasonic-api.service",
        "silvasonic-birdnet.service",
        "silvasonic-bats.service",
        "silvasonic-fleet-agent.service",
    }
)

_STAGE2_USER_AND_PATH_SERVICES: frozenset[str] = _STAGE2_PYTHON_SERVICES | {
    "silvasonic-network-helper.service",
}

_SERVICE_CONTEXT_UNITS: frozenset[str] = frozenset(
    {
        "silvasonic-controller.service",
        "silvasonic-processor.service",
        "silvasonic-api.service",
        "silvasonic-birdnet.service",
        "silvasonic-bats.service",
        "silvasonic-fleet-agent.service",
    }
)

_DB_CLIENT_SERVICES: frozenset[str] = frozenset(
    {
        "silvasonic-controller.service",
        "silvasonic-processor.service",
        "silvasonic-api.service",
        "silvasonic-birdnet.service",
        "silvasonic-bats.service",
    }
)

# Named per-unit hardening exceptions with explicit reasons (Addendum #8).
# Any unit in deploy/native/systemd/ absent from an exception table MUST meet the baseline.
_ROOT_SERVICE_EXCEPTIONS: dict[str, str] = {
    "silvasonic-memory-class.service": (
        "Boot-time oneshot calling systemctl set-property --runtime on worker units "
        "(ADR-0056 §2.7)."
    ),
    "silvasonic-network-helper.service": (
        "Host link-control daemon talking to NetworkManager over system D-Bus and AF_NETLINK "
        "(ADR-0048)."
    ),
}

_DBUS_ACCESS_EXCEPTIONS: dict[str, str] = {
    "silvasonic-memory-class.service": (
        "Calls systemctl set-property --runtime over system D-Bus / systemd socket (ADR-0056 §2.7)."
    ),
    "silvasonic-network-helper.service": (
        "Requires /run/dbus/system_bus_socket to manage NetworkManager (ADR-0048)."
    ),
}

_NETWORK_EXCEPTIONS: dict[str, str] = {
    "silvasonic-processor.service": (
        "Outbound internet for Cloud-Sync (rclone) and sole species portrait fetcher "
        "(ADR-0042 §2.10)."
    ),
    "silvasonic-api.service": (
        "Loopback-only HTTP listener (127.0.0.1:8000) behind Caddy "
        "(IPAddressDeny=any, IPAddressAllow=localhost)."
    ),
    "silvasonic-fleet-agent.service": (
        "Polls local Station API on loopback and pushes outbound HTTPS reports to fleet server "
        "(ADR-0047)."
    ),
    "silvasonic-network-helper.service": (
        "Host link control via AF_NETLINK and system D-Bus; IPAddressDeny=any blocks IP traffic."
    ),
}

_MDWE_EXCEPTIONS: dict[str, str] = {
    "silvasonic-processor.service": "soundfile/cffi dynamic FFI closures require W^X exemption.",
    "silvasonic-birdnet.service": "ONNX Runtime JIT code generation requires W^X.",
    "silvasonic-bats.service": "ONNX Runtime JIT execution requires W^X.",
}

_PROTECT_CLOCK_EXCEPTIONS: dict[str, str] = {
    "silvasonic-recorder@.service": (
        "Calls read-only adjtimex(2) (modes=0) in clock.rs with CapabilityBoundingSet= empty."
    ),
    "silvasonic-api.service": (
        "Calls read-only adjtimex(2) (modes=0) in app.py:clock_is_synchronized() for auth "
        "retention age cutoffs with CapabilityBoundingSet= empty."
    ),
}

_NO_WATCHDOG_EXCEPTIONS: dict[str, str] = {
    "silvasonic-memory-class.service": (
        "Type=oneshot worker memory-class setup exits on completion."
    ),
    "silvasonic-database-recover.service": "Type=oneshot schema recovery exits on completion.",
    "silvasonic-database-migrate.service": "Type=oneshot schema migration exits on completion.",
    "silvasonic-network-helper.service": (
        "Type=notify Unix-socket daemon without a watchdog loop (signals READY=1 and STOPPING=1)."
    ),
}

_NON_ROOT_BASELINE_HARDENING: dict[str, str] = {
    "NoNewPrivileges": "yes",
    "PrivateTmp": "yes",
    "ProtectSystem": "strict",
    "ProtectHome": "yes",
    "ProtectKernelTunables": "yes",
    "ProtectKernelModules": "yes",
    "ProtectControlGroups": "yes",
    "LockPersonality": "yes",
    "RestrictSUIDSGID": "yes",
    "RestrictRealtime": "yes",
    "RestrictNamespaces": "yes",
    "CapabilityBoundingSet": "",
    "DevicePolicy": "closed",
}

_FOUR_GB_BUDGET_CAP_MIB = 2720
_EXPECTED_FOUR_GB_SUM_MIB = 2720
_RECORDERS_ON_DEFAULT_STATION = 2


def _load_module_by_path(module_name: str, file_path: Path) -> Any:
    """Load a standalone Python script by filesystem path (ty-clean)."""
    assert file_path.is_file(), f"Missing module file: {file_path}"
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    assert spec is not None and spec.loader is not None, f"Cannot build spec for {file_path}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _parse_unit_text(text: str) -> dict[str, dict[str, list[str]]]:
    """Parse a systemd unit or drop-in file, preserving repeated directives."""
    sections: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    current: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            continue
        if current is not None and "=" in line:
            key, value = line.split("=", 1)
            sections[current][key.strip()].append(value.strip())
    return sections


def _parse_unit(path: Path) -> dict[str, dict[str, list[str]]]:
    """Parse ``path`` as a systemd INI file."""
    assert path.is_file(), f"Missing systemd file: {path}"
    return _parse_unit_text(path.read_text(encoding="utf-8"))


def _service_env(unit: dict[str, dict[str, list[str]]]) -> dict[str, str]:
    """Extract ``Environment=KEY=VALUE`` assignments from ``[Service]``."""
    env: dict[str, str] = {}
    for entry in unit["Service"].get("Environment", []):
        assert "=" in entry, f"Malformed Environment= entry: {entry!r}"
        key, value = entry.split("=", 1)
        env[key] = value
    return env


def _tokens(unit: dict[str, dict[str, list[str]]], section: str, key: str) -> list[str]:
    """Split all space-separated tokens across repeated ``section`` / ``key`` directives."""
    result: list[str] = []
    for entry in unit[section].get(key, []):
        result.extend(entry.split())
    return result


def _effective_tokens(unit: dict[str, dict[str, list[str]]], section: str, key: str) -> list[str]:
    """Resolve space-separated systemd list directives honoring empty reset lines."""
    result: list[str] = []
    for entry in unit[section].get(key, []):
        if not entry.strip():
            result.clear()
        else:
            result.extend(entry.split())
    return result


def _mib(raw: str) -> int:
    """Convert a systemd memory value (e.g. ``256M``, ``1G``) to MiB."""
    match = re.fullmatch(r"(\d+)([MG])", raw)
    assert match is not None, f"Unexpected systemd memory format: {raw!r}"
    amount = int(match.group(1))
    return amount if match.group(2) == "M" else amount * 1024


def _discovered_service_units() -> list[Path]:
    """Enumerate every ``*.service`` file across Stage 1 and Stage 2 systemd directories."""
    stage1_units = sorted(_SYSTEMD_DIR.glob("*.service")) if _SYSTEMD_DIR.is_dir() else []
    stage2_units = (
        sorted(_STAGE2_SYSTEMD_DIR.glob("*.service")) if _STAGE2_SYSTEMD_DIR.is_dir() else []
    )
    overlap = {p.name for p in stage1_units} & {p.name for p in stage2_units}
    assert not overlap, f"Duplicate .service units across Stage 1 and stage2: {sorted(overlap)}"
    units = sorted([*stage1_units, *stage2_units], key=lambda p: p.name)
    assert units, f"No .service files found in {_SYSTEMD_DIR} or {_STAGE2_SYSTEMD_DIR}"
    return units


def _unexpected_systemd_verify_warnings(output: str) -> list[str]:
    """Return warning lines from ``systemd-analyze verify`` outside named missing host units.

    Always flags ``Unknown key name``, ``Unknown key``, ``Failed to parse``, and ``ignoring``
    lines even when ``systemd-analyze verify`` returns exit code 0, and filters lines about
    absent non-Silvasonic host units strictly by explicit unit name (never wholesale).
    """
    unexpected: list[str] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if any(marker in line for marker in _VERIFY_FATAL_WARNING_MARKERS):
            unexpected.append(line)
            continue
        mentions_our_unit = "silvasonic" in line or "caddy.service.d/silvasonic.conf" in line
        is_named_missing_external = (
            not mentions_our_unit
            and any(ext in line for ext in _VERIFY_EXTERNAL_HOST_UNITS)
            and any(marker in line for marker in _VERIFY_MISSING_UNIT_MARKERS)
        )
        if not is_named_missing_external:
            unexpected.append(line)
    return unexpected


def _strip_caddy_comments(text: str) -> list[str]:
    """Return non-empty Caddyfile lines with ``#`` comments stripped."""
    active: list[str] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            active.append(line)
    return active


def _caddy_top_level_blocks(active: list[str]) -> list[tuple[str, list[str]]]:
    """Split a Caddyfile into top-level ``(header, body_lines)`` blocks."""
    blocks: list[tuple[str, list[str]]] = []
    header = ""
    body: list[str] = []
    depth = 0
    for line in active:
        # Remove inline Caddy placeholders ({$VAR}, {scheme}, {host}, ...) before counting braces.
        without_placeholders = re.sub(r"\{[^{}\s]+\}", "", line)
        opens = without_placeholders.count("{")
        closes = without_placeholders.count("}")
        if depth == 0:
            header = line.removesuffix("{").strip() if opens > closes else line.strip()
            body = []
            depth += opens - closes
            if depth == 0:
                blocks.append((header, body))
        else:
            depth += opens - closes
            if depth == 0:
                blocks.append((header, body))
            else:
                body.append(line)
    assert depth == 0, "Unbalanced braces in Caddyfile"
    return blocks


def _adr_0042_var_lib_rw_paths() -> dict[str, set[str]]:
    """Parse ADR-0042 §2.10 table and extract each unit's RW ``/var/lib/silvasonic/...`` set."""
    text = _ADR_0042.read_text(encoding="utf-8")
    section_start = text.index("### 2.10 Unit Layout Table")
    section_text = text[section_start:]
    table_end = section_text.index("\n**4 GB Pi 5 steady-state memory sum")
    table_lines = [
        line for line in section_text[:table_end].splitlines() if line.startswith("| **`")
    ]
    rw_by_unit: dict[str, set[str]] = {}
    for line in table_lines:
        cols = [col.strip() for col in line.strip("|").split("|")]
        unit_match = re.search(r"`([^`]+)`", cols[0])
        assert unit_match is not None, f"Could not parse unit name from ADR-0042 row: {line}"
        unit_name = unit_match.group(1)
        reads_writes = cols[4]
        if "**RW:**" not in reads_writes:
            rw_by_unit[unit_name] = set()
            continue
        rw_part = reads_writes.split("**RW:**", 1)[1]
        if "**Dev:**" in rw_part:
            rw_part = rw_part.split("**Dev:**", 1)[0]
        paths = set(re.findall(r"`(/var/lib/silvasonic(?:/[A-Za-z0-9._-]+)*)`", rw_part))
        rw_by_unit[unit_name] = paths
    return rw_by_unit


def _adr_0042_all_rw_paths() -> dict[str, frozenset[str]]:
    """Parse ADR-0042 §2.10 for every unit's full RW path set (``/var/lib``, ``/run``, ...)."""
    text = _ADR_0042.read_text(encoding="utf-8")
    section_start = text.index("### 2.10 Unit Layout Table")
    section_text = text[section_start:]
    table_end = section_text.index("\n**4 GB Pi 5 steady-state memory sum")
    table_lines = [
        line for line in section_text[:table_end].splitlines() if line.startswith("| **`")
    ]
    rw_by_unit: dict[str, frozenset[str]] = {}
    for line in table_lines:
        cols = [col.strip() for col in line.strip("|").split("|")]
        unit_match = re.search(r"`([^`]+)`", cols[0])
        assert unit_match is not None, f"Could not parse unit name from ADR-0042 row: {line}"
        unit_name = unit_match.group(1)
        if unit_name == "silvasonic-recorder@<instance-id>.service":
            unit_name = "silvasonic-recorder@.service"
        elif unit_name == "caddy.service":
            unit_name = "caddy.service.d/silvasonic.conf"
        reads_writes = cols[4]
        if "**RW:**" not in reads_writes:
            rw_by_unit[unit_name] = frozenset()
            continue
        rw_part = reads_writes.split("**RW:**", 1)[1]
        if "**Dev:**" in rw_part:
            rw_part = rw_part.split("**Dev:**", 1)[0]
        paths = frozenset(re.findall(r"`(/[A-Za-z0-9._/-]+)`", rw_part))
        rw_by_unit[unit_name] = paths
    return rw_by_unit


@dataclass(frozen=True)
class _UnitAccessSpec:
    """Exact ``ReadWritePaths=`` and ``InaccessiblePaths=`` contract for one shipped unit."""

    read_write: frozenset[str]
    inaccessible: frozenset[str]


_NETWORK_HELPER_SOCKET_DIR = "/run/silvasonic-network-helper"
_HIDDEN_HELPER_SOCKET = f"-{_NETWORK_HELPER_SOCKET_DIR}"
_HIDDEN_DATABASE = "-/var/lib/silvasonic/database"
_DBUS_SOCKET = "/run/dbus/system_bus_socket"

# Single source of truth for "who may reach what" (R1, R3, R4, R5) across every
# *.service under deploy/native/systemd and deploy/native/stage2/systemd plus the
# shipped non-root Caddy drop-in.
_UNIT_ACCESS_TABLE: dict[str, _UnitAccessSpec] = {
    "silvasonic-recorder@.service": _UnitAccessSpec(
        read_write=frozenset({"/run/silvasonic", "/var/lib/silvasonic/recorder"}),
        inaccessible=frozenset({_DBUS_SOCKET, _HIDDEN_HELPER_SOCKET, _HIDDEN_DATABASE}),
    ),
    "silvasonic-memory-class.service": _UnitAccessSpec(
        read_write=frozenset(),
        inaccessible=frozenset({_HIDDEN_HELPER_SOCKET, _HIDDEN_DATABASE}),
    ),
    "silvasonic-database-recover.service": _UnitAccessSpec(
        read_write=frozenset({"/var/lib/silvasonic/database"}),
        inaccessible=frozenset({_DBUS_SOCKET, _HIDDEN_HELPER_SOCKET}),
    ),
    "silvasonic-database-migrate.service": _UnitAccessSpec(
        read_write=frozenset({"/var/lib/silvasonic/database"}),
        inaccessible=frozenset({_DBUS_SOCKET, _HIDDEN_HELPER_SOCKET}),
    ),
    "silvasonic-controller.service": _UnitAccessSpec(
        read_write=frozenset(
            {
                "/var/lib/silvasonic/database",
                "/var/lib/silvasonic/config",
                "/var/lib/silvasonic/controller",
                "/var/lib/silvasonic/recorder",
                "/run/silvasonic/controller",
            }
        ),
        inaccessible=frozenset({_DBUS_SOCKET, _HIDDEN_HELPER_SOCKET}),
    ),
    "silvasonic-processor.service": _UnitAccessSpec(
        read_write=frozenset(
            {
                "/var/lib/silvasonic/database",
                "/var/lib/silvasonic/recorder",
                "/var/lib/silvasonic/processor",
                "/var/lib/silvasonic/birdnet",
                "/var/lib/silvasonic/bats",
                "/run/silvasonic/processor",
            }
        ),
        inaccessible=frozenset({_DBUS_SOCKET, _HIDDEN_HELPER_SOCKET}),
    ),
    "silvasonic-api.service": _UnitAccessSpec(
        read_write=frozenset({"/var/lib/silvasonic/database", "/run/silvasonic/api"}),
        inaccessible=frozenset({_DBUS_SOCKET}),
    ),
    "silvasonic-birdnet.service": _UnitAccessSpec(
        read_write=frozenset(
            {
                "/var/lib/silvasonic/database",
                "/var/lib/silvasonic/birdnet",
                "/run/silvasonic/birdnet",
            }
        ),
        inaccessible=frozenset({_DBUS_SOCKET, _HIDDEN_HELPER_SOCKET}),
    ),
    "silvasonic-bats.service": _UnitAccessSpec(
        read_write=frozenset(
            {
                "/var/lib/silvasonic/database",
                "/var/lib/silvasonic/bats",
                "/run/silvasonic/bats",
            }
        ),
        inaccessible=frozenset({_DBUS_SOCKET, _HIDDEN_HELPER_SOCKET}),
    ),
    "silvasonic-fleet-agent.service": _UnitAccessSpec(
        read_write=frozenset({"/run/silvasonic/fleet-agent"}),
        inaccessible=frozenset(
            {
                _DBUS_SOCKET,
                _HIDDEN_HELPER_SOCKET,
                _HIDDEN_DATABASE,
                "-/var/lib/silvasonic/recorder",
                "-/var/lib/silvasonic/birdnet",
                "-/var/lib/silvasonic/bats",
                "-/var/lib/silvasonic/config",
            }
        ),
    ),
    "silvasonic-network-helper.service": _UnitAccessSpec(
        read_write=frozenset(
            {
                "/var/lib/silvasonic/network-helper",
                "/run/silvasonic-network-helper",
            }
        ),
        inaccessible=frozenset({_HIDDEN_DATABASE}),
    ),
    "caddy.service.d/silvasonic.conf": _UnitAccessSpec(
        read_write=frozenset({"/var/lib/caddy"}),
        inaccessible=frozenset({_DBUS_SOCKET, _HIDDEN_HELPER_SOCKET, _HIDDEN_DATABASE}),
    ),
}

_WHOLE_ROOTS_NEVER_HIDDEN: frozenset[str] = frozenset(
    {"/run", "/etc/silvasonic", "/var/lib/silvasonic"}
)

_FORBIDDEN_ACCESS_WIDENING_KEYS: tuple[str, ...] = (
    "ReadWriteDirectories",
    "StateDirectory",
    "BindPaths",
    "BindReadOnlyPaths",
    "ConfigurationDirectory",
    "CacheDirectory",
    "LogsDirectory",
)


def _shipped_access_unit_texts() -> dict[str, str]:
    """Read every shipped ``*.service`` under ``deploy/native/`` plus the Caddy drop-in."""
    units: dict[str, str] = {
        path.name: path.read_text(encoding="utf-8") for path in _discovered_service_units()
    }
    units["caddy.service.d/silvasonic.conf"] = _CADDY_DROPIN.read_text(encoding="utf-8")
    return units


def _assert_unit_access_table(units: Mapping[str, str]) -> None:
    """Enforce the exact ``_UNIT_ACCESS_TABLE`` over ``units`` (R1, R3, R4, R5)."""
    expected_names = set(_UNIT_ACCESS_TABLE)
    actual_names = set(units)
    assert actual_names == expected_names, (
        "Unit set mismatch against _UNIT_ACCESS_TABLE: "
        f"unlisted={sorted(actual_names - expected_names)}, "
        f"missing={sorted(expected_names - actual_names)}"
    )

    for unit_name in sorted(expected_names):
        spec = _UNIT_ACCESS_TABLE[unit_name]
        parsed = _parse_unit_text(units[unit_name])

        for forbidden_key in _FORBIDDEN_ACCESS_WIDENING_KEYS:
            widening = _effective_tokens(parsed, "Service", forbidden_key)
            assert not widening, (
                f"{unit_name} must not widen access via {forbidden_key}=: {widening!r}"
            )

        rw_tokens = _effective_tokens(parsed, "Service", "ReadWritePaths")
        assert len(rw_tokens) == len(set(rw_tokens)), (
            f"{unit_name} has duplicate ReadWritePaths= tokens: {rw_tokens!r}"
        )
        assert frozenset(rw_tokens) == spec.read_write, (
            f"{unit_name} ReadWritePaths= mismatch: "
            f"actual={sorted(rw_tokens)} vs expected={sorted(spec.read_write)}"
        )

        inacc_tokens = _effective_tokens(parsed, "Service", "InaccessiblePaths")
        assert len(inacc_tokens) == len(set(inacc_tokens)), (
            f"{unit_name} has duplicate InaccessiblePaths= tokens: {inacc_tokens!r}"
        )
        hidden_whole_roots = {tok.lstrip("-") for tok in inacc_tokens} & _WHOLE_ROOTS_NEVER_HIDDEN
        assert not hidden_whole_roots, (
            f"{unit_name} must never hide whole roots {sorted(hidden_whole_roots)}"
        )
        assert frozenset(inacc_tokens) == spec.inaccessible, (
            f"{unit_name} InaccessiblePaths= mismatch: "
            f"actual={sorted(inacc_tokens)} vs expected={sorted(spec.inaccessible)}"
        )


@pytest.mark.unit
class TestStage2UnitSetAndDirectives:
    """R1: Complete Stage 2 unit set, ordering, credentials, and environment isolation."""

    def test_all_nine_stage2_units_exist(self) -> None:
        stage1_present = {p.name for p in _SYSTEMD_DIR.iterdir() if p.is_file()}
        assert stage1_present == _EXPECTED_STAGE1_SYSTEMD_FILES, (
            f"D1: deploy/native/systemd/ must hold only Stage 1 files "
            f"{sorted(_EXPECTED_STAGE1_SYSTEMD_FILES)}, found {sorted(stage1_present)}"
        )
        assert not (_NATIVE_DIR / "caddy").exists(), (
            "D1: Caddy files must live under deploy/native/stage2/caddy/, not deploy/native/caddy/"
        )
        assert not (_NATIVE_DIR / "journald").exists(), (
            "D1: journald drop-in must live under deploy/native/stage2/journald/, "
            "not deploy/native/journald/"
        )
        assert _STAGE2_SYSTEMD_DIR.is_dir(), f"D1: missing {_STAGE2_SYSTEMD_DIR}"
        present = {p.name for p in _STAGE2_SYSTEMD_DIR.iterdir() if p.is_file()}
        assert present == _EXPECTED_STAGE2_UNITS, (
            f"Stage 2 units mismatch under {_STAGE2_SYSTEMD_DIR}: "
            f"missing={sorted(_EXPECTED_STAGE2_UNITS - present)}, "
            f"unexpected={sorted(present - _EXPECTED_STAGE2_UNITS)}"
        )

    def test_target_wants_tier1_and_workers_and_never_references_recorder(self) -> None:
        target_path = _STAGE2_SYSTEMD_DIR / "silvasonic.target"
        raw = target_path.read_text(encoding="utf-8")
        assert "silvasonic-recorder" not in raw, (
            "silvasonic.target must never reference or block silvasonic-recorder@*"
        )
        target = _parse_unit(target_path)
        assert target["Install"]["WantedBy"] == ["multi-user.target"]
        wants = set(_tokens(target, "Unit", "Wants"))
        expected_wants = {
            "silvasonic-controller.service",
            "silvasonic-processor.service",
            "silvasonic-api.service",
            "silvasonic-birdnet.service",
            "silvasonic-bats.service",
            "silvasonic-fleet-agent.service",
        }
        assert expected_wants <= wants, f"silvasonic.target Wants= missing {expected_wants - wants}"

    def test_optional_root_network_helper_is_not_unconditionally_started_by_target(self) -> None:
        """ADR-0056 §2.2, §2.6 (P4): network-helper joins Wants=, gated by marker, no [Install]."""
        target = _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic.target")
        helper = _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-network-helper.service")
        wants = set(_tokens(target, "Unit", "Wants"))

        assert "silvasonic-network-helper.service" in wants, (
            "ADR-0056 P4: silvasonic.target Wants= must include silvasonic-network-helper.service"
        )
        assert helper["Unit"].get("ConditionPathExists") == [
            "/etc/silvasonic/network-helper.enabled"
        ], (
            "ADR-0056 P4: silvasonic-network-helper.service must gate on "
            "ConditionPathExists=/etc/silvasonic/network-helper.enabled"
        )
        assert "silvasonic.target" in _tokens(helper, "Unit", "PartOf"), (
            "silvasonic-network-helper.service must declare PartOf=silvasonic.target"
        )
        assert not helper.get("Install"), (
            "ADR-0056 P4: silvasonic-network-helper.service must drop [Install] once marker-gated"
        )

    @pytest.mark.parametrize("unit_name", sorted(_STAGE2_PYTHON_SERVICES))
    def test_stage2_python_unit_common_env_and_release_env(self, unit_name: str) -> None:
        unit = _parse_unit(_STAGE2_SYSTEMD_DIR / unit_name)
        service = unit["Service"]
        env = _service_env(unit)

        exec_starts = service.get("ExecStart", [])
        assert len(exec_starts) == 1, f"{unit_name} must define exactly one ExecStart="
        assert exec_starts[0].startswith("/opt/silvasonic/current/venv/bin/python -m "), (
            f"{unit_name} ExecStart= must use the release venv python: {exec_starts[0]!r}"
        )
        assert env.get("SILVASONIC_DEVELOPMENT_MODE") == "false", (
            f"{unit_name} must set SILVASONIC_DEVELOPMENT_MODE=false"
        )
        assert "-/opt/silvasonic/current/release.env" in service.get("EnvironmentFile", []), (
            f"{unit_name} must load EnvironmentFile=-/opt/silvasonic/current/release.env"
        )
        assert "SILVASONIC_RELEASE_VERSION" not in env, (
            f"{unit_name} must not hardcode empty SILVASONIC_RELEASE_VERSION in Environment="
        )
        assert "PYTHONPYCACHEPREFIX" not in env, (
            f"{unit_name} must not set PYTHONPYCACHEPREFIX (bytecode ships beside sources)"
        )

    @pytest.mark.parametrize(
        ("unit_name", "watchdog", "expect_health_disabled"),
        [
            ("silvasonic-controller.service", "60s", True),
            ("silvasonic-processor.service", "120s", True),
            ("silvasonic-api.service", "60s", False),
            ("silvasonic-birdnet.service", "180s", True),
            ("silvasonic-bats.service", "180s", True),
            ("silvasonic-fleet-agent.service", "120s", True),
        ],
    )
    def test_service_context_units_notify_watchdog_and_disable_redis(
        self, unit_name: str, watchdog: str, expect_health_disabled: bool
    ) -> None:
        unit = _parse_unit(_STAGE2_SYSTEMD_DIR / unit_name)
        service = unit["Service"]
        env = _service_env(unit)

        assert service.get("Type") == ["notify"]
        assert service.get("NotifyAccess") == ["main"]
        assert service.get("WatchdogSec") == [watchdog]
        assert "SILVASONIC_REDIS_URL" in env and env["SILVASONIC_REDIS_URL"] == "", (
            f"{unit_name} must set empty SILVASONIC_REDIS_URL= before Wave 7"
        )
        if expect_health_disabled:
            assert env.get("SILVASONIC_HEALTH_HTTP_ENABLED") == "false"

    def test_database_migrate_unit_directives(self) -> None:
        unit = _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-database-migrate.service")
        service = unit["Service"]

        assert service.get("Type") == ["oneshot"]
        assert service.get("RemainAfterExit") == ["yes"]
        assert service.get("User") == ["silvasonic"]
        assert service.get("Group") == ["silvasonic"]
        assert "-/etc/silvasonic/station.env" in service.get("EnvironmentFile", [])
        assert service["ExecStart"] == [
            "/opt/silvasonic/current/venv/bin/python -m silvasonic.core.database.migrate "
            '--database "${SILVASONIC_DATA_ROOT}/database/silvasonic.db"'
        ]
        assert "silvasonic-database-recover.service" in _tokens(unit, "Unit", "Requires")
        assert "silvasonic-database-recover.service" in _tokens(unit, "Unit", "After")
        before = set(_tokens(unit, "Unit", "Before"))
        assert before >= _DB_CLIENT_SERVICES, (
            f"database-migrate Before= missing {_DB_CLIENT_SERVICES - before}"
        )
        assert "WatchdogSec" not in service

    def test_database_recover_unit_directives_and_sandbox_parity(self) -> None:
        recover = _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-database-recover.service")
        migrate_unit = _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-database-migrate.service")
        service = recover["Service"]

        assert service.get("Type") == ["oneshot"]
        assert service.get("RemainAfterExit") == ["yes"]
        assert service.get("User") == ["silvasonic"]
        assert service.get("Group") == ["silvasonic"]
        assert "-/etc/silvasonic/station.env" in service.get("EnvironmentFile", [])
        assert service["ExecStart"] == [
            "/opt/silvasonic/current/venv/bin/python -m silvasonic.core.database.recover "
            '--database "${SILVASONIC_DATA_ROOT}/database/silvasonic.db"'
        ]
        assert "silvasonic-database-migrate.service" in _tokens(recover, "Unit", "Before")
        assert _tokens(recover, "Service", "ReadWritePaths") == ["/var/lib/silvasonic/database"]
        assert "WatchdogSec" not in service

        # ADR-0056 §2.4: recover unit carries the exact sandbox and limits of the migration unit.
        for key in (
            "MemoryHigh",
            "MemoryMax",
            "CPUQuota",
            "IOWeight",
            "OOMScoreAdjust",
            "Nice",
            "NoNewPrivileges",
            "PrivateTmp",
            "ProtectSystem",
            "ProtectHome",
            "ProtectKernelTunables",
            "ProtectKernelModules",
            "ProtectKernelLogs",
            "ProtectControlGroups",
            "ProtectClock",
            "LockPersonality",
            "RestrictSUIDSGID",
            "RestrictRealtime",
            "RestrictNamespaces",
            "CapabilityBoundingSet",
            "AmbientCapabilities",
            "DevicePolicy",
            "MemoryDenyWriteExecute",
            "PrivateNetwork",
            "IPAddressDeny",
            "RestrictAddressFamilies",
            "InaccessiblePaths",
            "ReadWritePaths",
        ):
            assert service.get(key) == migrate_unit["Service"].get(key), (
                f"recover unit sandbox/limit directive {key} differs from migrate unit: "
                f"{service.get(key)!r} vs {migrate_unit['Service'].get(key)!r}"
            )

    @staticmethod
    def _assert_recorder_isolated_from_db_units(
        unit_dirs: tuple[Path, ...],
        extra_dropins: tuple[tuple[str, Path], ...],
        udev_rule_path: Path,
    ) -> None:
        """Build the full unit/drop-in dependency graph and prove Recorder isolation."""
        udev_rule = udev_rule_path.read_text(encoding="utf-8")
        assert "silvasonic-database-recover" not in udev_rule
        assert "silvasonic-database-migrate" not in udev_rule

        # Collect every unit file AND every ``<unit>.d/*.conf`` drop-in across all unit dirs.
        unit_sources: list[tuple[str, Path]] = list(extra_dropins)
        for directory in unit_dirs:
            if not directory.is_dir():
                continue
            for entry in sorted(directory.iterdir()):
                if entry.is_file():
                    unit_sources.append((entry.name, entry))
                elif entry.is_dir() and entry.name.endswith(".d"):
                    parent_unit = entry.name[:-2]
                    for conf in sorted(entry.glob("*.conf")):
                        if conf.is_file():
                            unit_sources.append((parent_unit, conf))

        forward_unit_keys = (
            "Requires",
            "Wants",
            "BindsTo",
            "PartOf",
            "Requisite",
            "Upholds",
            "After",
            "OnFailure",
            "OnSuccess",
            "PropagatesReloadTo",
            "ReloadPropagatedFrom",
            "JoinsNamespaceOf",
            "Conflicts",
        )
        reverse_from_db_unit_keys = (
            "Before",
            "PartOf",
            "Requires",
            "Wants",
            "Upholds",
            "OnFailure",
            "OnSuccess",
        )
        install_reverse_keys = ("RequiredBy", "WantedBy", "UpheldBy", "Also")

        forward_edges: dict[str, set[str]] = defaultdict(set)
        reverse_from_recover: dict[str, set[str]] = defaultdict(set)
        for name, path in unit_sources:
            parsed = _parse_unit(path)
            for key in forward_unit_keys:
                for target in _tokens(parsed, "Unit", key):
                    forward_edges[name].add(target)
            for target in _tokens(parsed, "Service", "Slice"):
                forward_edges[name].add(target)
            for key in reverse_from_db_unit_keys:
                for target in _tokens(parsed, "Unit", key):
                    reverse_from_recover[name].add(target)
            for key in install_reverse_keys:
                for target in _tokens(parsed, "Install", key):
                    reverse_from_recover[name].add(target)
                    forward_edges[target].add(name)
            for target in _tokens(parsed, "Unit", "Before"):
                forward_edges[target].add(name)

        # Review 3 L6: attach instance drop-ins (e.g. silvasonic-recorder@mic0.service.d)
        # to their template and connect every slice to its systemd parent slice hierarchy.
        all_nodes: set[str] = (
            {name for name, _ in unit_sources}
            | set(forward_edges.keys())
            | {t for targets in forward_edges.values() for t in targets}
            | set(reverse_from_recover.keys())
            | {t for targets in reverse_from_recover.values() for t in targets}
            | {"silvasonic-recorder@.service", "silvasonic-capture.slice"}
        )
        for node in list(all_nodes):
            if "@" in node and node.endswith(".service") and not node.endswith("@.service"):
                template = node.split("@", 1)[0] + "@.service"
                forward_edges[template].add(node)
                reverse_from_recover[node].add(template)

            cur_slice = node
            while cur_slice.endswith(".slice") and cur_slice != "-.slice":
                stem = cur_slice[:-6]
                parent_slice = (stem.rsplit("-", 1)[0] + ".slice") if "-" in stem else "-.slice"
                forward_edges[cur_slice].add(parent_slice)
                reverse_from_recover[parent_slice].add(cur_slice)
                cur_slice = parent_slice

        def _reachable(graph: dict[str, set[str]], start: str) -> set[str]:
            seen: set[str] = set()
            stack = [start]
            while stack:
                node = stack.pop()
                for nxt in graph.get(node, ()):
                    if nxt not in seen:
                        seen.add(nxt)
                        stack.append(nxt)
            return seen

        for recorder_root in ("silvasonic-recorder@.service", "silvasonic-capture.slice"):
            deps = _reachable(forward_edges, recorder_root)
            assert "silvasonic-database-recover.service" not in deps, (
                f"{recorder_root} transitively reaches silvasonic-database-recover.service: {deps}"
            )
            assert "silvasonic-database-migrate.service" not in deps, (
                f"{recorder_root} transitively reaches silvasonic-database-migrate.service: {deps}"
            )

        from_recover = _reachable(reverse_from_recover, "silvasonic-database-recover.service")
        assert "silvasonic-recorder@.service" not in from_recover
        assert not any(u.startswith("silvasonic-recorder@") for u in from_recover)
        assert "silvasonic-capture.slice" not in from_recover

    def test_no_recorder_unit_names_database_recover_directly_or_transitively(self) -> None:
        """ADR-0056 P1 R6: prove from unit files that no Recorder path names database-recover."""
        self._assert_recorder_isolated_from_db_units(
            (_SYSTEMD_DIR, _STAGE2_SYSTEMD_DIR),
            (("caddy.service", _CADDY_DROPIN),),
            _NATIVE_DIR / "udev" / "90-silvasonic-recorder.rules",
        )

    @pytest.mark.parametrize("seed_kind", ["dropin_requires", "on_failure"])
    def test_l10_recorder_isolation_proof_catches_dropins_and_on_failure(
        self, tmp_path: Path, seed_kind: str
    ) -> None:
        """Review L10: seeded drop-in Requires= and OnFailure= edges must fail the proof."""
        s1_dir = tmp_path / "systemd"
        s2_dir = tmp_path / "stage2"
        shutil.copytree(_SYSTEMD_DIR, s1_dir)
        shutil.copytree(_STAGE2_SYSTEMD_DIR, s2_dir)

        if seed_kind == "dropin_requires":
            dropin_dir = s1_dir / "silvasonic-recorder@.service.d"
            dropin_dir.mkdir()
            (dropin_dir / "10-x.conf").write_text(
                "[Unit]\nRequires=silvasonic-database-recover.service\n",
                encoding="utf-8",
            )
        else:
            rec_unit = s1_dir / "silvasonic-recorder@.service"
            rec_unit.write_text(
                rec_unit.read_text(encoding="utf-8").replace(
                    "[Unit]\n",
                    "[Unit]\nOnFailure=silvasonic-database-migrate.service\n",
                    1,
                ),
                encoding="utf-8",
            )

        with pytest.raises(AssertionError):
            self._assert_recorder_isolated_from_db_units(
                (s1_dir, s2_dir),
                (("caddy.service", _CADDY_DROPIN),),
                _NATIVE_DIR / "udev" / "90-silvasonic-recorder.rules",
            )

    @pytest.mark.parametrize(
        "seed_kind",
        ["instance_dropin_requires", "parent_slice_requires", "parent_slice_dropin_requires"],
    )
    def test_r3_l6_recorder_isolation_proof_catches_instance_dropins_and_parent_slices(
        self, tmp_path: Path, seed_kind: str
    ) -> None:
        """Review 3 L6: instance drop-ins and parent slices requiring DB units must fail proof."""
        s1_dir = tmp_path / "systemd"
        s2_dir = tmp_path / "stage2"
        shutil.copytree(_SYSTEMD_DIR, s1_dir)
        shutil.copytree(_STAGE2_SYSTEMD_DIR, s2_dir)

        if seed_kind == "instance_dropin_requires":
            dropin_dir = s1_dir / "silvasonic-recorder@mic0.service.d"
            dropin_dir.mkdir()
            (dropin_dir / "10-x.conf").write_text(
                "[Unit]\nRequires=silvasonic-database-recover.service\n",
                encoding="utf-8",
            )
        elif seed_kind == "parent_slice_requires":
            parent_slice = s1_dir / "silvasonic.slice"
            parent_slice.write_text(
                parent_slice.read_text(encoding="utf-8").replace(
                    "[Unit]\n",
                    "[Unit]\nRequires=silvasonic-database-recover.service\n",
                    1,
                ),
                encoding="utf-8",
            )
        else:
            dropin_dir = s1_dir / "silvasonic.slice.d"
            dropin_dir.mkdir()
            (dropin_dir / "10-x.conf").write_text(
                "[Unit]\nRequires=silvasonic-database-recover.service\n",
                encoding="utf-8",
            )

        with pytest.raises(AssertionError):
            self._assert_recorder_isolated_from_db_units(
                (s1_dir, s2_dir),
                (("caddy.service", _CADDY_DROPIN),),
                _NATIVE_DIR / "udev" / "90-silvasonic-recorder.rules",
            )

    def test_controller_unit_directives(self) -> None:
        unit = _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-controller.service")
        service = unit["Service"]
        env = _service_env(unit)

        assert _tokens(unit, "Service", "SupplementaryGroups") == ["audio"]
        assert service.get("Restart") == ["on-failure"]
        assert service.get("RestartSec") == ["5s"]
        assert "silvasonic.target" in _tokens(unit, "Unit", "PartOf")
        assert "silvasonic-database-migrate.service" in _tokens(unit, "Unit", "After")
        assert "silvasonic.target" in _tokens(unit, "Install", "WantedBy")
        assert env.get("SILVASONIC_CONFIG_DIR") == "/opt/silvasonic/current/share/config"
        assert env.get("SILVASONIC_CONTROLLER_MODE") == "native"
        assert service["ExecStart"] == [
            "/opt/silvasonic/current/venv/bin/python -m silvasonic.controller"
        ]

    def test_processor_unit_directives(self) -> None:
        path = _STAGE2_SYSTEMD_DIR / "silvasonic-processor.service"
        raw = path.read_text(encoding="utf-8")
        unit = _parse_unit(path)
        service = unit["Service"]

        assert service.get("Restart") == ["on-failure"]
        assert service.get("RestartSec") == ["5s"]
        assert "silvasonic.target" in _tokens(unit, "Unit", "PartOf")
        after = set(_tokens(unit, "Unit", "After"))
        assert {"silvasonic-database-migrate.service", "silvasonic-controller.service"} <= after
        assert set(_tokens(unit, "Service", "RestrictAddressFamilies")) == {
            "AF_UNIX",
            "AF_INET",
            "AF_INET6",
        }
        assert service.get("MemoryDenyWriteExecute") == ["no"]
        assert "soundfile" in raw.lower() and "cffi" in raw.lower()
        assert service["ExecStart"] == [
            "/opt/silvasonic/current/venv/bin/python -m silvasonic.processor"
        ]

    def test_api_unit_directives_follow_addendum_1(self) -> None:
        unit = _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-api.service")
        service = unit["Service"]
        env = _service_env(unit)

        assert _tokens(unit, "Service", "SupplementaryGroups") == ["systemd-journal"], (
            "API must keep systemd-journal and never add silvasonic-net (Addendum #1)"
        )
        assert service.get("Restart") == ["on-failure"]
        assert service.get("RestartSec") == ["5s"]
        assert "silvasonic.target" in _tokens(unit, "Unit", "PartOf")
        after = set(_tokens(unit, "Unit", "After"))
        assert {"silvasonic-database-migrate.service", "silvasonic-controller.service"} <= after
        assert service.get("IPAddressDeny") == ["any"]
        assert service.get("IPAddressAllow") == ["localhost"]
        assert set(_tokens(unit, "Service", "RestrictAddressFamilies")) == {
            "AF_UNIX",
            "AF_INET",
            "AF_INET6",
        }
        assert env.get("SILVASONIC_API_HOST") == "127.0.0.1"
        assert (
            env.get("SILVASONIC_API_CONTRACT_PATH") == "/opt/silvasonic/current/share/openapi.yaml"
        )
        assert env.get("SILVASONIC_LOG_SOURCE") == "journald"
        assert env.get("SILVASONIC_API_TRUSTED_PROXIES") == "127.0.0.1,::1"
        assert "SILVASONIC_NETWORK_HELPER_SOCKET" not in env, (
            "API unit must not set SILVASONIC_NETWORK_HELPER_SOCKET (uses DEFAULT_SOCKET)"
        )
        assert service["ExecStart"] == ["/opt/silvasonic/current/venv/bin/python -m silvasonic.api"]

    def test_api_unit_allows_readonly_adjtimex_for_auth_retention(self) -> None:
        """L4: API calls read-only adjtimex(2) for auth retention; ProtectClock=yes blocks it."""
        api_src = _API_APP_PY.read_text(encoding="utf-8")
        assert "adjtimex" in api_src, "Expected clock_is_synchronized() to use adjtimex(2)"
        unit = _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-api.service")
        service = unit["Service"]
        assert "silvasonic-api.service" in _PROTECT_CLOCK_EXCEPTIONS
        assert service.get("ProtectClock") == ["no"], (
            "silvasonic-api.service must set ProtectClock=no so read-only adjtimex(2) succeeds "
            "for auth retention age cutoffs (CapabilityBoundingSet= prevents clock writes)"
        )
        assert service.get("CapabilityBoundingSet") == [""]

    @pytest.mark.parametrize(
        ("unit_name", "module", "extra_env"),
        [
            ("silvasonic-birdnet.service", "silvasonic.birdnet", {}),
            ("silvasonic-bats.service", "silvasonic.bats", {"OPENBLAS_NUM_THREADS": "1"}),
        ],
    )
    def test_analysis_worker_units_directives(
        self, unit_name: str, module: str, extra_env: dict[str, str]
    ) -> None:
        unit = _parse_unit(_STAGE2_SYSTEMD_DIR / unit_name)
        service = unit["Service"]
        env = _service_env(unit)

        assert unit["Unit"].get("StartLimitBurst") == ["5"]
        assert unit["Unit"].get("StartLimitIntervalSec") == ["600s"]
        assert "StartLimitBurst" not in service
        assert "StartLimitIntervalSec" not in service
        assert service.get("Restart") == ["on-failure"]
        assert service.get("RestartSec") == ["5s"]
        assert service.get("RestartSteps") == ["5"]
        assert service.get("RestartMaxDelaySec") == ["300s"]
        assert "silvasonic.target" in _tokens(unit, "Unit", "PartOf")
        assert "silvasonic.target" in _tokens(unit, "Install", "WantedBy")
        assert "silvasonic-database-migrate.service" in _tokens(unit, "Unit", "After")
        assert env.get("SILVASONIC_WORKER_MARKER_REQUIRED") == "true"
        for key, expected in extra_env.items():
            assert env.get(key) == expected
        assert service.get("MemoryDenyWriteExecute") == ["no"]
        assert service["ExecStart"] == [f"/opt/silvasonic/current/venv/bin/python -m {module}"]

    def test_fleet_agent_unit_directives(self) -> None:
        unit = _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-fleet-agent.service")
        service = unit["Service"]
        env = _service_env(unit)

        assert unit["Unit"].get("ConditionPathExists") == ["/etc/silvasonic/fleet.env"]
        assert "silvasonic.target" in _tokens(unit, "Unit", "PartOf")
        assert "silvasonic.target" in _tokens(unit, "Install", "WantedBy")
        env_files = service.get("EnvironmentFile", [])
        assert "-/etc/silvasonic/station.env" in env_files
        assert "/etc/silvasonic/fleet.env" in env_files
        assert service.get("Restart") == ["on-failure"]
        assert service.get("RestartSec") == ["10s"]
        assert set(_tokens(unit, "Service", "RestrictAddressFamilies")) == {
            "AF_UNIX",
            "AF_INET",
            "AF_INET6",
        }
        assert env.get("SILVASONIC_FLEET_STATION_API_URL") == "http://127.0.0.1:8000"
        assert service["ExecStart"] == [
            "/opt/silvasonic/current/venv/bin/python -m silvasonic.fleet_agent"
        ]

    def test_network_helper_unit_directives_and_prototype_parity(self) -> None:
        native = _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-network-helper.service")
        proto = _parse_unit(_PROTOTYPE_HELPER_UNIT)
        service = native["Service"]
        native_env = _service_env(native)
        proto_env = _service_env(proto)

        assert service.get("User") == ["root"]
        assert service.get("Group") == ["root"]
        assert service.get("Type") == ["notify"]
        assert service.get("Restart") == ["on-failure"]
        assert service.get("RestartSec") == ["5s"]
        assert "silvasonic.target" in _tokens(native, "Unit", "PartOf")
        after = set(_tokens(native, "Unit", "After"))
        assert {"NetworkManager.service", "dbus.service"} <= after
        assert service.get("IPAddressDeny") == ["any"]
        assert set(_tokens(native, "Service", "RestrictAddressFamilies")) == {
            "AF_UNIX",
            "AF_NETLINK",
        }
        assert native_env.get("SILVASONIC_NETWORK_HELPER_SOCKET") == str(network.DEFAULT_SOCKET)
        assert native_env.get("SILVASONIC_NETWORK_HELPER_ALLOWED_USERS") == "silvasonic"
        assert native_env.get("SILVASONIC_DEVELOPMENT_MODE") == "false"
        assert "-/opt/silvasonic/current/release.env" in service.get("EnvironmentFile", [])
        assert not [k for k in native_env if k.startswith("PYTHON")], (
            f"Stage 2 Rust network-helper unit must drop PYTHON* vars: {sorted(native_env)}"
        )
        assert service["ExecStart"] == ["/opt/silvasonic/current/bin/silvasonic-network-helper"]

        # Addendum #2: Stage 2 unit and Stage 1 prototype unit must agree so they cannot drift.
        parity_keys = (
            "SILVASONIC_NETWORK_HELPER_SOCKET",
            "SILVASONIC_NETWORK_HELPER_SOCKET_MODE",
            "SILVASONIC_NETWORK_HELPER_SOCKET_GROUP",
            "SILVASONIC_NETWORK_HELPER_STATE_PATH",
            "SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S",
        )
        for key in parity_keys:
            assert native_env.get(key) == proto_env.get(key), (
                f"Stage 2 network-helper drifted from prototype unit on {key}: "
                f"native={native_env.get(key)!r} vs prototype={proto_env.get(key)!r}"
            )

    def test_no_stage2_unit_starts_network_helper_through_python(self) -> None:
        """R8 gate: fail if any Stage 2 unit starts silvasonic.network_helper through Python."""

        def _assert_no_python_network_helper(unit_texts: Mapping[str, str]) -> None:
            for name, text in sorted(unit_texts.items()):
                parsed = _parse_unit_text(text)
                for key, vals in parsed["Service"].items():
                    if not key.startswith("Exec"):
                        continue
                    for cmd in vals:
                        if "silvasonic.network_helper" in cmd:
                            raise AssertionError(
                                f"{name} {key}= must not start silvasonic.network_helper "
                                f"through Python: {cmd!r}"
                            )

        shipped = {
            p.name: p.read_text(encoding="utf-8")
            for p in sorted(_STAGE2_SYSTEMD_DIR.glob("*.service"))
        }
        assert "silvasonic-network-helper.service" in shipped
        _assert_no_python_network_helper(shipped)

        # Seeded fault check: substituting Python ExecStart in any Stage 2 unit must fail the gate.
        for bad_exec in (
            "/opt/silvasonic/current/venv/bin/python -m silvasonic.network_helper",
            "/usr/bin/python3 -m silvasonic.network_helper",
        ):
            mutated = dict(shipped)
            mutated["silvasonic-network-helper.service"] = f"[Service]\nExecStart={bad_exec}\n"
            with pytest.raises(AssertionError, match=r"silvasonic\.network_helper"):
                _assert_no_python_network_helper(mutated)

    def test_load_credential_strict_isolation(self) -> None:
        """E-4: encryption-key on controller & processor only; fleet-token on fleet-agent only."""
        enc_holders: set[str] = set()
        fleet_holders: set[str] = set()
        other_creds: dict[str, list[str]] = {}

        for unit_path in _discovered_service_units():
            unit = _parse_unit(unit_path)
            for cred in unit["Service"].get("LoadCredential", []):
                if cred == "encryption-key:/etc/silvasonic/credentials/encryption-key":
                    enc_holders.add(unit_path.name)
                elif cred == "fleet-token:/etc/silvasonic/credentials/fleet-token":
                    fleet_holders.add(unit_path.name)
                else:
                    other_creds.setdefault(unit_path.name, []).append(cred)

        assert enc_holders == {"silvasonic-controller.service", "silvasonic-processor.service"}, (
            f"encryption-key must be loaded ONLY by controller & processor, got {enc_holders}"
        )
        assert fleet_holders == {"silvasonic-fleet-agent.service"}, (
            f"fleet-token must be loaded ONLY by fleet-agent, got {fleet_holders}"
        )
        assert not other_creds, f"Unexpected LoadCredential= entries: {other_creds}"


@pytest.mark.unit
class TestPerUnitHardeningAndSlices:
    """Addendum #4 & #8: directory-enumerated per-unit hardening with named exceptions."""

    def test_exception_tables_reference_real_units_with_reasons(self) -> None:
        existing = {p.name for p in _discovered_service_units()}
        for table_name, table in (
            ("_ROOT_SERVICE_EXCEPTIONS", _ROOT_SERVICE_EXCEPTIONS),
            ("_DBUS_ACCESS_EXCEPTIONS", _DBUS_ACCESS_EXCEPTIONS),
            ("_NETWORK_EXCEPTIONS", _NETWORK_EXCEPTIONS),
            ("_MDWE_EXCEPTIONS", _MDWE_EXCEPTIONS),
            ("_PROTECT_CLOCK_EXCEPTIONS", _PROTECT_CLOCK_EXCEPTIONS),
            ("_NO_WATCHDOG_EXCEPTIONS", _NO_WATCHDOG_EXCEPTIONS),
        ):
            for unit_name, reason in table.items():
                assert unit_name in existing, f"Stale entry {unit_name!r} in {table_name}"
                assert reason.strip(), f"Empty exception reason for {unit_name!r} in {table_name}"

    def test_every_discovered_service_unit_meets_baseline_or_named_exception(self) -> None:
        for unit_path in _discovered_service_units():
            name = unit_path.name
            raw = unit_path.read_text(encoding="utf-8")
            unit = _parse_unit(unit_path)
            service = unit["Service"]

            # Universal prohibitions across every unit.
            assert "RuntimeDirectory" not in service, f"{name} must never set RuntimeDirectory="
            assert "RuntimeDirectoryMode" not in service
            assert "RuntimeDirectoryPreserve" not in service
            assert "0.0.0.0" not in raw, f"{name} must never bind 0.0.0.0"
            assert "PYTHONPYCACHEPREFIX" not in raw, f"{name} must never set PYTHONPYCACHEPREFIX"
            assert not re.search(r"(?<![A-Za-z0-9_-])silvasonic-net(?![A-Za-z0-9_-])", raw), (
                f"{name} must not use removed group silvasonic-net"
            )
            assert "/run/silvasonic/network-helper" not in raw, (
                f"{name} must not reference legacy /run/silvasonic/network-helper"
            )

            # Common baseline for all services (root and non-root).
            for key in (
                "NoNewPrivileges",
                "PrivateTmp",
                "ProtectSystem",
                "ProtectHome",
                "ProtectKernelTunables",
                "ProtectKernelModules",
                "ProtectControlGroups",
                "LockPersonality",
                "RestrictSUIDSGID",
                "RestrictRealtime",
                "RestrictNamespaces",
            ):
                expected = _NON_ROOT_BASELINE_HARDENING[key]
                assert service.get(key) == [expected], (
                    f"{name} must set {key}={expected}, got {service.get(key)!r}"
                )

            # Non-root user/group, capabilities, device policy, clock protection.
            if name in _ROOT_SERVICE_EXCEPTIONS:
                assert service.get("User") == ["root"], f"{name} is root-excepted"
                assert service.get("Group") == ["root"], f"{name} is root-excepted"
            else:
                assert service.get("User") == ["silvasonic"], f"{name} must set User=silvasonic"
                assert service.get("Group") == ["silvasonic"], f"{name} must set Group=silvasonic"
                assert service.get("CapabilityBoundingSet") == [""], (
                    f"{name} must clear CapabilityBoundingSet="
                )
                assert service.get("DevicePolicy") == ["closed"], (
                    f"{name} must set DevicePolicy=closed"
                )
                if name in _PROTECT_CLOCK_EXCEPTIONS:
                    assert service.get("ProtectClock") == ["no"]
                else:
                    assert service.get("ProtectClock") == ["yes"], (
                        f"{name} must set ProtectClock=yes"
                    )

            # D-Bus isolation.
            inaccessible = set(_tokens(unit, "Service", "InaccessiblePaths"))
            if name in _DBUS_ACCESS_EXCEPTIONS:
                assert "/run/dbus/system_bus_socket" not in inaccessible
            else:
                assert "/run/dbus/system_bus_socket" in inaccessible, (
                    f"{name} must set InaccessiblePaths=/run/dbus/system_bus_socket"
                )

            # Network isolation.
            if name not in _NETWORK_EXCEPTIONS:
                assert service.get("PrivateNetwork") == ["yes"], (
                    f"{name} must set PrivateNetwork=yes"
                )
                assert service.get("IPAddressDeny") == ["any"], f"{name} must set IPAddressDeny=any"
                assert _tokens(unit, "Service", "RestrictAddressFamilies") == ["AF_UNIX"], (
                    f"{name} must restrict address families to AF_UNIX"
                )

            # MemoryDenyWriteExecute.
            if name in _MDWE_EXCEPTIONS:
                assert service.get("MemoryDenyWriteExecute") == ["no"]
            else:
                assert service.get("MemoryDenyWriteExecute") == ["yes"], (
                    f"{name} must set MemoryDenyWriteExecute=yes"
                )

            # Watchdog requirement for notify services.
            if name not in _NO_WATCHDOG_EXCEPTIONS:
                assert service.get("WatchdogSec"), f"{name} must set WatchdogSec="

    def test_only_recorder_is_in_capture_slice(self) -> None:
        """Addendum #4 (design choice): only Recorder in capture slice; Stage 2 in system.slice."""
        capture_members: set[str] = set()
        for unit_path in _discovered_service_units():
            unit = _parse_unit(unit_path)
            slices = unit["Service"].get("Slice", [])
            if unit_path.name == "silvasonic-recorder@.service":
                assert slices == ["silvasonic-capture.slice"], (
                    f"Recorder must sit in silvasonic-capture.slice, got {slices!r}"
                )
                capture_members.add(unit_path.name)
            else:
                assert not slices or slices == ["system.slice"], (
                    f"L3: {unit_path.name} must use default system.slice rather than inheriting "
                    f"silvasonic.slice's Stage 1 transitional 1000/1000 weights, got {slices!r}"
                )
        assert capture_members == {"silvasonic-recorder@.service"}, (
            f"Only Recorder belongs in silvasonic-capture.slice, got {capture_members}"
        )


@pytest.mark.unit
class TestStationUserRenderingViaInstaller:
    """Addendum #3: verify station user/group convention against deploy/native/install.py."""

    @pytest.mark.parametrize("runtime_path", ["/run/silvasonic", "/run/user/2042/silvasonic"])
    def test_tmpfiles_renders_invented_station_user_via_install_py(self, runtime_path: str) -> None:
        """Addendum #3 & D1: added tmpfiles entries render harmlessly on Stage 1 stations."""
        install_mod = _load_module_by_path("silvasonic_install_s2_3", _INSTALL_PY)
        env = install_mod.StationEnv(
            data_root="/var/lib/silvasonic",
            runtime_path=runtime_path,
        )
        owner = install_mod.OwnerInfo(
            uid=2042,
            gid=2042,
            user="station_alpha",
            group="station_alpha_grp",
        )
        raw_tmpfiles = _TMPFILES_CONF.read_text(encoding="utf-8")
        rendered = install_mod._render_tmpfiles(raw_tmpfiles, env, owner).decode("utf-8")

        orig_entries = [
            line.split()
            for line in raw_tmpfiles.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        rendered_entries = [
            line.split()
            for line in rendered.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        assert len(rendered_entries) == len(orig_entries) >= 8

        # D1: Stage 1's two existing lines remain lines 0 and 1 with identical semantics.
        assert rendered_entries[0] == ["d", runtime_path, "0755", owner.user, owner.group, "-"]
        assert rendered_entries[1] == [
            "d",
            "/run/silvasonic-network-helper",
            "0750",
            "root",
            owner.group,
            "-",
        ]

        # Every added runtime singleton line sits under runtime_path; every persistent data-root
        # line sits under env.data_root with create-only ':' mode/owner/group (ADR-0056 §2.6).
        for orig, out in zip(orig_entries[2:], rendered_entries[2:], strict=True):
            assert out[0] == "d", f"Added tmpfiles line must be create-only 'd', got {out}"
            if orig[1].startswith("/run/"):
                assert out[1].startswith(f"{runtime_path}/"), (
                    f"Added runtime tmpfiles path must live under {runtime_path}/: "
                    f"{orig[1]} -> {out[1]}"
                )
                assert out[2] == "0755"
                assert out[3] == owner.user
                assert out[4] == owner.group
                assert out[5] == "-"
            else:
                assert out[1] == env.data_root or out[1].startswith(f"{env.data_root}/"), (
                    f"Added data tmpfiles path must live under {env.data_root}: "
                    f"{orig[1]} -> {out[1]}"
                )
                if orig[1].endswith("/network-helper"):
                    assert out[2:] == [":0700", ":root", ":root", "-"]
                else:
                    assert out[2:] == [":0755", f":{owner.user}", f":{owner.group}", "-"]

    def _render_stage2_via_installer(self, module_suffix: str) -> tuple[Any, dict[str, bytes]]:
        install_mod = _load_module_by_path(f"silvasonic_install_s2_3_{module_suffix}", _INSTALL_PY)
        env = install_mod.StationEnv(
            data_root="/var/lib/silvasonic",
            runtime_path="/run/silvasonic",
        )
        owner = install_mod.OwnerInfo(
            uid=2042,
            gid=2042,
            user="station_alpha",
            group="station_alpha_grp",
        )
        source_files: dict[str, bytes] = {}
        for directory in (_SYSTEMD_DIR, _STAGE2_SYSTEMD_DIR):
            if directory.is_dir():
                for unit_path in sorted(directory.iterdir()):
                    if unit_path.is_file():
                        source_files[f"deploy/native/systemd/{unit_path.name}"] = (
                            unit_path.read_bytes()
                        )
        source_files["deploy/native/tmpfiles/silvasonic.conf"] = _TMPFILES_CONF.read_bytes()
        desired = install_mod._desired_host_files_from_mapping(source_files, env, owner)
        return owner, desired

    def test_addendum3_installer_preserves_root_paths_and_unit_names(self) -> None:
        """L2 / Addendum #3: rendering via install.py never alters root, paths, or unit names."""
        _owner, desired = self._render_stage2_via_installer("invariants")

        for unit_name in sorted(_EXPECTED_STAGE2_UNITS):
            host_rel = f"etc/systemd/system/{unit_name}"
            assert host_rel in desired
            rendered_text = desired[host_rel].decode("utf-8")
            raw_source = (_STAGE2_SYSTEMD_DIR / unit_name).read_text(encoding="utf-8")

            for prefix in (
                "/var/lib/silvasonic",
                "/run/silvasonic",
                "/opt/silvasonic",
                "/etc/silvasonic",
            ):
                if prefix in raw_source:
                    assert prefix in rendered_text, (
                        f"{unit_name}: system path {prefix!r} was altered by install.py"
                    )
            for referenced in re.findall(
                r"silvasonic-[a-z0-9@-]+\.(?:service|target|slice)", raw_source
            ):
                assert referenced in rendered_text, (
                    f"{unit_name}: referenced unit name {referenced!r} was altered by install.py"
                )

            if unit_name in _ROOT_SERVICE_EXCEPTIONS:
                effective = _parse_unit_text(rendered_text)
                dropin_prefix = f"etc/systemd/system/{unit_name}.d/"
                for rel in sorted(desired):
                    if rel.startswith(dropin_prefix) and rel.endswith(".conf"):
                        parsed_dropin = _parse_unit_text(desired[rel].decode("utf-8"))
                        for section, directives in parsed_dropin.items():
                            for key, values in directives.items():
                                effective[section][key].extend(values)
                assert effective["Service"]["User"][-1] == "root", (
                    f"{unit_name}: User=root must stay root"
                )
                assert effective["Service"]["Group"][-1] == "root", (
                    f"{unit_name}: Group=root must stay root"
                )

    def test_addendum3_installer_substitutes_every_stage2_unit_user_and_group_position(
        self,
    ) -> None:
        """Addendum #3: rendering every Stage 2 unit via install.py substitutes user/group."""
        owner, desired = self._render_stage2_via_installer("units")

        unchanged: list[str] = []
        for unit_name in sorted(_STAGE2_USER_AND_PATH_SERVICES):
            host_rel = f"etc/systemd/system/{unit_name}"
            assert host_rel in desired
            rendered_text = desired[host_rel].decode("utf-8")
            dropin_prefix = f"etc/systemd/system/{unit_name}.d/"
            dropin_texts = [
                desired[rel].decode("utf-8")
                for rel in sorted(desired)
                if rel.startswith(dropin_prefix) and rel.endswith(".conf")
            ]

            effective = _parse_unit_text(rendered_text)
            for dtext in dropin_texts:
                parsed_dropin = _parse_unit_text(dtext)
                for section, directives in parsed_dropin.items():
                    for key, values in directives.items():
                        effective[section][key].extend(values)

            svc = effective["Service"]
            if unit_name in _ROOT_SERVICE_EXCEPTIONS:
                eff_env = _service_env(effective)
                if eff_env.get("SILVASONIC_NETWORK_HELPER_SOCKET_GROUP") != owner.group:
                    unchanged.append(
                        f"{host_rel}: SILVASONIC_NETWORK_HELPER_SOCKET_GROUP="
                        f"{eff_env.get('SILVASONIC_NETWORK_HELPER_SOCKET_GROUP')}"
                    )
                if eff_env.get("SILVASONIC_NETWORK_HELPER_ALLOWED_USERS") != owner.user:
                    unchanged.append(
                        f"{host_rel}: SILVASONIC_NETWORK_HELPER_ALLOWED_USERS="
                        f"{eff_env.get('SILVASONIC_NETWORK_HELPER_ALLOWED_USERS')}"
                    )
            else:
                if svc["User"][-1] != owner.user:
                    unchanged.append(f"{host_rel}: User={svc['User'][-1]}")
                if svc["Group"][-1] != owner.group:
                    unchanged.append(f"{host_rel}: Group={svc['Group'][-1]}")

        assert not unchanged, "Stage 2 user/group positions not substituted:\n" + "\n".join(
            unchanged
        )

    def test_stage1_installer_ignores_stage2_and_matches_base_unit_set(self) -> None:
        """D1: Stage 1 build_release + install.py writes only Recorder/slices, zero stage2/."""
        install_mod = _load_module_by_path("silvasonic_install_s2_3_d1", _INSTALL_PY)
        build_mod = _load_module_by_path("silvasonic_build_release_s2_3_d1", _BUILD_RELEASE_PY)
        env = install_mod.StationEnv(
            data_root="/var/lib/silvasonic",
            runtime_path="/run/silvasonic",
        )
        owner = install_mod.OwnerInfo(
            uid=2042,
            gid=2042,
            user="station_alpha",
            group="station_alpha_grp",
        )
        collected = build_mod._collect_native_files(_ROOT)
        collected_map = {rel: path.read_bytes() for rel, path in collected}

        desired_from_mapping = install_mod._desired_host_files_from_mapping(
            collected_map, env, owner
        )
        desired_from_dir = install_mod._desired_host_files(_ROOT, env, owner)
        assert desired_from_mapping == desired_from_dir

        assert not any("stage2" in rel for rel in desired_from_mapping), (
            f"D1: install.py must not write any stage2/ file to /etc: "
            f"{sorted(desired_from_mapping)}"
        )
        helper_host_path = "etc/systemd/system/silvasonic-network-helper.service"
        assert helper_host_path not in desired_from_mapping, (
            f"D1: Stage 1 install.py must not claim {helper_host_path}"
        )

        systemd_targets = {
            rel for rel in desired_from_mapping if rel.startswith("etc/systemd/system/")
        }
        expected_base_systemd = {
            "etc/systemd/system/silvasonic-capture.slice",
            "etc/systemd/system/silvasonic-recorder@.service",
            "etc/systemd/system/silvasonic-recorder@.service.d/10-silvasonic-station.conf",
            "etc/systemd/system/silvasonic.slice",
        }
        assert systemd_targets == expected_base_systemd, (
            f"D1: Stage 1 managed unit set drifted from base: "
            f"got={sorted(systemd_targets)} vs expected={sorted(expected_base_systemd)}"
        )

    def test_stage1_rollback_does_not_delete_prototype_helper_unit(self, tmp_path: Path) -> None:
        """D1: rolling back from HEAD release to Stage 1 base leaves prototype helper untouched."""
        install_mod = _load_module_by_path("silvasonic_install_s2_3_d1_rb", _INSTALL_PY)
        build_mod = _load_module_by_path("silvasonic_build_release_s2_3_d1_rb", _BUILD_RELEASE_PY)
        env = install_mod.StationEnv(
            data_root="/var/lib/silvasonic",
            runtime_path="/run/silvasonic",
        )
        owner = install_mod.OwnerInfo(
            uid=2042,
            gid=2042,
            user="station_alpha",
            group="station_alpha_grp",
        )
        head_files = {
            rel: path.read_bytes() for rel, path in build_mod._collect_native_files(_ROOT)
        }
        stage1_base_files = {
            rel: data
            for rel, data in head_files.items()
            if not rel.startswith("deploy/native/stage2/")
            and not (
                rel.startswith("deploy/native/systemd/")
                and Path(rel).name in _EXPECTED_STAGE2_UNITS
            )
        }

        head_desired = install_mod._desired_host_files_from_mapping(head_files, env, owner)
        root = tmp_path / "root"
        for rel, content in head_desired.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

        # Simulate the prototype playbook's own network-helper unit already present on disk.
        helper_target = root / "etc/systemd/system/silvasonic-network-helper.service"
        helper_target.parent.mkdir(parents=True, exist_ok=True)
        helper_target.write_bytes(_PROTOTYPE_HELPER_UNIT.read_bytes())

        (root / "var/lib/silvasonic/recorder").mkdir(parents=True)
        state = root / "opt/silvasonic/managed-host-files.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(
            json.dumps(
                {"release": "head", "files": sorted(head_desired), "reloads_pending": False}
            ),
            encoding="utf-8",
        )

        actions: list[str] = []
        install_mod.apply_host_files(
            root,
            env,
            owner,
            dry_run=True,
            actions=actions,
            release_id_override="base",
            source_files=stage1_base_files,
        )
        assert f"remove {helper_target}" not in actions, (
            f"D1: rollback to Stage 1 base release must not delete prototype helper unit: {actions}"
        )
        assert helper_target.read_bytes() == _PROTOTYPE_HELPER_UNIT.read_bytes()


@pytest.mark.unit
class TestNativeMemoryBudgetAndQos:
    """R2: ADR-0020 4 GB Pi 5 native memory budget (2720 MiB <= 2720 MiB) and OOM hierarchy."""

    def test_four_gb_memory_budget_sum_fits_adr_0020_cap(self) -> None:
        caddy_max = _mib(_parse_unit(_CADDY_DROPIN)["Service"]["MemoryMax"][-1])
        controller_max = _mib(
            _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-controller.service")["Service"][
                "MemoryMax"
            ][-1]
        )
        processor_max = _mib(
            _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-processor.service")["Service"][
                "MemoryMax"
            ][-1]
        )
        api_max = _mib(
            _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-api.service")["Service"]["MemoryMax"][-1]
        )
        fleet_max = _mib(
            _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-fleet-agent.service")["Service"][
                "MemoryMax"
            ][-1]
        )
        helper_max = _mib(
            _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-network-helper.service")["Service"][
                "MemoryMax"
            ][-1]
        )
        recorder_max = _mib(
            _parse_unit(_SYSTEMD_DIR / "silvasonic-recorder@.service")["Service"]["MemoryMax"][-1]
        )
        birdnet_max = _mib(
            _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-birdnet.service")["Service"]["MemoryMax"][
                -1
            ]
        )
        bats_max = _mib(
            _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-bats.service")["Service"]["MemoryMax"][-1]
        )

        breakdown = {
            "caddy": caddy_max,
            "controller": controller_max,
            "processor": processor_max,
            "api": api_max,
            "fleet-agent": fleet_max,
            "network-helper": helper_max,
            "2x-recorder": _RECORDERS_ON_DEFAULT_STATION * recorder_max,
            "birdnet": birdnet_max,
            "bats": bats_max,
        }
        assert breakdown == {
            "caddy": 64,
            "controller": 160,
            "processor": 288,
            "api": 256,
            "fleet-agent": 128,
            "network-helper": 32,
            "2x-recorder": 512,
            "birdnet": 768,
            "bats": 512,
        }
        total = sum(breakdown.values())
        assert total == _EXPECTED_FOUR_GB_SUM_MIB, (
            f"Expected {_EXPECTED_FOUR_GB_SUM_MIB} MiB steady-state sum, "
            f"got {total} MiB: {breakdown}"
        )
        assert total <= _FOUR_GB_BUDGET_CAP_MIB, (
            f"4 GB steady-state sum {total} MiB exceeds ADR-0020 cap {_FOUR_GB_BUDGET_CAP_MIB} MiB"
        )

    def test_every_unit_sets_memory_high_below_memory_max_and_expected_qos(self) -> None:
        expected_limits: dict[str, tuple[int, int, str | None, str | None, str, int, int]] = {
            # name: (MemHigh, MemMax, CPUWeight, CPUQuota, IOWeight, OOM, Nice)
            "caddy.service.d/silvasonic.conf": (48, 64, "50", "50%", "50", 300, 0),
            "silvasonic-memory-class.service": (32, 64, None, "50%", "100", 300, 0),
            "silvasonic-database-recover.service": (192, 256, None, "50%", "100", 300, 0),
            "silvasonic-database-migrate.service": (192, 256, None, "50%", "100", 300, 0),
            "silvasonic-controller.service": (128, 160, "100", "100%", "100", 300, 0),
            "silvasonic-processor.service": (240, 288, "80", "100%", "80", 300, 5),
            "silvasonic-api.service": (192, 256, "100", "50%", "100", 300, 0),
            "silvasonic-birdnet.service": (640, 768, "50", "100%", "50", 500, 10),
            "silvasonic-bats.service": (448, 512, "50", "100%", "50", 500, 10),
            "silvasonic-fleet-agent.service": (96, 128, "20", "10%", "50", 300, 10),
            "silvasonic-network-helper.service": (24, 32, "20", "25%", "50", 900, 10),
            "silvasonic-recorder@.service": (192, 256, "1000", None, "1000", -999, -10),
        }
        for label, (high, max_, cpu_w, cpu_q, io_w, oom, nice) in expected_limits.items():
            if label.startswith("caddy."):
                path = _CADDY_DROPIN
            elif label == "silvasonic-recorder@.service":
                path = _SYSTEMD_DIR / label
            else:
                path = _STAGE2_SYSTEMD_DIR / label
            service = _parse_unit(path)["Service"]
            actual_high = _mib(service["MemoryHigh"][-1])
            actual_max = _mib(service["MemoryMax"][-1])
            assert actual_high < actual_max, f"{label}: MemoryHigh must be < MemoryMax"
            assert actual_high == high, f"{label}: MemoryHigh={actual_high}M != {high}M"
            assert actual_max == max_, f"{label}: MemoryMax={actual_max}M != {max_}M"
            if cpu_w is not None:
                assert service.get("CPUWeight") == [cpu_w], f"{label}: CPUWeight mismatch"
            if cpu_q is not None:
                assert service.get("CPUQuota") == [cpu_q], f"{label}: CPUQuota mismatch"
            assert service.get("IOWeight") == [io_w], f"{label}: IOWeight mismatch"
            assert int(service["OOMScoreAdjust"][-1]) == oom, f"{label}: OOMScoreAdjust mismatch"
            assert int(service["Nice"][-1]) == nice, f"{label}: Nice mismatch"

    def test_oom_priority_hierarchy(self) -> None:
        def _oom(path: Path) -> int:
            return int(_parse_unit(path)["Service"]["OOMScoreAdjust"][-1])

        recorder = _oom(_SYSTEMD_DIR / "silvasonic-recorder@.service")
        infra = {
            "caddy": _oom(_CADDY_DROPIN),
            "memory-class": _oom(_STAGE2_SYSTEMD_DIR / "silvasonic-memory-class.service"),
            "database-recover": _oom(_STAGE2_SYSTEMD_DIR / "silvasonic-database-recover.service"),
            "database-migrate": _oom(_STAGE2_SYSTEMD_DIR / "silvasonic-database-migrate.service"),
            "controller": _oom(_STAGE2_SYSTEMD_DIR / "silvasonic-controller.service"),
            "processor": _oom(_STAGE2_SYSTEMD_DIR / "silvasonic-processor.service"),
            "api": _oom(_STAGE2_SYSTEMD_DIR / "silvasonic-api.service"),
            "fleet-agent": _oom(_STAGE2_SYSTEMD_DIR / "silvasonic-fleet-agent.service"),
        }
        workers = {
            "birdnet": _oom(_STAGE2_SYSTEMD_DIR / "silvasonic-birdnet.service"),
            "bats": _oom(_STAGE2_SYSTEMD_DIR / "silvasonic-bats.service"),
        }
        helper = _oom(_STAGE2_SYSTEMD_DIR / "silvasonic-network-helper.service")

        assert recorder == -999
        assert set(infra.values()) == {300}
        assert set(workers.values()) == {500}
        assert helper == 900
        assert recorder < min(infra.values()) < min(workers.values()) < helper

    def test_unit_memory_tables_in_readme_and_adr_0042_match_unit_files(self) -> None:
        """Review 1 M2/L2: unit MemoryHigh/MemoryMax tables and 4 GB sum match unit files."""
        unit_limits: dict[str, tuple[int, int]] = {}
        unit_paths = (
            *_STAGE2_SYSTEMD_DIR.glob("*.service"),
            _SYSTEMD_DIR / "silvasonic-recorder@.service",
            _CADDY_DROPIN,
        )
        for path in unit_paths:
            service = _parse_unit(path)["Service"]
            key = "caddy.service" if path == _CADDY_DROPIN else path.name
            unit_limits[key] = (
                _mib(service["MemoryHigh"][-1]),
                _mib(service["MemoryMax"][-1]),
            )

        # 1. deploy/native/README.md Stage 2 File Inventory table + 4 GB budget line.
        native_readme = (_NATIVE_DIR / "README.md").read_text(encoding="utf-8")
        readme_checked: set[str] = set()
        for line in native_readme.splitlines():
            if not line.startswith("|"):
                continue
            cols = [c.strip() for c in line.strip("|").split("|")]
            if len(cols) < 2:
                continue
            first = cols[0].strip("`")
            if first == "stage2/caddy/caddy.service.d/silvasonic.conf":
                unit_key = "caddy.service"
            elif first.startswith("stage2/systemd/") and first.endswith(".service"):
                unit_key = Path(first).name
            else:
                continue
            if unit_key == "silvasonic-memory-class.service":
                continue
            match = re.search(r"`(\d+)M/(\d+)M`", cols[1])
            assert match is not None, f"deploy/native/README.md row for {unit_key} lacks NNM/NNM"
            found = (int(match.group(1)), int(match.group(2)))
            assert found == unit_limits[unit_key], (
                f"deploy/native/README.md row for {unit_key} has {found}, "
                f"unit file has {unit_limits[unit_key]}"
            )
            readme_checked.add(unit_key)
        assert "silvasonic-network-helper.service" in readme_checked
        assert "caddy.service" in readme_checked

        budget_match = re.search(
            r"4 GB Pi 5 budget[^\n]*?`(\d+)\s*/\s*(\d+)\s*MiB`",
            native_readme,
        )
        assert budget_match is not None, "deploy/native/README.md missing 4 GB Pi 5 budget sum"
        assert int(budget_match.group(1)) == _EXPECTED_FOUR_GB_SUM_MIB
        assert int(budget_match.group(2)) == _FOUR_GB_BUDGET_CAP_MIB

        # 2. ADR-0042 §2.10 Unit Layout Table + steady-state sum line.
        adr_text = _ADR_0042.read_text(encoding="utf-8")
        section_start = adr_text.index("### 2.10 Unit Layout Table")
        section_end = adr_text.index("### 2.11 ", section_start)
        section = adr_text[section_start:section_end]
        adr_checked: set[str] = set()
        for line in section.splitlines():
            if not line.startswith("|"):
                continue
            cols = [c.strip() for c in line.strip("|").split("|")]
            if len(cols) < 6:
                continue
            unit_match = re.search(r"`([^`]+)`", cols[0])
            if unit_match is None:
                continue
            raw_unit = unit_match.group(1)
            if raw_unit == "silvasonic-recorder@<instance-id>.service":
                unit_key = "silvasonic-recorder@.service"
            elif raw_unit in unit_limits:
                unit_key = raw_unit
            else:
                continue
            lim_match = re.search(r"`(\d+)M`\s*/\s*`(\d+)M`", cols[5])
            assert lim_match is not None, f"ADR-0042 §2.10 row for {unit_key} lacks `NNM` / `NNM`"
            found = (int(lim_match.group(1)), int(lim_match.group(2)))
            assert found == unit_limits[unit_key], (
                f"ADR-0042 §2.10 row for {unit_key} has {found}, "
                f"unit file has {unit_limits[unit_key]}"
            )
            adr_checked.add(unit_key)
        assert adr_checked == set(unit_limits), (
            f"ADR-0042 §2.10 table mismatch: missing {set(unit_limits) - adr_checked}"
        )

        sum_match = re.search(r"=\s*(\d+)\s*MiB\s*≤\s*(\d+)\s*MiB", section)
        assert sum_match is not None, "ADR-0042 §2.10 missing 4 GB steady-state sum"
        assert int(sum_match.group(1)) == _EXPECTED_FOUR_GB_SUM_MIB
        assert int(sum_match.group(2)) == _FOUR_GB_BUDGET_CAP_MIB


@pytest.mark.unit
class TestSystemdAnalyzeVerify:
    """R2: Offline ``systemd-analyze verify`` against all native units and drop-ins."""

    def test_all_units_and_dropins_pass_systemd_analyze_verify(self, tmp_path: Path) -> None:
        systemd_analyze = shutil.which("systemd-analyze")
        if systemd_analyze is None:
            pytest.skip("systemd-analyze not installed")

        root = tmp_path / "sysroot"
        unit_dir = root / "etc" / "systemd" / "system"
        unit_dir.mkdir(parents=True)

        # Stub release and host executables, env files, credentials, and directories under --root.
        for exe_rel in (
            "opt/silvasonic/current/venv/bin/python",
            "opt/silvasonic/current/bin/silvasonic-recorder",
            "opt/silvasonic/current/bin/silvasonic-network-helper",
            "usr/bin/systemctl",
        ):
            exe = root / exe_rel
            exe.parent.mkdir(parents=True, exist_ok=True)
            exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            exe.chmod(0o755)

        for env_rel in (
            "etc/silvasonic/station.env",
            "etc/silvasonic/fleet.env",
            "etc/silvasonic/gateway.env",
            "etc/silvasonic/credentials/encryption-key",
            "etc/silvasonic/credentials/fleet-token",
            "opt/silvasonic/current/release.env",
        ):
            env_file = root / env_rel
            env_file.parent.mkdir(parents=True, exist_ok=True)
            env_file.write_text("", encoding="utf-8")

        # Stub Debian host units referenced in After=/Wants=/WantedBy=.
        for stub in (
            "multi-user.target",
            "local-fs.target",
            "sound.target",
            "slices.target",
            "network-online.target",
            "systemd-tmpfiles-setup.service",
            "NetworkManager.service",
            "dbus.service",
        ):
            stub_path = unit_dir / stub
            stub_path.write_text(
                f"[Unit]\nDescription=Stub {stub}\nDefaultDependencies=no\n",
                encoding="utf-8",
            )
            stub_path.chmod(0o644)

        # Stub Debian packaged caddy.service + our real silvasonic.conf drop-in.
        caddy_bin = root / "usr" / "bin" / "caddy"
        caddy_bin.parent.mkdir(parents=True, exist_ok=True)
        caddy_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        caddy_bin.chmod(0o755)
        caddy_unit = unit_dir / "caddy.service"
        caddy_unit.write_text(
            "[Unit]\nDescription=Stub Caddy\n"
            "[Service]\nType=notify\nUser=caddy\nGroup=caddy\n"
            "ProtectSystem=full\n"
            "AmbientCapabilities=CAP_NET_ADMIN CAP_NET_BIND_SERVICE\n"
            "ExecStart=/usr/bin/caddy run --environ --config /etc/caddy/Caddyfile\n"
            "ExecReload=/usr/bin/caddy reload --config /etc/caddy/Caddyfile --force\n"
            "[Install]\nWantedBy=multi-user.target\n",
            encoding="utf-8",
        )
        caddy_unit.chmod(0o644)
        caddy_dropin_dir = unit_dir / "caddy.service.d"
        caddy_dropin_dir.mkdir(parents=True)
        caddy_dropin_dst = caddy_dropin_dir / "silvasonic.conf"
        shutil.copy2(_CADDY_DROPIN, caddy_dropin_dst)
        caddy_dropin_dst.chmod(0o644)

        # Copy all real Stage 1 and Stage 2 units into the synthetic sysroot.
        verify_targets: list[str] = []
        for directory in (_SYSTEMD_DIR, _STAGE2_SYSTEMD_DIR):
            for src in sorted(directory.iterdir()):
                if not src.is_file():
                    continue
                dst = unit_dir / src.name
                shutil.copy2(src, dst)
                dst.chmod(0o644)
                if src.name.endswith("@.service"):
                    verify_targets.append(
                        f"/etc/systemd/system/"
                        f"{src.name.replace('@.service', '@test_instance.service')}"
                    )
                else:
                    verify_targets.append(f"/etc/systemd/system/{src.name}")
        verify_targets.append("/etc/systemd/system/caddy.service")

        proc = subprocess.run(
            [
                systemd_analyze,
                f"--root={root}",
                "verify",
                "--recursive-errors=no",
                *verify_targets,
            ],
            env={**os.environ, "TMPDIR": str(tmp_path)},
            capture_output=True,
            text=True,
            check=False,
        )
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
        # systemd-analyze hardcodes /tmp/systemd-analyze-XXXXXX in analyze-verify.c regardless
        # of TMPDIR/XDG_RUNTIME_DIR; skip ONLY on that exact read-only-/tmp sandbox init failure
        # (matching tests/unit/test_deploy_network_helper.py) and never mask unit verify errors.
        if (
            proc.returncode != 0
            and "Failed to setup working directory: Read-only file system" in combined
        ):
            pytest.skip(f"systemd-analyze cannot initialize in read-only-/tmp sandbox: {combined}")
        assert proc.returncode == 0, f"systemd-analyze verify failed:\n{combined}"
        warnings = _unexpected_systemd_verify_warnings(combined)
        assert not warnings, (
            "L1: systemd-analyze verify emitted warnings about our units:\n" + "\n".join(warnings)
        )

    def test_verify_warning_filter_catches_unit_warnings_and_filters_only_named_external_units(
        self,
    ) -> None:
        """L1: warning check catches parse/unknown/ignoring lines and never filters wholesale."""
        bad_key_line = (
            "silvasonic-api.service:12: Unknown key name 'BadKey' in section 'Service', ignoring."
        )
        sample = "\n".join(
            [
                "Unit NetworkManager.service not found.",
                bad_key_line,
                "silvasonic-api.service:14: Failed to parse memory value 'nope', ignoring.",
                "caddy.service.d/silvasonic.conf:9: Invalid setting, ignoring: Invalid argument",
                "Unit silvasonic-database-migrate.service not found.",
                "Unit unstubbed-mystery.service not found.",
            ]
        )
        warnings = _unexpected_systemd_verify_warnings(sample)
        assert warnings == [
            bad_key_line,
            "silvasonic-api.service:14: Failed to parse memory value 'nope', ignoring.",
            "caddy.service.d/silvasonic.conf:9: Invalid setting, ignoring: Invalid argument",
            "Unit silvasonic-database-migrate.service not found.",
            "Unit unstubbed-mystery.service not found.",
        ]


@pytest.mark.unit
class TestNativeCaddyfileAndDropin:
    """R3 & Addendum #7: Native Caddyfile (plain HTTP now, HTTPS later) and systemd drop-in."""

    def test_caddyfile_structure_logging_and_https_readiness(self) -> None:
        assert _CADDYFILE.is_file(), f"Missing native Caddyfile: {_CADDYFILE}"
        raw = _CADDYFILE.read_text(encoding="utf-8")
        active = _strip_caddy_comments(raw)
        active_text = "\n".join(active)

        # S3-3: No output file, no /var/log/caddy, no legacy dev proxies, no 0.0.0.0.
        assert "output file" not in raw
        assert "/var/log/caddy" not in raw
        assert "output stderr" in active_text
        for forbidden in ("/docs", "host.containers.internal", "api:8000", "0.0.0.0"):
            assert forbidden not in raw, f"Forbidden token {forbidden!r} in native Caddyfile"
        # The Station API is the only service behind the Gateway.
        assert re.findall(r"^\s*reverse_proxy\s+(.+?)\s*\{?$", raw, re.M) == ["127.0.0.1:8000"]

        # Addendum #7 property 1: no absolute http:// URL anywhere in redirects, headers, or file.
        assert "http://" not in raw, (
            "Native Caddyfile must not assume plain http:// in any redirect, header, or directive"
        )

        # Addendum #7: automatic HTTPS off in global options block; single listen address/port.
        blocks = _caddy_top_level_blocks(active)
        global_blocks = [body for header, body in blocks if not header]
        site_blocks = [(header, body) for header, body in blocks if header]
        assert len(global_blocks) == 1, "Expected one global options block"
        assert "auto_https off" in global_blocks[0], "Global block must set auto_https off"
        assert not any(
            line.startswith(("http_port ", "https_port ")) for line in global_blocks[0]
        ), "Listen port must come from one place (the site block), not global http_port"

        # Addendum #7 property 2: listen address and port come from one place.
        assert len(site_blocks) == 1, f"Expected exactly one site block, found {len(site_blocks)}"
        site_header, site_lines = site_blocks[0]
        assert site_header == "{$SILVASONIC_GATEWAY_ADDRESS::80}", (
            f"Single site address should default to :80 via env var, got {site_header!r}"
        )
        assert not any(line.startswith("bind ") for line in site_lines), (
            "Listen address must come from the single site address, not a separate bind directive"
        )

        # S3-3: basic_auth from SILVASONIC_GATEWAY_USER & SILVASONIC_GATEWAY_PASSWORD_HASH.
        assert any(
            "SILVASONIC_GATEWAY_USER" in line and "SILVASONIC_GATEWAY_PASSWORD_HASH" in line
            for line in site_lines
        )
        assert any(line.startswith("basic_auth ") for line in site_lines)

        # S3-3 & Addendum #7: /api/* reverse_proxy forwards scheme and host+port to 127.0.0.1:8000.
        assert "handle /api/* {" in site_lines
        assert any(line.startswith("reverse_proxy 127.0.0.1:8000") for line in site_lines)
        assert "header_up X-Forwarded-Proto {scheme}" in site_lines
        assert "header_up X-Forwarded-Host {host}" not in site_lines, (
            "M1: Caddy's {host} placeholder strips the port and causes 403 csrf_rejected on "
            "non-default ports; use {hostport}"
        )
        assert "header_up X-Forwarded-Host {hostport}" in site_lines

        # S3-3: static web root at /opt/silvasonic/current/web.
        assert "root * /opt/silvasonic/current/web" in site_lines

    def test_caddyfile_and_dropin_isolate_admin_api_off_loopback_tcp(self) -> None:
        """M1: Caddy must not expose its default localhost:2019 TCP admin API to local units."""
        active = _strip_caddy_comments(_CADDYFILE.read_text(encoding="utf-8"))
        blocks = _caddy_top_level_blocks(active)
        global_blocks = [body for header, body in blocks if not header]
        assert len(global_blocks) == 1
        admin_lines = [line for line in global_blocks[0] if line.startswith("admin ")]
        assert len(admin_lines) == 1, (
            "M1: Caddyfile global block must set `admin` explicitly so Caddy does not bind "
            f"its default loopback TCP admin API on localhost:2019: {global_blocks[0]!r}"
        )
        admin_target = admin_lines[0].split(None, 1)[1].strip()
        assert admin_target == "unix//run/caddy/admin.sock", (
            f"M1: expected Unix-socket admin endpoint unix//run/caddy/admin.sock, "
            f"got {admin_target!r}"
        )

        dropin = _parse_unit(_CADDY_DROPIN)
        service = dropin["Service"]
        assert service.get("RuntimeDirectory") == ["caddy"], (
            "M1: caddy drop-in must create RuntimeDirectory=caddy for /run/caddy/admin.sock"
        )
        assert service.get("RuntimeDirectoryMode") == ["0700"], (
            "M1: caddy drop-in must set RuntimeDirectoryMode=0700 so only caddy/root can reach "
            "the admin socket"
        )

    @pytest.mark.parametrize(
        ("scheme", "hostname", "port"),
        [
            ("http", "station.local", None),
            ("https", "station.local", None),
            ("http", "station.local", 8080),
            ("https", "station.local", 8443),
        ],
    )
    def test_caddyfile_forwarded_headers_satisfy_api_origin_check(
        self,
        scheme: str,
        hostname: str,
        port: int | None,
    ) -> None:
        """M1 & L5: evaluate Caddyfile header_up directives against API CSRF origin check."""
        active = _strip_caddy_comments(_CADDYFILE.read_text(encoding="utf-8"))
        blocks = _caddy_top_level_blocks(active)
        site_lines = next(body for header, body in blocks if header)

        header_up: dict[str, str] = {}
        in_api_proxy = False
        for line in site_lines:
            if line.startswith("reverse_proxy 127.0.0.1:8000"):
                in_api_proxy = True
                continue
            if in_api_proxy:
                if line == "}":
                    break
                parts = line.split(None, 2)
                if len(parts) == 3 and parts[0] == "header_up":
                    header_up[parts[1].lower()] = parts[2]

        assert "x-forwarded-proto" in header_up, "Caddyfile missing header_up X-Forwarded-Proto"
        assert "x-forwarded-host" in header_up, "Caddyfile missing header_up X-Forwarded-Host"

        host_header = f"{hostname}:{port}" if port is not None else hostname
        # Caddy v2 placeholder semantics: {host}/{http.request.host} strips port;
        # {hostport}/{http.request.hostport} preserves host[:port].
        placeholders = {
            "{scheme}": scheme,
            "{http.request.scheme}": scheme,
            "{host}": hostname,
            "{http.request.host}": hostname,
            "{hostport}": host_header,
            "{http.request.hostport}": host_header,
        }

        def _eval_caddy_expr(expr: str) -> str:
            if expr.startswith("{") and expr.endswith("}"):
                assert expr in placeholders, f"Unhandled Caddy placeholder in Caddyfile: {expr!r}"
                return placeholders[expr]
            return expr

        forwarded_proto = _eval_caddy_expr(header_up["x-forwarded-proto"])
        forwarded_host = _eval_caddy_expr(header_up["x-forwarded-host"])

        origin = f"{scheme}://{host_header}"
        api_env = _service_env(_parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-api.service"))
        trusted = parse_trusted_proxies(api_env["SILVASONIC_API_TRUSTED_PROXIES"])
        app = SimpleNamespace(
            state=SimpleNamespace(settings=SimpleNamespace(trusted_proxy_networks=trusted))
        )
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/auth/login",
            "headers": [
                (b"host", host_header.encode("ascii")),
                (b"origin", origin.encode("ascii")),
                (b"x-forwarded-proto", forwarded_proto.encode("ascii")),
                (b"x-forwarded-host", forwarded_host.encode("ascii")),
            ],
            "client": ("127.0.0.1", 41000),
            "scheme": "http",
            "server": ("127.0.0.1", 8000),
            "app": app,
        }
        req = Request(scope)
        assert api_middleware._origin_matches_request(origin, req) is True, (
            f"Caddyfile header_up ({header_up}) produced X-Forwarded-Proto={forwarded_proto!r}, "
            f"X-Forwarded-Host={forwarded_host!r}, rejected for Origin={origin!r}"
        )

    def test_caddyfile_passes_caddy_validate_when_installed(self) -> None:
        caddy_bin = shutil.which("caddy")
        if caddy_bin is None:
            pytest.skip("caddy binary not installed on PATH")
        env = {
            **os.environ,
            "SILVASONIC_GATEWAY_PASSWORD_HASH": (
                "$2a$14$T0vFTVr0QOSNT4/fbg.h0.GFYp9mdKI8iyDF7IdBndoovRnhW.mVa"
            ),
        }
        proc = subprocess.run(
            [caddy_bin, "validate", "--config", str(_CADDYFILE), "--adapter", "caddyfile"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert proc.returncode == 0, f"caddy validate failed:\n{proc.stderr}\n{proc.stdout}"

    def test_caddy_systemd_dropin_directives(self) -> None:
        raw = _CADDY_DROPIN.read_text(encoding="utf-8")
        assert "/var/log/caddy" not in raw, (
            "caddy.service.d/silvasonic.conf must grant no /var/log/caddy path"
        )
        assert "/etc/silvasonic/station.env" not in raw, (
            "caddy drop-in must isolate credentials in gateway.env, not station.env"
        )
        dropin = _parse_unit(_CADDY_DROPIN)
        assert set(_tokens(dropin, "Unit", "After")) >= {
            "network-online.target",
            "silvasonic-api.service",
        }
        service = dropin["Service"]
        assert service.get("EnvironmentFile") == ["-/etc/silvasonic/gateway.env"]
        assert "Slice" not in service or service.get("Slice") == ["system.slice"], (
            "L3: caddy drop-in must stay in default system.slice rather than inheriting "
            f"silvasonic.slice's Stage 1 transitional weights, got {service.get('Slice')!r}"
        )
        assert service.get("ProtectSystem") == ["strict"]
        assert service.get("ProtectHome") == ["yes"]
        assert "/var/lib/caddy" in _tokens(dropin, "Service", "ReadWritePaths"), (
            "L1: caddy drop-in must grant ReadWritePaths=/var/lib/caddy under ProtectSystem=strict"
        )
        assert "/run/dbus/system_bus_socket" in _tokens(dropin, "Service", "InaccessiblePaths")
        assert service.get("AmbientCapabilities") == ["", "CAP_NET_BIND_SERVICE"], (
            "L1: caddy drop-in must reset AmbientCapabilities= before granting "
            "CAP_NET_BIND_SERVICE so upstream CAP_NET_ADMIN is dropped"
        )
        assert service.get("CapabilityBoundingSet") == ["", "CAP_NET_BIND_SERVICE"], (
            "L1: caddy drop-in must bound capabilities strictly to CAP_NET_BIND_SERVICE"
        )

    def test_caddy_dropin_overrides_execstart_without_environ(self) -> None:
        """L2: packaged caddy --environ would print SILVASONIC_GATEWAY_PASSWORD_HASH to journal."""
        dropin = _parse_unit(_CADDY_DROPIN)
        service = dropin["Service"]
        assert service.get("ExecStart") == [
            "",
            "/usr/bin/caddy run --config /etc/caddy/Caddyfile",
        ], (
            "L2: caddy drop-in must clear upstream ExecStart= and run without --environ so "
            "SILVASONIC_GATEWAY_PASSWORD_HASH is never printed to systemd-journald"
        )
        assert "--environ" not in " ".join(service.get("ExecStart", []))


@pytest.mark.unit
class TestTmpfilesJournaldAndReadWritePathsParity:
    """R3: tmpfiles.d coverage, ADR-0042 §2.10 ReadWritePaths parity, and journald drop-in."""

    def test_tmpfiles_preserves_stage1_lines_and_covers_all_runtime_rw_paths(self) -> None:
        raw = _TMPFILES_CONF.read_text(encoding="utf-8")
        assert "/run/silvasonic/network-helper" not in raw
        assert not re.search(r"(?<![A-Za-z0-9_-])silvasonic-net(?![A-Za-z0-9_-])", raw)

        lines = [
            line.strip()
            for line in raw.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        # Stage 1's two lines stay first (preserving existing playbook test invariants).
        assert lines[0] == "d /run/silvasonic 0755 silvasonic silvasonic -"
        assert lines[1] == "d /run/silvasonic-network-helper 0750 root silvasonic -"

        declared_dirs: dict[str, tuple[str, str, str]] = {}
        for line in lines:
            parts = line.split()
            assert len(parts) == 6 and parts[0] == "d" and parts[5] == "-"
            declared_dirs[parts[1]] = (parts[2], parts[3], parts[4])

        expected_singletons = (
            "controller",
            "processor",
            "api",
            "birdnet",
            "bats",
            "fleet-agent",
        )
        for svc in expected_singletons:
            subdir = f"/run/silvasonic/{svc}"
            assert declared_dirs.get(subdir) == ("0755", "silvasonic", "silvasonic"), (
                f"tmpfiles.d missing singleton dir {subdir}"
            )

        # Every unit's ReadWritePaths= entry under /run/ must be pre-created by tmpfiles.d.
        for unit_path in _discovered_service_units():
            unit = _parse_unit(unit_path)
            for token in _tokens(unit, "Service", "ReadWritePaths"):
                clean = token.lstrip("-")
                if clean.startswith("/run/"):
                    assert clean in declared_dirs, (
                        f"{unit_path.name} sets ReadWritePaths={clean}, "
                        f"which is not declared in {_TMPFILES_CONF.name}"
                    )

    def test_stage2_units_var_lib_read_write_paths_match_adr_0042_table(self) -> None:
        adr_rw = _adr_0042_var_lib_rw_paths()
        for unit_name in sorted(_STAGE2_USER_AND_PATH_SERVICES):
            unit = _parse_unit(_STAGE2_SYSTEMD_DIR / unit_name)
            unit_var_lib = {
                token.lstrip("-")
                for token in _tokens(unit, "Service", "ReadWritePaths")
                if token.lstrip("-").startswith("/var/lib/silvasonic")
            }
            if unit_name == "silvasonic-database-recover.service":
                # Added by ADR-0056 §2.4 with write access to the database directory only.
                assert unit_var_lib == {"/var/lib/silvasonic/database"}
                continue
            assert unit_name in adr_rw, f"{unit_name} missing from ADR-0042 §2.10 table"
            assert unit_var_lib == adr_rw[unit_name], (
                f"{unit_name} /var/lib/silvasonic ReadWritePaths mismatch: "
                f"unit={sorted(unit_var_lib)} vs ADR-0042 §2.10={sorted(adr_rw[unit_name])}"
            )

    def test_journald_dropin_directives(self) -> None:
        conf = _parse_unit(_JOURNALD_CONF)
        journal = conf["Journal"]
        assert journal.get("Storage") == ["persistent"]
        assert journal.get("SystemMaxUse") == ["500M"]
        assert journal.get("SyncIntervalSec") == ["30s"]


@pytest.mark.unit
class TestUnitAccessTable:
    """R1, R3, R4, R5: one exact 'who may reach what' table with ADR-0042 parity and seed proofs."""

    def test_access_table_invariants_adr_0042_parity_and_wifi_watchdog_exemption(self) -> None:
        # R3: every unit except API and network helper hides -/run/silvasonic-network-helper.
        helper_reachers = {"silvasonic-api.service", "silvasonic-network-helper.service"}
        for unit_name, spec in _UNIT_ACCESS_TABLE.items():
            if unit_name in helper_reachers:
                assert _HIDDEN_HELPER_SOCKET not in spec.inaccessible
                assert _NETWORK_HELPER_SOCKET_DIR not in spec.inaccessible
            else:
                assert _HIDDEN_HELPER_SOCKET in spec.inaccessible, (
                    f"R3: {unit_name} must hide {_HIDDEN_HELPER_SOCKET}"
                )

            # Every hidden Silvasonic runtime/data path in InaccessiblePaths= needs leading '-'.
            for token in spec.inaccessible:
                if token != _DBUS_SOCKET:
                    assert token.startswith("-/"), (
                        f"R3/R4: {unit_name} hidden path {token!r} must carry leading '-'"
                    )

        # R4: DB-free units hide -/var/lib/silvasonic/database; fleet-agent hides data subdirs too.
        for db_free in (
            "silvasonic-recorder@.service",
            "silvasonic-fleet-agent.service",
            "silvasonic-network-helper.service",
            "silvasonic-memory-class.service",
            "caddy.service.d/silvasonic.conf",
        ):
            assert _HIDDEN_DATABASE in _UNIT_ACCESS_TABLE[db_free].inaccessible

        assert {
            "-/var/lib/silvasonic/database",
            "-/var/lib/silvasonic/recorder",
            "-/var/lib/silvasonic/birdnet",
            "-/var/lib/silvasonic/bats",
            "-/var/lib/silvasonic/config",
        } <= _UNIT_ACCESS_TABLE["silvasonic-fleet-agent.service"].inaccessible

        # R1: every unit's full ReadWritePaths= (incl. recorder and /run) matches ADR-0042 §2.10.
        adr_rw = _adr_0042_all_rw_paths()
        for unit_name, spec in _UNIT_ACCESS_TABLE.items():
            assert unit_name in adr_rw, f"R1: {unit_name} missing from ADR-0042 §2.10 table"
            assert spec.read_write == adr_rw[unit_name], (
                f"R1: {unit_name} ReadWritePaths mismatch against ADR-0042 §2.10: "
                f"table={sorted(spec.read_write)} vs ADR-0042={sorted(adr_rw[unit_name])}"
            )

        # R3: shipped Wi-Fi watchdog runs as root for a reason (invokes nmcli over system D-Bus);
        # if it ever stops running as root, it must hide -/run/silvasonic-network-helper too.
        watchdog = _parse_unit(_WIFI_WATCHDOG_UNIT)
        if watchdog["Service"].get("User") != ["root"]:
            assert _HIDDEN_HELPER_SOCKET in _tokens(watchdog, "Service", "InaccessiblePaths")

    def test_all_shipped_units_match_access_table(self) -> None:
        _assert_unit_access_table(_shipped_access_unit_texts())

    @pytest.mark.parametrize(
        ("seed_name", "target_unit", "mutation", "expected_match"),
        [
            (
                "unlisted_unit",
                "silvasonic-extra.service",
                "add_unit",
                r"unlisted=.*silvasonic-extra",
            ),
            (
                "r1_recorder_adds_database_rw",
                "silvasonic-recorder@.service",
                "append_rw:/var/lib/silvasonic/database",
                r"silvasonic-recorder@\.service ReadWritePaths= mismatch",
            ),
            (
                "r1_birdnet_adds_controller_run_rw",
                "silvasonic-birdnet.service",
                "append_rw:/run/silvasonic/controller",
                r"silvasonic-birdnet\.service ReadWritePaths= mismatch",
            ),
            (
                "r1_api_adds_etc_rw",
                "silvasonic-api.service",
                "append_rw:/etc/silvasonic",
                r"silvasonic-api\.service ReadWritePaths= mismatch",
            ),
            (
                "r1_api_loses_rw_line",
                "silvasonic-api.service",
                "drop_rw",
                r"silvasonic-api\.service ReadWritePaths= mismatch",
            ),
            (
                "r3_bats_loses_helper_hide",
                "silvasonic-bats.service",
                "remove_token:-/run/silvasonic-network-helper",
                r"silvasonic-bats\.service InaccessiblePaths= mismatch",
            ),
            (
                "r3_caddy_loses_helper_hide",
                "caddy.service.d/silvasonic.conf",
                "remove_token:-/run/silvasonic-network-helper",
                r"caddy\.service\.d/silvasonic\.conf InaccessiblePaths= mismatch",
            ),
            (
                "r3_recorder_drops_leading_dash_on_helper",
                "silvasonic-recorder@.service",
                "replace:-/run/silvasonic-network-helper:/run/silvasonic-network-helper",
                r"silvasonic-recorder@\.service InaccessiblePaths= mismatch",
            ),
            (
                "r4_recorder_loses_database_hide",
                "silvasonic-recorder@.service",
                "remove_token:-/var/lib/silvasonic/database",
                r"silvasonic-recorder@\.service InaccessiblePaths= mismatch",
            ),
            (
                "r4_recorder_drops_leading_dash_on_database",
                "silvasonic-recorder@.service",
                "replace:-/var/lib/silvasonic/database:/var/lib/silvasonic/database",
                r"silvasonic-recorder@\.service InaccessiblePaths= mismatch",
            ),
            (
                "r4_network_helper_loses_database_hide",
                "silvasonic-network-helper.service",
                "remove_token:-/var/lib/silvasonic/database",
                r"silvasonic-network-helper\.service InaccessiblePaths= mismatch",
            ),
            (
                "r4_fleet_agent_loses_database_hide",
                "silvasonic-fleet-agent.service",
                "remove_token:-/var/lib/silvasonic/database",
                r"silvasonic-fleet-agent\.service InaccessiblePaths= mismatch",
            ),
            (
                "r4_fleet_agent_loses_recorder_hide",
                "silvasonic-fleet-agent.service",
                "remove_token:-/var/lib/silvasonic/recorder",
                r"silvasonic-fleet-agent\.service InaccessiblePaths= mismatch",
            ),
            (
                "r4_fleet_agent_loses_birdnet_hide",
                "silvasonic-fleet-agent.service",
                "remove_token:-/var/lib/silvasonic/birdnet",
                r"silvasonic-fleet-agent\.service InaccessiblePaths= mismatch",
            ),
            (
                "r4_fleet_agent_loses_bats_hide",
                "silvasonic-fleet-agent.service",
                "remove_token:-/var/lib/silvasonic/bats",
                r"silvasonic-fleet-agent\.service InaccessiblePaths= mismatch",
            ),
            (
                "r4_fleet_agent_loses_config_hide",
                "silvasonic-fleet-agent.service",
                "remove_token:-/var/lib/silvasonic/config",
                r"silvasonic-fleet-agent\.service InaccessiblePaths= mismatch",
            ),
            (
                "l1_recorder_resets_inaccessible",
                "silvasonic-recorder@.service",
                "append_service_end:InaccessiblePaths=",
                r"silvasonic-recorder@\.service InaccessiblePaths= mismatch",
            ),
            (
                "l1_fleet_agent_resets_inaccessible",
                "silvasonic-fleet-agent.service",
                "append_service_end:InaccessiblePaths=",
                r"silvasonic-fleet-agent\.service InaccessiblePaths= mismatch",
            ),
            (
                "l1_recorder_resets_read_write",
                "silvasonic-recorder@.service",
                "append_service_end:ReadWritePaths=",
                r"silvasonic-recorder@\.service ReadWritePaths= mismatch",
            ),
            (
                "l1_fleet_agent_resets_read_write",
                "silvasonic-fleet-agent.service",
                "append_service_end:ReadWritePaths=",
                r"silvasonic-fleet-agent\.service ReadWritePaths= mismatch",
            ),
            (
                "l1_recorder_adds_read_write_directories",
                "silvasonic-recorder@.service",
                "append_service_end:ReadWriteDirectories=/var/lib/silvasonic/database",
                r"silvasonic-recorder@\.service.*ReadWriteDirectories",
            ),
            (
                "l1_fleet_agent_adds_read_write_directories",
                "silvasonic-fleet-agent.service",
                "append_service_end:ReadWriteDirectories=/var/lib/silvasonic/database",
                r"silvasonic-fleet-agent\.service.*ReadWriteDirectories",
            ),
            (
                "l1_recorder_adds_state_directory",
                "silvasonic-recorder@.service",
                "append_service_end:StateDirectory=silvasonic/database",
                r"silvasonic-recorder@\.service.*StateDirectory",
            ),
            (
                "l1_fleet_agent_adds_state_directory",
                "silvasonic-fleet-agent.service",
                "append_service_end:StateDirectory=silvasonic/database",
                r"silvasonic-fleet-agent\.service.*StateDirectory",
            ),
            (
                "l1_recorder_adds_bind_paths",
                "silvasonic-recorder@.service",
                "append_service_end:BindPaths=/var/lib/silvasonic/database",
                r"silvasonic-recorder@\.service.*BindPaths",
            ),
            (
                "l1_fleet_agent_adds_bind_paths",
                "silvasonic-fleet-agent.service",
                "append_service_end:BindPaths=/var/lib/silvasonic/database",
                r"silvasonic-fleet-agent\.service.*BindPaths",
            ),
        ],
    )
    def test_access_table_catches_seeded_unit_faults(
        self,
        seed_name: str,
        target_unit: str,
        mutation: str,
        expected_match: str,
    ) -> None:
        """R5: prove each rule catches a seeded unit text (new unit, extra path, dropped line)."""
        _ = seed_name
        units = _shipped_access_unit_texts()
        # Baseline must pass before applying the seeded fault so the failure is caused by the seed.
        _assert_unit_access_table(units)

        if mutation == "add_unit":
            units[target_unit] = "[Service]\nProtectSystem=strict\n"
        elif mutation.startswith("append_rw:"):
            extra = mutation.split(":", 1)[1]
            assert "[Service]\n" in units[target_unit]
            units[target_unit] = units[target_unit].replace(
                "[Service]\n", f"[Service]\nReadWritePaths={extra}\n", 1
            )
        elif mutation.startswith("append_service_end:"):
            directive_line = mutation.split(":", 1)[1]
            text = units[target_unit]
            if "\n[Install]\n" in text:
                units[target_unit] = text.replace(
                    "\n[Install]\n", f"\n{directive_line}\n\n[Install]\n", 1
                )
            else:
                units[target_unit] = text.rstrip("\n") + f"\n{directive_line}\n"
        elif mutation == "drop_rw":
            units[target_unit] = "\n".join(
                line
                for line in units[target_unit].splitlines()
                if not line.strip().startswith("ReadWritePaths=")
            )
        elif mutation.startswith("remove_token:"):
            token = mutation.split(":", 1)[1]
            assert token in units[target_unit], f"Expected {token!r} in {target_unit}"
            units[target_unit] = units[target_unit].replace(token, "")
        elif mutation.startswith("replace:"):
            _, old, new = mutation.split(":", 2)
            assert old in units[target_unit], f"Expected {old!r} in {target_unit}"
            units[target_unit] = units[target_unit].replace(old, new, 1)
        else:
            raise AssertionError(f"Unknown mutation {mutation!r}")

        with pytest.raises(AssertionError, match=expected_match):
            _assert_unit_access_table(units)


@pytest.mark.unit
class TestAdr0056P3SysusersTmpfilesMountsAndRecorderChain:
    """ADR-0056 P3 (R1, R2, R3, R6): sysusers.d, tmpfiles.d, RequiresMountsFor, and chain."""

    def test_r1_sysusers_declares_fixed_uid_gid_450_no_login_shell(self) -> None:
        sysusers_conf = _NATIVE_DIR / "sysusers" / "silvasonic.conf"
        assert sysusers_conf.is_file(), f"Missing {sysusers_conf}"
        lines = [
            line.strip()
            for line in sysusers_conf.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        assert len(lines) == 1, f"expected single u line in {sysusers_conf}, got {lines}"
        line = lines[0]
        assert line.startswith(("u silvasonic 450 ", "u! silvasonic 450 ")), line
        assert "/var/lib/silvasonic" in line
        assert "/usr/sbin/nologin" in line

    def test_r1_tmpfiles_declares_data_root_and_all_subdirs_without_mutating_existing(
        self,
    ) -> None:
        raw = _TMPFILES_CONF.read_text(encoding="utf-8")
        entries: dict[str, tuple[str, str, str, str, str]] = {}
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            parts = stripped.split()
            assert len(parts) == 6, f"unexpected tmpfiles entry: {line!r}"
            entries[parts[1]] = (parts[0], parts[2], parts[3], parts[4], parts[5])

        expected_station_dirs = (
            "/var/lib/silvasonic",
            "/var/lib/silvasonic/recorder",
            "/var/lib/silvasonic/config",
            "/var/lib/silvasonic/config/recorder",
            "/var/lib/silvasonic/database",
            "/var/lib/silvasonic/models",
            "/var/lib/silvasonic/controller",
            "/var/lib/silvasonic/processor",
            "/var/lib/silvasonic/birdnet",
            "/var/lib/silvasonic/bats",
        )
        for path in expected_station_dirs:
            assert path in entries, f"tmpfiles.d missing data directory {path}"
            kind, mode, user, group, age = entries[path]
            assert kind == "d"
            assert mode == ":0755", f"{path} must use create-only :0755 mode, got {mode!r}"
            assert user == ":silvasonic", f"{path} must use create-only :silvasonic, got {user!r}"
            assert group == ":silvasonic", (
                f"{path} must use create-only :silvasonic group, got {group!r}"
            )
            assert age == "-"

        assert "/var/lib/silvasonic/network-helper" in entries
        assert entries["/var/lib/silvasonic/network-helper"] == (
            "d",
            ":0700",
            ":root",
            ":root",
            "-",
        )

    def test_r2_requires_mounts_for_etc_and_data_root_and_no_state_directory(self) -> None:
        etc_units = {
            "silvasonic-database-recover.service",
            "silvasonic-database-migrate.service",
            "silvasonic-controller.service",
            "silvasonic-processor.service",
            "silvasonic-api.service",
            "silvasonic-birdnet.service",
            "silvasonic-bats.service",
            "silvasonic-fleet-agent.service",
            "silvasonic-network-helper.service",
        }
        data_units = {
            "silvasonic-recorder@.service",
            "silvasonic-database-recover.service",
            "silvasonic-database-migrate.service",
            "silvasonic-controller.service",
            "silvasonic-processor.service",
            "silvasonic-api.service",
            "silvasonic-birdnet.service",
            "silvasonic-bats.service",
            "silvasonic-network-helper.service",
        }

        for unit_path in _discovered_service_units():
            name = unit_path.name
            unit = _parse_unit(unit_path)
            mounts = set(_tokens(unit, "Unit", "RequiresMountsFor"))
            if name in etc_units:
                assert "/etc/silvasonic" in mounts, (
                    f"{name} must list /etc/silvasonic in RequiresMountsFor=, got {mounts}"
                )
            else:
                assert "/etc/silvasonic" not in mounts, (
                    f"{name} must NOT list /etc/silvasonic in RequiresMountsFor= (ADR-0056 rule 3)"
                )
            if name in data_units:
                assert "/var/lib/silvasonic" in mounts, (
                    f"{name} must list /var/lib/silvasonic in RequiresMountsFor=, got {mounts}"
                )
            else:
                assert "/var/lib/silvasonic" not in mounts, (
                    f"{name} does not use data root, should not list /var/lib/silvasonic: {mounts}"
                )

        caddy_dropin = _parse_unit(_CADDY_DROPIN)
        caddy_mounts = set(_tokens(caddy_dropin, "Unit", "RequiresMountsFor"))
        assert "/etc/silvasonic" in caddy_mounts, (
            f"Caddy drop-in must list /etc/silvasonic in RequiresMountsFor=, got {caddy_mounts}"
        )
        assert "/var/lib/silvasonic" not in caddy_mounts

        # Recorder drops the leading '-' on /var/lib/silvasonic/recorder.
        recorder = _parse_unit(_SYSTEMD_DIR / "silvasonic-recorder@.service")
        rw_tokens = _tokens(recorder, "Service", "ReadWritePaths")
        assert "/var/lib/silvasonic/recorder" in rw_tokens
        assert "-/var/lib/silvasonic/recorder" not in rw_tokens

        # Network helper drops StateDirectory= and StateDirectoryMode=.
        helper = _parse_unit(_STAGE2_SYSTEMD_DIR / "silvasonic-network-helper.service")
        assert "StateDirectory" not in helper["Service"]
        assert "StateDirectoryMode" not in helper["Service"]

    def test_r3_station_env_is_optional_in_every_unit(self) -> None:
        for unit_path in _discovered_service_units():
            unit = _parse_unit(unit_path)
            env_files = unit["Service"].get("EnvironmentFile", [])
            assert "/etc/silvasonic/station.env" not in env_files, (
                f"{unit_path.name} still requires /etc/silvasonic/station.env without leading '-'"
            )
            if unit_path.name not in (
                "silvasonic-network-helper.service",
                "silvasonic-memory-class.service",
            ):
                assert "-/etc/silvasonic/station.env" in env_files, (
                    f"{unit_path.name} should load optional -/etc/silvasonic/station.env"
                )

    def test_r6_recorder_critical_chain_names_no_adr0056_or_stage2_unit(self) -> None:
        """ADR-0056 rule 3 & R6: Recorder dependency/ordering closure contains no ADR-0056 unit."""
        forbidden_in_chain = {
            "silvasonic-memory-class.service",
            "silvasonic-database-recover.service",
            "silvasonic-database-migrate.service",
            "silvasonic-controller.service",
            "silvasonic-processor.service",
            "silvasonic-api.service",
            "silvasonic-birdnet.service",
            "silvasonic-bats.service",
            "silvasonic-fleet-agent.service",
            "silvasonic-network-helper.service",
            "silvasonic.target",
            "caddy.service",
            "systemd-sysusers.service",
            "systemd-tmpfiles-setup.service",
        }

        def _check_recorder_unit(parsed_rec: dict[str, dict[str, list[str]]]) -> list[str]:
            violations: list[str] = []
            deps: set[str] = set()
            for key in ("After", "Requires", "Wants", "BindsTo", "PartOf", "Requisite", "Upholds"):
                deps.update(_tokens(parsed_rec, "Unit", key))
            bad_deps = sorted(deps & forbidden_in_chain)
            if bad_deps:
                violations.append(f"forbidden deps: {bad_deps}")
            mounts = set(_tokens(parsed_rec, "Unit", "RequiresMountsFor"))
            if "/etc/silvasonic" in mounts:
                violations.append("forbidden RequiresMountsFor=/etc/silvasonic")
            if "/var/lib/silvasonic" not in mounts:
                violations.append("missing RequiresMountsFor=/var/lib/silvasonic")
            return violations

        # Negative control (seeded faults): check catches forbidden ordering and /etc mount.
        seeded_bad = _parse_unit_text(
            "[Unit]\n"
            "After=local-fs.target systemd-tmpfiles-setup.service\n"
            "RequiresMountsFor=/var/lib/silvasonic /etc/silvasonic\n"
        )
        assert len(_check_recorder_unit(seeded_bad)) == 2

        recorder = _parse_unit(_SYSTEMD_DIR / "silvasonic-recorder@.service")
        assert _check_recorder_unit(recorder) == []

        # Also check no other unit injects itself Before= or RequiredBy= the Recorder.
        for unit_path in (*_discovered_service_units(), _STAGE2_SYSTEMD_DIR / "silvasonic.target"):
            if unit_path.name == "silvasonic-recorder@.service":
                continue
            parsed = _parse_unit(unit_path)
            for section, key in (
                ("Unit", "Before"),
                ("Install", "RequiredBy"),
                ("Install", "WantedBy"),
            ):
                for tok in _tokens(parsed, section, key):
                    assert "silvasonic-recorder" not in tok, (
                        f"{unit_path.name} injects {section}.{key}={tok} into Recorder chain"
                    )


@pytest.mark.unit
class TestAdr0056P6bMemoryClassAtBoot:
    """ADR-0056 §2.7 / ADR-0044 §5.8 row P6b (R1, R2, R3, R5): boot-time worker memory class."""

    _MEMORY_CLASS_UNIT = _STAGE2_SYSTEMD_DIR / "silvasonic-memory-class.service"
    _UNIT_NAME = "silvasonic-memory-class.service"
    _WORKER_UNITS = ("silvasonic-birdnet.service", "silvasonic-bats.service")

    @staticmethod
    def _parse_condition_memory(expr: str) -> tuple[str, int]:
        """Parse systemd ``ConditionMemory=`` expression into ``(operator, bytes)`` (base 1024)."""
        match = re.fullmatch(r"(<=|>=|==|!=|<>|=|<|>)?\s*(\d+)([BKMGTPE]?)", expr.strip())
        assert match is not None, f"unrecognized ConditionMemory expression: {expr!r}"
        op = match.group(1) or ">="
        num = int(match.group(2))
        suffix = match.group(3)
        multipliers = {
            "": 1,
            "B": 1,
            "K": 1024,
            "M": 1024**2,
            "G": 1024**3,
            "T": 1024**4,
            "P": 1024**5,
            "E": 1024**6,
        }
        return op, num * multipliers[suffix]

    @classmethod
    def _eval_condition_memory(cls, expr: str, mem_total_bytes: int) -> bool:
        """Evaluate ``ConditionMemory=<expr>`` against ``mem_total_bytes``."""
        op, threshold = cls._parse_condition_memory(expr)
        if op == ">":
            return mem_total_bytes > threshold
        if op == ">=":
            return mem_total_bytes >= threshold
        if op == "<":
            return mem_total_bytes < threshold
        if op == "<=":
            return mem_total_bytes <= threshold
        if op in ("=", "=="):
            return mem_total_bytes == threshold
        if op in ("!=", "<>"):
            return mem_total_bytes != threshold
        raise AssertionError(f"unsupported operator {op!r}")

    def test_r1_memory_class_unit_directives_plain_systemd_no_python(self) -> None:
        """R1: plain-systemd oneshot sets runtime properties before the two workers only."""
        assert self._MEMORY_CLASS_UNIT.is_file(), f"Missing {self._MEMORY_CLASS_UNIT}"
        unit = _parse_unit(self._MEMORY_CLASS_UNIT)
        unit_sec = unit["Unit"]
        service = unit["Service"]
        install_sec = unit["Install"]

        assert service.get("Type") == ["oneshot"]
        assert service.get("RemainAfterExit") == ["yes"]
        assert service.get("User") == ["root"]
        assert service.get("Group") == ["root"]

        # Ordered before the two workers and before nothing else.
        before = set(_tokens(unit, "Unit", "Before"))
        assert before == set(self._WORKER_UNITS), (
            f"{self._UNIT_NAME} Before= must name only the two workers, got {sorted(before)}"
        )

        # ConditionMemory= (no script parsing /proc/meminfo).
        cond_mem = unit_sec.get("ConditionMemory", [])
        assert len(cond_mem) == 1, f"expected single ConditionMemory=, got {cond_mem!r}"

        # Plain systemctl set-property --runtime calls, no Python.
        exec_starts = service.get("ExecStart", [])
        assert len(exec_starts) == 2, f"expected two ExecStart= lines, got {exec_starts!r}"
        for line in exec_starts:
            assert "python" not in line.lower(), f"R1 forbids Python in {self._UNIT_NAME}: {line!r}"
            assert "/proc/meminfo" not in line, f"R1 forbids /proc/meminfo parsing: {line!r}"
            assert line.startswith("/usr/bin/systemctl set-property --runtime "), (
                f"unexpected ExecStart= in {self._UNIT_NAME}: {line!r}"
            )
        assert (
            "/usr/bin/systemctl set-property --runtime "
            "silvasonic-birdnet.service MemoryHigh=1024M MemoryMax=1152M"
        ) in exec_starts
        assert (
            "/usr/bin/systemctl set-property --runtime "
            "silvasonic-bats.service MemoryHigh=512M MemoryMax=640M"
        ) in exec_starts

        # The workers' Wants= is the only thing that starts it; an [Install] nobody enables
        # would read as a second way.
        assert not install_sec, f"{self._UNIT_NAME} must have no [Install] section"
        assert "RequiresMountsFor" not in unit_sec

    @staticmethod
    def _assert_recorder_isolated_from_memory_class(
        unit_dirs: tuple[Path, ...],
        extra_dropins: tuple[tuple[str, Path], ...],
        udev_rule_path: Path,
    ) -> None:
        """Prove no Recorder unit or capture slice reaches silvasonic-memory-class.service."""
        udev_rule = udev_rule_path.read_text(encoding="utf-8")
        assert "silvasonic-memory-class" not in udev_rule

        unit_sources: list[tuple[str, Path]] = list(extra_dropins)
        for directory in unit_dirs:
            if not directory.is_dir():
                continue
            for entry in sorted(directory.iterdir()):
                if entry.is_file():
                    unit_sources.append((entry.name, entry))
                elif entry.is_dir() and entry.name.endswith(".d"):
                    parent_unit = entry.name[:-2]
                    for conf in sorted(entry.glob("*.conf")):
                        if conf.is_file():
                            unit_sources.append((parent_unit, conf))

        forward_keys = (
            "Requires",
            "Wants",
            "BindsTo",
            "PartOf",
            "Requisite",
            "Upholds",
            "After",
            "OnFailure",
            "OnSuccess",
            "PropagatesReloadTo",
            "ReloadPropagatedFrom",
            "JoinsNamespaceOf",
            "Conflicts",
        )
        reverse_keys = (
            "Before",
            "PartOf",
            "Requires",
            "Wants",
            "Upholds",
            "OnFailure",
            "OnSuccess",
        )
        install_reverse_keys = ("RequiredBy", "WantedBy", "UpheldBy", "Also")

        forward_edges: dict[str, set[str]] = defaultdict(set)
        reverse_edges: dict[str, set[str]] = defaultdict(set)
        for name, path in unit_sources:
            parsed = _parse_unit(path)
            for key in forward_keys:
                for target in _tokens(parsed, "Unit", key):
                    forward_edges[name].add(target)
            for target in _tokens(parsed, "Service", "Slice"):
                forward_edges[name].add(target)
            for key in reverse_keys:
                for target in _tokens(parsed, "Unit", key):
                    reverse_edges[name].add(target)
            for key in install_reverse_keys:
                for target in _tokens(parsed, "Install", key):
                    reverse_edges[name].add(target)
                    forward_edges[target].add(name)
            for target in _tokens(parsed, "Unit", "Before"):
                forward_edges[target].add(name)

        all_nodes: set[str] = (
            {name for name, _ in unit_sources}
            | set(forward_edges.keys())
            | {t for targets in forward_edges.values() for t in targets}
            | set(reverse_edges.keys())
            | {t for targets in reverse_edges.values() for t in targets}
            | {"silvasonic-recorder@.service", "silvasonic-capture.slice"}
        )
        for node in list(all_nodes):
            if "@" in node and node.endswith(".service") and not node.endswith("@.service"):
                template = node.split("@", 1)[0] + "@.service"
                forward_edges[template].add(node)
                reverse_edges[node].add(template)
            cur_slice = node
            while cur_slice.endswith(".slice") and cur_slice != "-.slice":
                stem = cur_slice[:-6]
                parent_slice = (stem.rsplit("-", 1)[0] + ".slice") if "-" in stem else "-.slice"
                forward_edges[cur_slice].add(parent_slice)
                reverse_edges[parent_slice].add(cur_slice)
                cur_slice = parent_slice

        def _reachable(graph: dict[str, set[str]], start: str) -> set[str]:
            seen: set[str] = set()
            stack = [start]
            while stack:
                node = stack.pop()
                for nxt in graph.get(node, ()):
                    if nxt not in seen:
                        seen.add(nxt)
                        stack.append(nxt)
            return seen

        for recorder_root in ("silvasonic-recorder@.service", "silvasonic-capture.slice"):
            deps = _reachable(forward_edges, recorder_root)
            assert "silvasonic-memory-class.service" not in deps, (
                f"{recorder_root} transitively reaches silvasonic-memory-class.service: {deps}"
            )

        from_mem = _reachable(reverse_edges, "silvasonic-memory-class.service")
        assert "silvasonic-recorder@.service" not in from_mem
        assert not any(u.startswith("silvasonic-recorder@") for u in from_mem)
        assert "silvasonic-capture.slice" not in from_mem

    def test_r1_recorder_chain_excludes_memory_class_with_seeded_faults(
        self, tmp_path: Path
    ) -> None:
        """R1: no Recorder has silvasonic-memory-class.service in its start chain."""
        assert self._MEMORY_CLASS_UNIT.is_file(), f"Missing {self._MEMORY_CLASS_UNIT}"
        self._assert_recorder_isolated_from_memory_class(
            (_SYSTEMD_DIR, _STAGE2_SYSTEMD_DIR),
            (("caddy.service", _CADDY_DROPIN),),
            _NATIVE_DIR / "udev" / "90-silvasonic-recorder.rules",
        )

        # Negative control 1: ordering memory-class Before=silvasonic-recorder@.service must fail.
        s1_dir = tmp_path / "seed1-s1"
        s2_dir = tmp_path / "seed1-s2"
        shutil.copytree(_SYSTEMD_DIR, s1_dir)
        shutil.copytree(_STAGE2_SYSTEMD_DIR, s2_dir)
        mc = s2_dir / self._UNIT_NAME
        mc.write_text(
            mc.read_text(encoding="utf-8").replace(
                "Before=", "Before=silvasonic-recorder@.service ", 1
            ),
            encoding="utf-8",
        )
        with pytest.raises(AssertionError):
            self._assert_recorder_isolated_from_memory_class(
                (s1_dir, s2_dir),
                (("caddy.service", _CADDY_DROPIN),),
                _NATIVE_DIR / "udev" / "90-silvasonic-recorder.rules",
            )

        # Negative control 2: Recorder drop-in wanting memory-class must fail.
        s1_dir2 = tmp_path / "seed2-s1"
        s2_dir2 = tmp_path / "seed2-s2"
        shutil.copytree(_SYSTEMD_DIR, s1_dir2)
        shutil.copytree(_STAGE2_SYSTEMD_DIR, s2_dir2)
        dropin = s1_dir2 / "silvasonic-recorder@.service.d"
        dropin.mkdir()
        (dropin / "10-seed.conf").write_text(f"[Unit]\nWants={self._UNIT_NAME}\n", encoding="utf-8")
        with pytest.raises(AssertionError):
            self._assert_recorder_isolated_from_memory_class(
                (s1_dir2, s2_dir2),
                (("caddy.service", _CADDY_DROPIN),),
                _NATIVE_DIR / "udev" / "90-silvasonic-recorder.rules",
            )

    @pytest.mark.parametrize(
        ("worker_unit", "expected_high", "expected_max"),
        [
            ("silvasonic-birdnet.service", "640M", "768M"),
            ("silvasonic-bats.service", "448M", "512M"),
        ],
    )
    def test_r2_workers_carry_4gb_defaults_and_want_without_requiring_memory_class(
        self, worker_unit: str, expected_high: str, expected_max: str
    ) -> None:
        """R2: workers carry 4 GB defaults, want and order after oneshot, never require it."""
        path = _STAGE2_SYSTEMD_DIR / worker_unit
        raw = path.read_text(encoding="utf-8")
        assert "ram_dropin.py" not in raw, f"{worker_unit} still references removed ram_dropin.py"
        unit = _parse_unit(path)
        service = unit["Service"]
        assert service["MemoryHigh"][-1] == expected_high
        assert service["MemoryMax"][-1] == expected_max

        assert self._UNIT_NAME in _tokens(unit, "Unit", "Wants"), (
            f"{worker_unit} must declare Wants={self._UNIT_NAME}"
        )
        assert self._UNIT_NAME in _tokens(unit, "Unit", "After"), (
            f"{worker_unit} must declare After=... {self._UNIT_NAME}"
        )
        for hard_dep in ("Requires", "BindsTo", "Requisite"):
            assert self._UNIT_NAME not in _tokens(unit, "Unit", hard_dep), (
                f"{worker_unit} must NOT declare {hard_dep}={self._UNIT_NAME}"
            )

    def test_r3_memory_condition_classifies_real_4gb_and_8gb_boards_with_systemd_analyze(
        self,
    ) -> None:
        """R3: real 4 GB Pi 5 falls in small class, real 8 GB Pi 5 in large class."""
        assert self._MEMORY_CLASS_UNIT.is_file(), f"Missing {self._MEMORY_CLASS_UNIT}"
        unit = _parse_unit(self._MEMORY_CLASS_UNIT)
        cond_values = unit["Unit"].get("ConditionMemory", [])
        assert len(cond_values) == 1
        cond_expr = cond_values[0]

        # Real Raspberry Pi 5 MemTotal values reported in /proc/meminfo (KiB -> bytes):
        # - 4 GB Pi 5: 4_126_720 kB (~4030 MiB; firmware/reserved pages reduce below 4096 MiB)
        # - 8 GB Pi 5: 8_255_488 kB (~8062 MiB; firmware/reserved pages reduce below 8192 MiB)
        cases = [
            ("2gb-board", 2 * 1024 * 1024 * 1024, False),
            ("4gb-rpi5-real-4126720kB", 4_126_720 * 1024, False),
            ("4gb-exact-4096MiB", 4096 * 1024 * 1024, False),
            ("above-4gb-4097MiB", 4097 * 1024 * 1024, True),
            ("8gb-rpi5-real-8255488kB", 8_255_488 * 1024, True),
            ("16gb-board", 16 * 1024 * 1024 * 1024, True),
        ]
        for label, mem_bytes, expect_large in cases:
            got = self._eval_condition_memory(cond_expr, mem_bytes)
            assert got is expect_large, (
                f"{label} ({mem_bytes} B): ConditionMemory={cond_expr} evaluated to {got}, "
                f"expected {expect_large}"
            )

        # Negative controls: bad thresholds fail one of the real boards.
        assert self._eval_condition_memory(">=8G", 8_255_488 * 1024) is False
        assert self._eval_condition_memory(">4000M", 4_126_720 * 1024) is True

        # Live systemd-analyze condition verification where the host has systemd-analyze.
        # A control that is true everywhere tells "the condition is false" from "the tool cannot
        # run here" (a sandbox): both end with 1.
        systemd_analyze = shutil.which("systemd-analyze")
        if systemd_analyze is not None and (
            subprocess.run(
                [systemd_analyze, "condition", "ConditionMemory=>0"],
                capture_output=True,
                check=False,
            ).returncode
            == 0
        ):
            proc = subprocess.run(
                [systemd_analyze, "condition", f"ConditionMemory={cond_expr}"],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode in (0, 1), (
                f"systemd-analyze condition rejected ConditionMemory={cond_expr}: "
                f"rc={proc.returncode} stderr={proc.stderr!r}"
            )
            # Determine host effective memory (MemTotal capped by cgroup v2 memory.max if finite).
            meminfo_match = re.search(
                r"^MemTotal:\s*(\d+)\s*kB",
                Path("/proc/meminfo").read_text(encoding="utf-8"),
                re.MULTILINE,
            )
            assert meminfo_match is not None
            host_bytes = int(meminfo_match.group(1)) * 1024
            cg_max_path = Path("/sys/fs/cgroup/memory.max")
            if cg_max_path.is_file():
                raw_cg = cg_max_path.read_text(encoding="utf-8").strip()
                if raw_cg.isdigit():
                    host_bytes = min(host_bytes, int(raw_cg))
            expected_rc = 0 if self._eval_condition_memory(cond_expr, host_bytes) else 1
            assert proc.returncode == expected_rc, (
                f"systemd-analyze condition ConditionMemory={cond_expr} returned {proc.returncode} "
                f"on host with {host_bytes} B (expected {expected_rc}): {proc.stderr}"
            )

            # Confirm live systemd uses exact binary MiB suffixes and strict '>' comparison.
            host_mib = host_bytes // (1024 * 1024)
            gt_below = subprocess.run(
                [systemd_analyze, "condition", f"ConditionMemory=>{host_mib - 1}M"],
                capture_output=True,
                text=True,
                check=False,
            )
            gt_above = subprocess.run(
                [systemd_analyze, "condition", f"ConditionMemory=>{host_mib + 1}M"],
                capture_output=True,
                text=True,
                check=False,
            )
            assert gt_below.returncode == 0, gt_below.stderr
            assert gt_above.returncode == 1, gt_above.stderr

    def test_r5_ram_dropin_removed_and_not_imported_anywhere(self) -> None:
        """R5: deploy/native/ram_dropin.py is gone and nothing in the codebase imports it."""
        assert not (_NATIVE_DIR / "ram_dropin.py").exists(), (
            "deploy/native/ram_dropin.py must be removed"
        )
        for search_dir in ("deploy", "scripts", "packages", "services", "central"):
            base = _ROOT / search_dir
            if not base.is_dir():
                continue
            for py_file in sorted(base.rglob("*.py")):
                source = py_file.read_text(encoding="utf-8")
                if "ram_dropin" not in source:
                    continue
                tree = ast.parse(source, filename=str(py_file))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            assert "ram_dropin" not in alias.name, (
                                f"Leftover import of ram_dropin in {py_file.relative_to(_ROOT)}"
                            )
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        assert "ram_dropin" not in node.module, (
                            f"Leftover import of ram_dropin in {py_file.relative_to(_ROOT)}"
                        )
