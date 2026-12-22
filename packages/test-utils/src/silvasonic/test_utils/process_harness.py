"""Pure-pytest native process harness for Stage 2 Silvasonic tests (ADR-0042 §2.11).

Launches real native station binaries and Python services (``controller``,
``processor``, ``api``, ``birdnet``, ``bats``, ``fleet-agent``, Rust
``silvasonic-recorder``, and ``caddy``) in isolated process groups against a
temporary ``SILVASONIC_DATA_ROOT`` and ``SILVASONIC_RUNTIME_PATH`` — with zero
Podman, zero Redis, and zero root privileges.

Key guarantees:
- Per-process fake ``NOTIFY_SOCKET`` Unix datagram sockets recording
  ``READY=1``, ``WATCHDOG=1``, and ``STOPPING=1``.
- All Unix sockets placed in a short directory whose paths stay strictly
  ``<= 107`` bytes even when pytest's ``tmp_path`` exceeds 200 bytes.
- Generated pure-stdlib ``fake-journalctl`` tailer streaming per-service logs
  in ``journalctl --output=json`` format (both probe and ``--follow`` modes)
  under ``JournaldLogHub``'s minimal ``CHILD_ENV``.
- Session-wide ``PYTHONPYCACHEPREFIX`` below pytest's basetemp (never the
  repository source tree) so cold Python imports are paid once per session.
- Guaranteed process-group ``SIGTERM`` -> ``SIGKILL`` teardown leaving zero
  surviving child or grandchild processes, removing all harness files on
  success and preserving/printing redacted logs only on failure.
"""

from __future__ import annotations

import base64
import contextlib
import os
import re
import secrets
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Literal, NoReturn

import httpx
import pytest
from silvasonic.core.database import migrate as db_migrate
from silvasonic.core.runtime_status import STATUS_FILE
from silvasonic.core.schemas.recorder import RecorderConfig
from silvasonic.core.schemas.status import HeartbeatPayload
from silvasonic.test_utils.helpers import wait_for_http
from silvasonic.test_utils.recorder_binary import (
    create_test_sysfs_usb_card,
    find_recorder_binary,
    make_test_recorder_config,
    write_recorder_config,
)

#: Environment switch that turns missing native tools/models/builds into hard test failures.
REQUIRE_NATIVE_TOOLS_ENV = "SILVASONIC_REQUIRE_NATIVE_TOOLS"

#: Linux ``sockaddr_un.sun_path`` limit (108 bytes minus NUL terminator).
MAX_UNIX_SOCKET_PATH_BYTES = 107

#: Reserved space for socket filenames inside :attr:`NativeStationHarness.socket_dir`.
_SOCKET_FILENAME_RESERVE_BYTES = 16

#: Default release version stamped into ``status.json`` during native harness runs.
DEFAULT_RELEASE_VERSION = "0.0.0-test+00000000"

#: Relative path to the Stage 2 native Caddyfile inside the repository.
STAGE2_CADDYFILE_RELATIVE = Path("deploy/native/stage2/caddy/Caddyfile")

#: Singleton runtime subdirectories matching ``deploy/native/tmpfiles/silvasonic.conf``.
SINGLETON_RUNTIME_SERVICES: tuple[str, ...] = (
    "controller",
    "processor",
    "api",
    "birdnet",
    "bats",
    "fleet-agent",
)

#: Python module entrypoints for native station services.
PYTHON_SERVICE_MODULES: Mapping[str, str] = {
    "controller": "silvasonic.controller",
    "processor": "silvasonic.processor",
    "api": "silvasonic.api",
    "birdnet": "silvasonic.birdnet",
    "bats": "silvasonic.bats",
    "fleet-agent": "silvasonic.fleet_agent",
}

#: Services requiring an initialised station SQLite schema before start.
_DB_CLIENT_SERVICES = frozenset({"controller", "processor", "api", "birdnet", "bats"})

#: Environment variables stripped from inherited caller env so runs stay isolated.
_STRIPPED_ENV_VARS: tuple[str, ...] = (
    "PYTHONDONTWRITEBYTECODE",
    "NOTIFY_SOCKET",
    "WATCHDOG_USEC",
    "WATCHDOG_PID",
    "CREDENTIALS_DIRECTORY",
    "SILVASONIC_DB_PATH",
    "SILVASONIC_RECORDINGS_DIR",
    "SILVASONIC_PROCESSOR_DIR",
    "SILVASONIC_RECORDER_CONFIG_DIR",
    "SILVASONIC_WORKER_MARKERS_DIR",
    "SILVASONIC_BIRDNET_DIR",
    "SILVASONIC_BATS_DIR",
    "SILVASONIC_API_STORAGE_PATH",
    "SILVASONIC_API_RECORDINGS_PATH",
    "SILVASONIC_API_ANALYZER_WORKSPACES_PATH",
    "SILVASONIC_API_WRITES_ENABLED",
    "SILVASONIC_API_TRUSTED_PROXIES",
    "SILVASONIC_API_SETUP_CODE_PATH",
    "SILVASONIC_API_FLEET_TOKEN_PATH",
    "SILVASONIC_NETWORK_HELPER_SOCKET",
    "SILVASONIC_FLEET_URL",
    "SILVASONIC_FLEET_TOKEN",
    "SILVASONIC_FLEET_ALLOW_HTTP",
    "SILVASONIC_FLEET_STATION_API_URL",
    "SILVASONIC_FLEET_STATION_TOKEN_PATH",
    "SILVASONIC_GATEWAY_ADDRESS",
    "SILVASONIC_GATEWAY_USER",
    "SILVASONIC_GATEWAY_PASSWORD_HASH",
    "SILVASONIC_RECORDER_TEST_MOCK_SOURCE",
    "SILVASONIC_RECORDER_TEST_MOCK_FILE",
    "SILVASONIC_RECORDER_TEST_FAST_MOCK",
    "SILVASONIC_RECORDER_TEST_SYSFS_ROOT",
    "SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})

#: Pure-stdlib fake ``journalctl`` script generated per harness run.
#:
#: Runs under ``JournaldLogHub``'s stripped ``CHILD_ENV`` (no ``PYTHONPATH``, no
#: ``SILVASONIC_*`` variables), supports both non-following history probes
#: (``-n 1`` without ``--follow``) and live ``--follow`` streaming with ``-u``
#: glob filtering and ``--after-cursor`` resume, and uses non-raising signal
#: handlers safe under Python 3.14.
_FAKE_JOURNALCTL_TEMPLATE = '''{shebang}
"""Per-harness fake journalctl tailer for Silvasonic native tests."""

from __future__ import annotations

import fnmatch
import json
import os
import signal
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, unquote

LOG_DIR = Path({log_dir_repr})
_POLL_S = 0.05
_MAX_CURSOR_BYTES = 950
_STDOUT_SUFFIX = ".stdout.log"
_STDERR_SUFFIX = ".stderr.log"


def _parse_args(argv: list[str]) -> tuple[bool, int | None, list[str], str | None]:
    follow = False
    lines_limit: int | None = None
    units: list[str] = []
    after_cursor: str | None = None

    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg in ("-f", "--follow"):
            follow = True
        elif arg in ("-n", "--lines"):
            if idx + 1 < len(argv):
                idx += 1
                lines_limit = max(0, int(argv[idx]))
        elif arg.startswith("--lines="):
            lines_limit = max(0, int(arg.split("=", 1)[1]))
        elif arg.startswith("-n") and len(arg) > 2 and arg[2:].isdigit():
            lines_limit = max(0, int(arg[2:]))
        elif arg in ("-u", "--unit"):
            if idx + 1 < len(argv):
                idx += 1
                units.append(argv[idx])
        elif arg.startswith("--unit="):
            units.append(arg.split("=", 1)[1])
        elif arg.startswith("-u") and len(arg) > 2:
            units.append(arg[2:])
        elif arg == "--after-cursor":
            if idx + 1 < len(argv):
                idx += 1
                after_cursor = argv[idx]
        elif arg.startswith("--after-cursor="):
            after_cursor = arg.split("=", 1)[1]
        elif arg in ("-o", "--output"):
            if idx + 1 < len(argv):
                idx += 1
        idx += 1
    return follow, lines_limit, units, after_cursor


def _unit_from_filename(name: str) -> str | None:
    if name.endswith(_STDOUT_SUFFIX):
        return name[: -len(_STDOUT_SUFFIX)]
    if name.endswith(_STDERR_SUFFIX):
        return name[: -len(_STDERR_SUFFIX)]
    return None


def _matches_units(unit: str, patterns: list[str]) -> bool:
    if not patterns:
        return True
    return any(fnmatch.fnmatchcase(unit, pat) for pat in patterns)


def _encode_cursor(offsets: dict[str, int], current_name: str, current_offset: int) -> str:
    pairs = ",".join(
        f"{{quote(name, safe='')}}={{off}}" for name, off in sorted(offsets.items())
    )
    candidate = f"s=fake;p={{pairs}}"
    if len(candidate) <= _MAX_CURSOR_BYTES:
        return candidate
    return f"s=fake;f={{quote(current_name, safe='')}};o={{current_offset}}"


def _decode_cursor(cursor: str) -> dict[str, int]:
    offsets: dict[str, int] = {{}}
    parts: dict[str, str] = {{}}
    for token in cursor.split(";"):
        if "=" in token:
            key, val = token.split("=", 1)
            parts[key] = val
    if "p" in parts and parts["p"]:
        for item in parts["p"].split(","):
            if "=" not in item:
                continue
            raw_name, raw_off = item.rsplit("=", 1)
            try:
                offsets[unquote(raw_name)] = max(0, int(raw_off))
            except ValueError:
                continue
    elif "f" in parts and "o" in parts:
        try:
            offsets[unquote(parts["f"])] = max(0, int(parts["o"]))
        except ValueError:
            pass
    return offsets


def _matching_files(patterns: list[str]) -> list[tuple[Path, str]]:
    if not LOG_DIR.is_dir():
        return []
    found: list[tuple[Path, str]] = []
    try:
        entries = sorted(os.scandir(LOG_DIR), key=lambda e: e.name)
    except OSError:
        return []
    for entry in entries:
        unit = _unit_from_filename(entry.name)
        if unit is None or not _matches_units(unit, patterns):
            continue
        if entry.is_file():
            found.append((Path(entry.path), unit))
    return found


def _read_complete_lines(path: Path, start_offset: int) -> tuple[list[tuple[str, int]], int]:
    try:
        size = path.stat().st_size
    except OSError:
        return [], start_offset
    offset = 0 if size < start_offset else start_offset
    if size == offset:
        return [], offset
    try:
        with path.open("rb") as fh:
            fh.seek(offset)
            chunk = fh.read()
    except OSError:
        return [], offset
    last_nl = chunk.rfind(b"\\n")
    if last_nl == -1:
        return [], offset
    complete = chunk[: last_nl + 1]
    lines: list[tuple[str, int]] = []
    pos = offset
    for raw_line in complete.splitlines(keepends=True):
        pos += len(raw_line)
        text = raw_line.rstrip(b"\\r\\n").decode("utf-8", errors="replace")
        if text:
            lines.append((text, pos))
    return lines, pos


def _file_mtime_us(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns // 1000
    except OSError:
        return int(time.time() * 1_000_000)


def _parse_line_timestamp_us(text: str, fallback_us: int) -> int:
    if text.startswith("{{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            raw_ts = parsed.get("timestamp")
            if isinstance(raw_ts, str) and raw_ts:
                try:
                    dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=UTC)
                    return int(dt.astimezone(UTC).timestamp() * 1_000_000)
                except ValueError:
                    pass
            elif isinstance(raw_ts, (int, float)):
                return int(float(raw_ts) * 1_000_000)
    return fallback_us


def _emit(unit: str, message: str, cursor: str, realtime_us: int) -> None:
    record = {{
        "__CURSOR": cursor,
        "__REALTIME_TIMESTAMP": str(realtime_us),
        "_SYSTEMD_UNIT": unit,
        "PRIORITY": "6",
        "MESSAGE": message,
    }}
    sys.stdout.write(json.dumps(record, separators=(",", ":")) + "\\n")
    sys.stdout.flush()


def main() -> int:
    stop_requested = False

    def _handle_signal(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    follow, lines_limit, unit_patterns, after_cursor = _parse_args(sys.argv[1:])
    offsets: dict[str, int] = _decode_cursor(after_cursor) if after_cursor else {{}}

    try:
        # Initial pass across existing files, ordered chronologically across units.
        initial_offsets = dict(offsets)
        end_offsets = dict(offsets)
        backlog: list[tuple[int, int, str, str, str, int]] = []
        seq = 0
        for path, unit in _matching_files(unit_patterns):
            name = path.name
            start_off = offsets.get(name, 0)
            new_lines, end_off = _read_complete_lines(path, start_off)
            end_offsets[name] = end_off
            fallback_us = _file_mtime_us(path)
            for text, line_end in new_lines:
                ts_us = _parse_line_timestamp_us(text, fallback_us)
                backlog.append((ts_us, seq, name, unit, text, line_end))
                seq += 1

        backlog.sort(key=lambda item: (item[0], item[1]))
        if after_cursor is None and lines_limit is not None:
            if lines_limit == 0:
                skipped = backlog
                to_emit = []
            else:
                split_at = max(0, len(backlog) - lines_limit)
                skipped = backlog[:split_at]
                to_emit = backlog[split_at:]
        else:
            skipped = []
            to_emit = backlog

        emitted_offsets = dict(initial_offsets)
        for _ts_us, _seq, name, _unit, _text, line_end in skipped:
            if line_end > emitted_offsets.get(name, 0):
                emitted_offsets[name] = line_end

        for ts_us, _seq, name, unit, text, line_end in to_emit:
            if line_end > emitted_offsets.get(name, 0):
                emitted_offsets[name] = line_end
            _emit(unit, text, _encode_cursor(emitted_offsets, name, line_end), ts_us)

        offsets = dict(end_offsets)

        if not follow:
            return 0

        while not stop_requested:
            batch: list[tuple[int, int, str, str, str, int]] = []
            pass_end_offsets = dict(offsets)
            now_us = int(time.time() * 1_000_000)
            for path, unit in _matching_files(unit_patterns):
                if stop_requested:
                    break
                name = path.name
                start_off = offsets.get(name, 0)
                new_lines, end_off = _read_complete_lines(path, start_off)
                pass_end_offsets[name] = end_off
                for text, line_end in new_lines:
                    ts_us = _parse_line_timestamp_us(text, now_us)
                    batch.append((ts_us, seq, name, unit, text, line_end))
                    seq += 1
            if batch:
                batch.sort(key=lambda item: (item[0], item[1]))
                for ts_us, _seq, name, unit, text, line_end in batch:
                    if stop_requested:
                        break
                    if line_end > offsets.get(name, 0):
                        offsets[name] = line_end
                    _emit(unit, text, _encode_cursor(offsets, name, line_end), ts_us)
                offsets = dict(pass_end_offsets)
            else:
                offsets = dict(pass_end_offsets)
                if not stop_requested:
                    time.sleep(_POLL_S)
    except BrokenPipeError:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _default_repo_root() -> Path:
    """Resolve the repository root from this module's location."""
    candidate = Path(__file__).resolve().parents[5]
    if (candidate / "pyproject.toml").is_file():
        return candidate
    for parent in Path(__file__).resolve().parents:
        if (parent / "pyproject.toml").is_file() and (parent / "deploy").is_dir():
            return parent
    return candidate


def _proc_self_pid() -> int | None:
    """Return the PID visible at ``/proc/self``, or ``None`` if unavailable."""
    try:
        return int(os.readlink("/proc/self"))
    except OSError, ValueError:
        return None


def _has_mismatched_pid_namespace() -> bool:
    """Return True when ``/proc`` reflects an outer PID namespace than ``os.getpid()``."""
    self_proc = _proc_self_pid()
    return self_proc is not None and self_proc != os.getpid()


def _write_pidns_psutil_shim(bin_dir: Path) -> Path:
    """Write a ``sitecustomize.py`` shim fixing ``psutil.Process()`` under mismatched ``/proc``."""
    shim_dir = bin_dir / "pidns_shim"
    shim_dir.mkdir(parents=True, exist_ok=True)
    shim_script = (
        "import os\n"
        "try:\n"
        "    import psutil\n"
        "except ImportError:\n"
        "    psutil = None\n"
        "if psutil is not None:\n"
        "    _orig_init = psutil.Process.__init__\n"
        "    def _patched_init(self, pid=None):\n"
        "        if pid is None:\n"
        "            try:\n"
        "                pid = int(os.readlink('/proc/self'))\n"
        "            except (OSError, ValueError):\n"
        "                pid = None\n"
        "        _orig_init(self, pid)\n"
        "    psutil.Process.__init__ = _patched_init\n"
    )
    (shim_dir / "sitecustomize.py").write_text(shim_script, encoding="utf-8")
    return shim_dir


def is_native_tools_required() -> bool:
    """Return True when ``SILVASONIC_REQUIRE_NATIVE_TOOLS`` demands hard failures over skips."""
    return os.environ.get(REQUIRE_NATIVE_TOOLS_ENV, "").strip().lower() in _TRUTHY_ENV


def require_native_tool_or_skip(reason: str) -> NoReturn:
    """Fail under ``SILVASONIC_REQUIRE_NATIVE_TOOLS=1``, otherwise skip cleanly with *reason*."""
    if is_native_tools_required():
        pytest.fail(f"{reason} ({REQUIRE_NATIVE_TOOLS_ENV}=1)")
    pytest.skip(reason)


def find_caddy_binary() -> Path | None:
    """Locate the native ``caddy`` executable via ``SILVASONIC_CADDY_BIN`` or ``PATH``."""
    override = os.environ.get("SILVASONIC_CADDY_BIN", "").strip()
    if override:
        candidate = Path(override)
        return candidate if candidate.is_file() and os.access(candidate, os.X_OK) else None
    found = shutil.which("caddy")
    return Path(found) if found else None


def require_caddy_binary() -> Path:
    """Return the native ``caddy`` executable, or skip/fail when absent."""
    binary = find_caddy_binary()
    if binary is None:
        require_native_tool_or_skip(
            "caddy binary not found on PATH; skipping native Station Gateway test"
        )
    return binary


def allocate_ephemeral_port(host: str = "127.0.0.1") -> int:
    """Reserve and release an unused TCP loopback port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _reserve_distinct_ports(
    count: int, host: str = "127.0.0.1"
) -> tuple[tuple[int, socket.socket], ...]:
    """Bind and hold *count* guaranteed-distinct free TCP sockets until released."""
    reserved: list[tuple[int, socket.socket]] = []
    try:
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind((host, 0))
                port = int(sock.getsockname()[1])
            except BaseException:
                with contextlib.suppress(OSError):
                    sock.close()
                raise
            reserved.append((port, sock))
        return tuple(reserved)
    except BaseException:
        for _port, sock in reserved:
            with contextlib.suppress(OSError):
                sock.close()
        raise


def _resolve_proc_pid(pid: int) -> int | None:
    """Resolve *pid* to its directory number under ``/proc`` (handling mismatched namespaces)."""
    self_proc = _proc_self_pid()
    if self_proc is None or self_proc == os.getpid():
        return pid if Path(f"/proc/{pid}").is_dir() else None
    if pid == os.getpid():
        return self_proc

    queue: deque[int] = deque([self_proc])
    visited: set[int] = {self_proc}
    while queue:
        current = queue.popleft()
        task_dir = Path(f"/proc/{current}/task")
        try:
            task_entries = list(os.scandir(task_dir))
        except OSError:
            continue
        for task in task_entries:
            children_file = Path(task.path) / "children"
            try:
                raw = children_file.read_text(encoding="utf-8")
            except OSError:
                continue
            for token in raw.split():
                try:
                    child_host_pid = int(token)
                except ValueError:
                    continue
                if child_host_pid in visited:
                    continue
                visited.add(child_host_pid)
                if _nspid_leaf(child_host_pid) == pid:
                    return child_host_pid
                queue.append(child_host_pid)
    return None


def _nspid_leaf(host_pid: int) -> int | None:
    """Read the innermost PID-namespace value from ``/proc/<host_pid>/status``."""
    try:
        text = Path(f"/proc/{host_pid}/status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("NSpid:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return int(parts[-1])
                except ValueError:
                    return None
    return None


def _decode_proc_ipv4(hex_ip: str) -> str:
    """Convert ``/proc/net/tcp`` hex IPv4 address to dotted-quad string."""
    raw = struct.pack("=I", int(hex_ip, 16))
    return socket.inet_ntop(socket.AF_INET, raw)


def _decode_proc_ipv6(hex_ip: str) -> str:
    """Convert ``/proc/net/tcp6`` hex IPv6 address to canonical string."""
    words = b"".join(struct.pack("=I", int(hex_ip[i : i + 8], 16)) for i in range(0, 32, 8))
    return socket.inet_ntop(socket.AF_INET6, words)


def listening_tcp_endpoints(pid: int) -> set[tuple[str, int]]:
    """Return ``{(ip, port), ...}`` of TCP sockets in ``LISTEN`` state owned by *pid*."""
    proc_pid = _resolve_proc_pid(pid)
    if proc_pid is None:
        return set()

    fd_dir = Path(f"/proc/{proc_pid}/fd")
    socket_inodes: set[str] = set()
    try:
        for entry in os.scandir(fd_dir):
            try:
                target = os.readlink(entry.path)
            except OSError:
                continue
            if target.startswith("socket:[") and target.endswith("]"):
                socket_inodes.add(target[8:-1])
    except OSError:
        return set()

    if not socket_inodes:
        return set()

    endpoints: set[tuple[str, int]] = set()
    for table_name, decoder in (("tcp", _decode_proc_ipv4), ("tcp6", _decode_proc_ipv6)):
        table_path = Path(f"/proc/{proc_pid}/net/{table_name}")
        try:
            lines = table_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines[1:]:
            cols = line.split()
            if len(cols) < 10:
                continue
            # State 0A is TCP_LISTEN in Linux /proc/net/tcp{,6}.
            if cols[3] != "0A" or cols[9] not in socket_inodes:
                continue
            local_hex_ip, local_hex_port = cols[1].split(":", 1)
            endpoints.add((decoder(local_hex_ip), int(local_hex_port, 16)))
    return endpoints


def listening_tcp_ports(pid: int) -> set[int]:
    """Return the set of TCP port numbers currently listening inside *pid*."""
    return {port for _ip, port in listening_tcp_endpoints(pid)}


def systemd_unit_for(service: str, *, instance_id: str | None = None) -> str:
    """Derive the canonical Stage 2 systemd unit name for a harness process."""
    if service.endswith(".service"):
        return service
    if service == "caddy":
        return "caddy.service"
    if service == "recorder":
        inst = instance_id or "default"
        return f"silvasonic-recorder@{inst}.service"
    return f"silvasonic-{service}.service"


def _validate_socket_path(path: Path) -> Path:
    """Ensure a Unix socket path fits Linux's 107-byte ``sun_path`` limit."""
    encoded = str(path).encode("utf-8")
    if len(encoded) > MAX_UNIX_SOCKET_PATH_BYTES:
        msg = (
            f"Unix socket path exceeds {MAX_UNIX_SOCKET_PATH_BYTES} bytes "
            f"({len(encoded)} bytes): {path}"
        )
        raise ValueError(msg)
    return path


def _create_short_socket_dir(basetemp: Path | None) -> Path:
    """Create a short temporary directory leaving room for socket names within 107 bytes."""
    max_dir_bytes = MAX_UNIX_SOCKET_PATH_BYTES - _SOCKET_FILENAME_RESERVE_BYTES
    if basetemp is not None:
        candidate = basetemp / f"sn-{secrets.token_hex(3)}"
        if len(str(candidate).encode("utf-8")) <= max_dir_bytes:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            candidate.mkdir(mode=0o700, exist_ok=False)
            return candidate
    fallback = Path(tempfile.mkdtemp(prefix="sn-"))
    if len(str(fallback).encode("utf-8")) > max_dir_bytes:
        shutil.rmtree(fallback, ignore_errors=True)
        fallback = Path(tempfile.mkdtemp(prefix="sn-", dir="/tmp"))
    return fallback


def write_fake_journalctl(
    bin_path: Path,
    log_dir: Path,
    *,
    python_executable: str | None = None,
) -> Path:
    """Generate the executable per-harness ``fake-journalctl`` script at *bin_path*."""
    interp = python_executable or sys.executable
    if len(interp) > 120 or any(ch.isspace() for ch in interp):
        shebang = "#!/usr/bin/python3"
    else:
        shebang = f"#!{interp}"
    script = _FAKE_JOURNALCTL_TEMPLATE.format(
        shebang=shebang,
        log_dir_repr=repr(str(log_dir)),
    )
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    bin_path.write_text(script, encoding="utf-8")
    bin_path.chmod(0o755)
    return bin_path


#: First Caddy version supporting ``basic_auth`` (below this uses ``basicauth``).
_CADDY_BASIC_AUTH_MIN_VERSION = (2, 8, 0)
_CADDY_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.+~-]+)?$")
_CADDY_AUTH_DIRECTIVE_RE = re.compile(r"^([ \t]*)(?:basic_auth|basicauth)([ \t]+)")


def parse_caddy_version(output: str) -> tuple[int, int, int] | None:
    """Parse ``caddy version`` output into ``(major, minor, patch)``, or ``None``."""
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _CADDY_VERSION_RE.match(line.split()[0])
        if match is not None:
            return int(match.group(1)), int(match.group(2)), int(match.group(3))
        return None
    return None


def _detect_caddy_version(caddy_bin: Path) -> tuple[int, int, int] | None:
    """Probe ``caddy version`` for *caddy_bin*, returning ``None`` if unreadable."""
    try:
        result = subprocess.run(
            [str(caddy_bin), "version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10.0,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    return parse_caddy_version(result.stdout)


def render_native_caddyfile(
    template_path: Path,
    output_path: Path,
    *,
    api_port: int,
    web_root: Path,
    admin_socket: Path | None = None,
    bind_host: str = "127.0.0.1",
    caddy_version: tuple[int, int, int] | None = None,
) -> Path:
    """Render ``deploy/native/stage2/caddy/Caddyfile`` for an isolated native harness run.

    Replaces the admin socket, loopback upstream port, and web root while
    keeping ``{$SILVASONIC_GATEWAY_ADDRESS}``, ``{$SILVASONIC_GATEWAY_USER}``,
    and ``{$SILVASONIC_GATEWAY_PASSWORD_HASH}`` as environment placeholders so
    credentials are never written to disk.  Adds ``bind <bind_host>`` inside the
    site block so Caddy binds strictly to loopback while still accepting any
    ``Host`` header (``localhost``, IPs, ``station.example``).  When
    *caddy_version* is below 2.8.0 (such as Debian 13 / Ubuntu 24.04's packaged
    2.6.2), adapts ``basic_auth`` to ``basicauth`` matching ``install.py``.
    """
    content = template_path.read_text(encoding="utf-8")

    if caddy_version is not None:
        directive = "basic_auth" if caddy_version >= _CADDY_BASIC_AUTH_MIN_VERSION else "basicauth"
        content = "".join(
            line
            if line.lstrip().startswith("#")
            else _CADDY_AUTH_DIRECTIVE_RE.sub(rf"\1{directive}\2", line, count=1)
            for line in content.splitlines(keepends=True)
        )

    admin_target = "admin unix//run/caddy/admin.sock"
    if admin_target not in content:
        msg = f"Expected {admin_target!r} in {template_path}"
        raise ValueError(msg)
    if admin_socket is None:
        admin_replacement = "admin off"
    else:
        _validate_socket_path(admin_socket)
        admin_replacement = f"admin unix/{admin_socket}"
    content = content.replace(admin_target, admin_replacement, 1)

    site_header = "{$SILVASONIC_GATEWAY_ADDRESS::80} {"
    if site_header not in content:
        msg = f"Expected {site_header!r} in {template_path}"
        raise ValueError(msg)
    content = content.replace(
        site_header,
        f"{site_header}\n    bind {bind_host}",
        1,
    )

    upstream_target = "reverse_proxy 127.0.0.1:8000"
    if upstream_target not in content:
        msg = f"Expected {upstream_target!r} in {template_path}"
        raise ValueError(msg)
    content = content.replace(upstream_target, f"reverse_proxy 127.0.0.1:{api_port}", 1)

    web_target = "root * /opt/silvasonic/current/web"
    if web_target not in content:
        msg = f"Expected {web_target!r} in {template_path}"
        raise ValueError(msg)
    content = content.replace(web_target, f"root * {web_root}", 1)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(content, encoding="utf-8")
    return output_path


def _hash_gateway_password(caddy_bin: Path, password: str) -> str:
    """Hash *password* with ``caddy hash-password`` over stdin (never argv)."""
    result = subprocess.run(
        [str(caddy_bin), "hash-password"],
        input=f"{password}\n",
        capture_output=True,
        text=True,
        check=True,
        timeout=30.0,
    )
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not lines or not lines[-1].startswith("$"):
        msg = "caddy hash-password did not emit a valid password hash"
        raise RuntimeError(msg)
    return lines[-1]


@dataclass(frozen=True, slots=True)
class GatewayCredentials:
    """Per-run Station Gateway ``basic_auth`` credentials with redacted repr/str."""

    username: str = field(repr=False)
    password: str = field(repr=False)
    password_hash: str | None = field(default=None, repr=False)

    @property
    def auth(self) -> tuple[str, str]:
        """Return ``(username, password)`` tuple for ``httpx`` and Playwright."""
        return (self.username, self.password)

    def __repr__(self) -> str:
        """Return a redacted representation so credentials never appear in logs or tracebacks."""
        return "GatewayCredentials(<redacted>)"

    def __str__(self) -> str:
        """Return a redacted string representation."""
        return "GatewayCredentials(<redacted>)"


def generate_gateway_credentials(*, caddy_bin: Path | None = None) -> GatewayCredentials:
    """Generate a random per-run Gateway login, optionally hashed with *caddy_bin*."""
    username = f"st_{secrets.token_hex(4)}"
    password = secrets.token_urlsafe(24)
    pw_hash = _hash_gateway_password(caddy_bin, password) if caddy_bin is not None else None
    return GatewayCredentials(username=username, password=password, password_hash=pw_hash)


class NotifySocketReceiver:
    """Per-process fake ``NOTIFY_SOCKET`` Unix datagram receiver."""

    def __init__(self, socket_path: Path) -> None:
        """Bind an ``AF_UNIX`` ``SOCK_DGRAM`` socket at *socket_path* and start receiving."""
        self.path = _validate_socket_path(socket_path)
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._messages: list[str] = []
        self._states: list[str] = []
        self._stop_event = threading.Event()
        self._closed = False

        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            self._sock.bind(str(self.path))
            self._sock.setblocking(False)
        except BaseException:
            self._sock.close()
            raise

        self._thread = threading.Thread(
            target=self._serve,
            name=f"notify-{self.path.name}",
            daemon=True,
        )
        self._thread.start()

    def _record_payload(self, raw: bytes) -> None:
        text = raw.decode("utf-8", errors="replace")
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        with self._cond:
            self._messages.append(text)
            self._states.extend(lines)
            self._cond.notify_all()

    def _serve(self) -> None:
        poller = select.poll()
        poller.register(self._sock, select.POLLIN)
        while not self._stop_event.is_set():
            try:
                events = poller.poll(50)
            except OSError, ValueError:
                break
            if not events:
                continue
            try:
                data, _addr = self._sock.recvfrom(65536)
            except BlockingIOError:
                continue
            except OSError:
                break
            if data:
                self._record_payload(data)

    @property
    def messages(self) -> tuple[str, ...]:
        """Raw datagram payloads received so far."""
        with self._lock:
            return tuple(self._messages)

    @property
    def states(self) -> tuple[str, ...]:
        """Individual newline-delimited ``KEY=VALUE`` entries received so far."""
        with self._lock:
            return tuple(self._states)

    def has_state(self, state: str) -> bool:
        """Return True if *state* (e.g. ``'READY=1'``) has been received."""
        with self._lock:
            return state in self._states

    def wait_for(
        self,
        state: str,
        *,
        timeout: float = 15.0,
        process: subprocess.Popen[bytes] | None = None,
        on_early_exit: Callable[[int], str] | None = None,
    ) -> str:
        """Block until *state* arrives on ``NOTIFY_SOCKET`` or *timeout* elapses."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                if state in self._states:
                    return state
                if process is not None and (rc := process.poll()) is not None:
                    # Drain any datagram buffered in the kernel just before process exit.
                    self._drain_unlocked()
                    if state in self._states:
                        return state
                    detail = on_early_exit(rc) if on_early_exit is not None else f"rc={rc}"
                    msg = f"Process exited early while waiting for {state!r}: {detail}"
                    raise RuntimeError(msg)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    msg = (
                        f"Timed out after {timeout:.1f}s waiting for {state!r}; "
                        f"received={list(self._states)!r}"
                    )
                    raise TimeoutError(msg)
                self._cond.wait(timeout=min(0.05, remaining))

    def _drain_unlocked(self, *, max_messages: int = 1024) -> None:
        """Read up to *max_messages* queued datagrams while holding ``self._cond``."""
        if self._closed:
            return
        drained = False
        for _ in range(max_messages):
            try:
                data, _addr = self._sock.recvfrom(65536)
            except BlockingIOError, OSError:
                break
            if data:
                text = data.decode("utf-8", errors="replace")
                self._messages.append(text)
                self._states.extend(line.strip() for line in text.splitlines() if line.strip())
                drained = True
        if drained:
            self._cond.notify_all()

    def drain(self) -> None:
        """Flush any datagrams currently buffered in the kernel socket."""
        with self._cond:
            self._drain_unlocked()

    def close(self) -> None:
        """Stop the receiver thread, drain final datagrams, close and unlink the socket."""
        if self._closed:
            return
        self._stop_event.set()
        self._thread.join(timeout=1.0)
        with self._cond:
            self._drain_unlocked()
            self._closed = True
            with contextlib.suppress(OSError):
                self._sock.close()
        with contextlib.suppress(OSError):
            self.path.unlink(missing_ok=True)


def _self_pid_ns() -> str | None:
    """Return the PID namespace identifier of this process, or ``None``."""
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return None


def _read_proc_status(host_pid: int) -> dict[str, str] | None:
    """Read key fields from ``/proc/<host_pid>/status``, or ``None`` if gone/unreadable."""
    try:
        text = Path(f"/proc/{host_pid}/status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            key, val = line.split(":", 1)
            if key in ("State", "NSpid", "NSpgid"):
                fields[key] = val.strip()
    return fields


def _in_same_pid_namespace(host_pid: int, self_ns: str | None, self_depth: int) -> bool:
    """Whether ``/proc/<host_pid>`` belongs to the current process's PID namespace."""
    if self_ns is not None:
        try:
            return os.readlink(f"/proc/{host_pid}/ns/pid") == self_ns
        except OSError:
            return False
    status = _read_proc_status(host_pid)
    if status is None:
        return False
    return len(status.get("NSpid", "").split()) == self_depth


def _is_zombie_state(state: str) -> bool:
    """Whether a ``/proc/<pid>/status`` ``State:`` value represents a dead/zombie task."""
    return state.startswith(("Z", "X", "x"))


def _live_proc_matches(*, pid: int | None = None, pgid: int | None = None) -> bool | None:
    """Inspect ``/proc`` for any non-zombie process matching *pid* or *pgid* in our namespace.

    Returns ``None`` if ``/proc`` is unavailable so callers can fall back cleanly.
    """
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return None

    self_ns = _self_pid_ns()
    self_status = _read_proc_status(_proc_self_pid() or os.getpid())
    self_depth = len(self_status.get("NSpid", "").split()) if self_status else 1
    mismatched = _has_mismatched_pid_namespace()

    if pid is not None and not mismatched:
        status = _read_proc_status(pid)
        if status is None:
            return False
        return not _is_zombie_state(status.get("State", ""))

    try:
        entries = list(os.scandir(proc_root))
    except OSError:
        return None

    for entry in entries:
        if not entry.name.isdigit():
            continue
        host_pid = int(entry.name)
        status = _read_proc_status(host_pid)
        if status is None:
            continue
        if mismatched and not _in_same_pid_namespace(host_pid, self_ns, self_depth):
            continue
        if pid is not None:
            nspids = status.get("NSpid", "").split()
            if not nspids or nspids[-1] != str(pid):
                continue
        if pgid is not None:
            nspgids = status.get("NSpgid", "").split()
            if not nspgids or nspgids[-1] != str(pgid):
                continue
        if not _is_zombie_state(status.get("State", "")):
            return True
    return False


def process_is_alive(pid: int) -> bool:
    """Return True if *pid* exists and is not already a dead/zombie process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    live = _live_proc_matches(pid=pid)
    return True if live is None else live


def process_group_is_alive(pgid: int) -> bool:
    """Return True if any live (non-zombie) process still exists in process group *pgid*."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    live = _live_proc_matches(pgid=pgid)
    return True if live is None else live


def _process_group_alive(pgid: int) -> bool:
    """Backward-internal alias for :func:`process_group_is_alive`."""
    return process_group_is_alive(pgid)


class ManagedProcess:
    """Handle for one native service subprocess owned by :class:`NativeStationHarness`."""

    def __init__(
        self,
        *,
        name: str,
        service: str,
        instance_id: str,
        systemd_unit: str,
        proc: subprocess.Popen[bytes],
        stdout_path: Path,
        stderr_path: Path,
        stdout_fh: IO[bytes],
        stderr_fh: IO[bytes],
        status_path: Path,
        notify: NotifySocketReceiver | None,
        redact_fn: Callable[[str], str],
    ) -> None:
        """Wrap a started ``Popen`` process in its own process group."""
        self.name = name
        self.service = service
        self.instance_id = instance_id
        self.systemd_unit = systemd_unit
        self._proc = proc
        self.pid = int(proc.pid)
        self.pgid = int(proc.pid)
        self.stdout_path = stdout_path
        self.stderr_path = stderr_path
        self._stdout_fh: IO[bytes] | None = stdout_fh
        self._stderr_fh: IO[bytes] | None = stderr_fh
        self.status_path = status_path
        self.notify = notify
        self._redact = redact_fn

    @property
    def is_running(self) -> bool:
        """Return True while the main process has not exited."""
        return self._proc.poll() is None

    @property
    def returncode(self) -> int | None:
        """Return the process exit code once terminated, else ``None``."""
        return self._proc.returncode

    @property
    def notify_messages(self) -> tuple[str, ...]:
        """All raw ``sd_notify`` datagrams received from this process."""
        return self.notify.messages if self.notify is not None else ()

    @property
    def notify_states(self) -> tuple[str, ...]:
        """All individual ``KEY=VALUE`` ``sd_notify`` entries received from this process."""
        return self.notify.states if self.notify is not None else ()

    def has_notified(self, state: str) -> bool:
        """Return True if this process has sent *state* on its ``NOTIFY_SOCKET``."""
        if self.notify is None:
            return False
        self.notify.drain()
        return self.notify.has_state(state)

    def wait_for_notify(self, state: str, *, timeout: float = 15.0) -> str:
        """Wait until *state* arrives on this process's ``NOTIFY_SOCKET``."""
        if self.notify is None:
            msg = f"Process {self.name!r} was started without a fake NOTIFY_SOCKET"
            raise RuntimeError(msg)
        try:
            return self.notify.wait_for(
                state,
                timeout=timeout,
                process=self._proc,
                on_early_exit=lambda rc: f"rc={rc}\n{self.logs()}",
            )
        except TimeoutError as exc:
            msg = f"{self.name}: {exc}\n{self.logs()}"
            raise TimeoutError(msg) from None

    def read_status(self) -> HeartbeatPayload | None:
        """Parse ``<runtime_path>/<instance_id>/status.json`` if present and valid."""
        if not self.status_path.is_file():
            return None
        try:
            return HeartbeatPayload.model_validate_json(self.status_path.read_bytes())
        except Exception:
            return None

    def wait_for_status(
        self,
        *,
        timeout: float = 15.0,
        poll_interval: float = 0.1,
        predicate: Callable[[HeartbeatPayload], bool] | None = None,
        allow_exited: bool = False,
    ) -> HeartbeatPayload:
        """Poll ``status.json`` at *poll_interval* until valid and matching *predicate*."""
        deadline = time.monotonic() + timeout
        last_raw: str | None = None
        while time.monotonic() < deadline:
            if self.status_path.is_file():
                with contextlib.suppress(OSError):
                    last_raw = self.status_path.read_text(encoding="utf-8", errors="replace")
                beat = self.read_status()
                if beat is not None and (predicate is None or predicate(beat)):
                    return beat
            if not allow_exited and (rc := self._proc.poll()) is not None:
                msg = (
                    f"{self.name} exited early (rc={rc}) while waiting for "
                    f"{self.status_path}:\n{self.logs()}"
                )
                raise RuntimeError(msg)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(poll_interval, remaining))
        msg = (
            f"{self.name}: timed out after {timeout:.1f}s waiting for {self.status_path}; "
            f"last_raw={last_raw!r}\n{self.logs()}"
        )
        raise TimeoutError(msg)

    def stdout_text(self) -> str:
        """Return captured stdout log text."""
        if not self.stdout_path.is_file():
            return ""
        return self.stdout_path.read_text(encoding="utf-8", errors="replace")

    def stderr_text(self) -> str:
        """Return captured stderr log text."""
        if not self.stderr_path.is_file():
            return ""
        return self.stderr_path.read_text(encoding="utf-8", errors="replace")

    def logs(self) -> str:
        """Return redacted combined stdout and stderr log text."""
        raw = f"--- {self.name} ({self.systemd_unit}) STDOUT ---\n{self.stdout_text()}\n"
        raw += f"--- {self.name} ({self.systemd_unit}) STDERR ---\n{self.stderr_text()}"
        return self._redact(raw)

    def _close_handles(self) -> None:
        if self._stdout_fh is not None:
            with contextlib.suppress(OSError):
                self._stdout_fh.close()
            self._stdout_fh = None
        if self._stderr_fh is not None:
            with contextlib.suppress(OSError):
                self._stderr_fh.close()
            self._stderr_fh = None
        if self.notify is not None:
            self.notify.close()

    def stop(self, *, timeout: float = 5.0) -> int:
        """Send ``SIGTERM`` to the process group, escalate to ``SIGKILL``, and reap all members."""
        try:
            if self._proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.pgid, signal.SIGTERM)
                try:
                    self._proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(self.pgid, signal.SIGKILL)
                    self._proc.wait(timeout=5.0)

            # Guarantee no orphaned child/grandchild survives in this process group.
            if _process_group_alive(self.pgid):
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.pgid, signal.SIGTERM)
                grace_deadline = time.monotonic() + min(0.5, timeout)
                while time.monotonic() < grace_deadline and _process_group_alive(self.pgid):
                    time.sleep(0.02)
                if _process_group_alive(self.pgid):
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(self.pgid, signal.SIGKILL)
                    kill_deadline = time.monotonic() + 5.0
                    while time.monotonic() < kill_deadline and _process_group_alive(self.pgid):
                        time.sleep(0.02)
            rc = self._proc.returncode
            return 0 if rc is None else int(rc)
        finally:
            self._close_handles()


class NativeStationHarness:
    """Isolated native station stack runner for pytest unit, smoke, and E2E tests."""

    def __init__(
        self,
        root: Path,
        *,
        basetemp: Path | None = None,
        repo_root: Path | None = None,
        pycache_dir: Path | None = None,
        release_version: str = DEFAULT_RELEASE_VERSION,
        models_dir: Path | None = None,
    ) -> None:
        """Create temporary Stage 2 directories, ports, fake ``journalctl``, and credentials."""
        self.root = root.resolve()
        self.repo_root = (repo_root or _default_repo_root()).resolve()
        self.release_version = release_version

        self.data_root = self.root / "data"
        self.database_path = self.data_root / "database" / "silvasonic.db"
        self.runtime_path = self.root / "run"
        self.logs_dir = self.root / "logs"
        self.bin_dir = self.root / "bin"
        self.fake_journalctl_path = self.bin_dir / "fake-journalctl"
        self.caddyfile_path = self.root / "Caddyfile"

        if pycache_dir is not None:
            self.pycache_dir = pycache_dir.resolve()
        elif basetemp is not None:
            self.pycache_dir = (basetemp / "native-pycache").resolve()
        else:
            self.pycache_dir = self.root / ".pycache"

        # Create Stage 2 data and runtime directory trees.
        for sub in (
            self.data_root / "database",
            self.data_root / "config" / "recorder",
            self.data_root / "config" / "modules",
            self.data_root / "recorder",
            self.data_root / "processor",
            self.data_root / "birdnet",
            self.data_root / "bats",
            self.data_root / "controller",
            self.runtime_path,
            self.logs_dir,
            self.bin_dir,
            self.pycache_dir,
        ):
            sub.mkdir(parents=True, exist_ok=True)
        for svc in SINGLETON_RUNTIME_SERVICES:
            (self.runtime_path / svc).mkdir(exist_ok=True)

        if models_dir is not None:
            target_models = self.data_root / "models"
            if not target_models.exists() and not target_models.is_symlink():
                target_models.symlink_to(models_dir.resolve())

        self.socket_dir = _create_short_socket_dir(basetemp)
        self._socket_counter = 0
        self.network_helper_socket_path: Path = self.allocate_socket_path("nh.sock")
        self._pidns_shim_dir: Path | None = (
            _write_pidns_psutil_shim(self.bin_dir) if _has_mismatched_pid_namespace() else None
        )
        write_fake_journalctl(self.fake_journalctl_path, self.logs_dir)

        (self.api_port, api_sock), (self.caddy_port, caddy_sock) = _reserve_distinct_ports(2)
        self._reserved_port_sockets: dict[str, socket.socket | None] = {
            "api": api_sock,
            "caddy": caddy_sock,
        }
        self._gateway_credentials = generate_gateway_credentials(caddy_bin=None)
        basic_token = base64.b64encode(
            f"{self._gateway_credentials.username}:{self._gateway_credentials.password}".encode()
        ).decode("ascii")
        self._redacted_secrets: list[str] = [
            self._gateway_credentials.username,
            self._gateway_credentials.password,
            basic_token,
        ]
        self.processes: dict[str, ManagedProcess] = {}
        self._start_order: list[str] = []
        self._closed = False

    @property
    def api_url(self) -> str:
        """Loopback base URL of the native Station API."""
        return f"http://127.0.0.1:{self.api_port}"

    @property
    def caddy_url(self) -> str:
        """Loopback base URL of the native Caddy Station Gateway."""
        return f"http://127.0.0.1:{self.caddy_port}"

    @property
    def gateway_credentials(self) -> GatewayCredentials:
        """Per-run Station Gateway credentials (redacted in repr/str)."""
        return self._gateway_credentials

    @property
    def gateway_auth(self) -> tuple[str, str]:
        """``(username, password)`` tuple for authenticating against native Caddy."""
        return self._gateway_credentials.auth

    def http_client(
        self,
        *,
        via_caddy: bool = False,
        authenticated: bool = True,
        timeout: float = 10.0,
    ) -> httpx.Client:
        """Return a loopback ``httpx.Client`` with ``trust_env=False`` (ignores ambient proxies)."""
        base_url = self.caddy_url if via_caddy else self.api_url
        auth = self.gateway_auth if (via_caddy and authenticated) else None
        return httpx.Client(base_url=base_url, auth=auth, timeout=timeout, trust_env=False)

    def register_secret(self, value: str) -> None:
        """Register *value* so :meth:`format_logs` never prints it."""
        if value and value not in self._redacted_secrets:
            self._redacted_secrets.append(value)

    def _redact(self, text: str) -> str:
        redacted = text
        for secret in self._redacted_secrets:
            if secret:
                redacted = redacted.replace(secret, "<redacted>")
        return redacted

    def _scrub_log_files(self) -> None:
        """Redact every registered secret from kept on-disk log files in place."""
        if not self._redacted_secrets or not self.logs_dir.is_dir():
            return
        for log_file in self.logs_dir.glob("*.log"):
            if not log_file.is_file():
                continue
            with contextlib.suppress(OSError):
                original = log_file.read_text(encoding="utf-8", errors="replace")
                redacted = self._redact(original)
                if redacted != original:
                    log_file.write_text(redacted, encoding="utf-8")

    def release_port(self, name: Literal["api", "caddy"]) -> int:
        """Release the reserved TCP loopback socket for *name* right before server bind."""
        if name not in self._reserved_port_sockets:
            msg = f"Unknown reserved port {name!r}; expected 'api' or 'caddy'"
            raise ValueError(msg)
        sock = self._reserved_port_sockets[name]
        if sock is not None:
            self._reserved_port_sockets[name] = None
            with contextlib.suppress(OSError):
                sock.close()
        return self.api_port if name == "api" else self.caddy_port

    def _release_all_ports(self) -> None:
        for name in tuple(self._reserved_port_sockets):
            sock = self._reserved_port_sockets[name]
            if sock is not None:
                self._reserved_port_sockets[name] = None
                with contextlib.suppress(OSError):
                    sock.close()

    def allocate_socket_path(self, filename: str) -> Path:
        """Return a socket path inside :attr:`socket_dir`, validated ``<= 107`` bytes."""
        return _validate_socket_path(self.socket_dir / filename)

    def base_env(self, *, extra_env: Mapping[str, str] | None = None) -> dict[str, str]:
        """Build the Stage 2 native environment for child processes."""
        env = dict(os.environ)
        for key in _STRIPPED_ENV_VARS:
            env.pop(key, None)

        env.update(
            {
                "PYTHONUNBUFFERED": "1",
                "PYTHONPYCACHEPREFIX": str(self.pycache_dir),
                "OPENBLAS_NUM_THREADS": "1",
                "SILVASONIC_DATA_ROOT": str(self.data_root),
                "SILVASONIC_RUNTIME_PATH": str(self.runtime_path),
                "SILVASONIC_CONTROLLER_MODE": "native",
                "SILVASONIC_HEALTH_HTTP_ENABLED": "false",
                "SILVASONIC_REDIS_URL": "",
                "SILVASONIC_DEVELOPMENT_MODE": "false",
                "SILVASONIC_LOG_SOURCE": "journald",
                "SILVASONIC_JOURNALCTL_BIN": str(self.fake_journalctl_path),
                "SILVASONIC_WORKER_MARKER_REQUIRED": "true",
                "SILVASONIC_CONFIG_DIR": str(self.repo_root / "config"),
                "SILVASONIC_API_CONTRACT_PATH": str(
                    self.repo_root / "docs" / "api" / "openapi.yaml"
                ),
                "SILVASONIC_RELEASE_VERSION": self.release_version,
                "SILVASONIC_API_HOST": "127.0.0.1",
                "SILVASONIC_API_PORT": str(self.api_port),
                "SILVASONIC_API_TRUSTED_PROXIES": "127.0.0.1,::1",
                "SILVASONIC_NETWORK_HELPER_SOCKET": str(self.network_helper_socket_path),
                "SILVASONIC_HEARTBEAT_INTERVAL_S": "2.0",
                "SILVASONIC_RECONCILE_INTERVAL_S": "0.5",
            }
        )
        if self._pidns_shim_dir is not None:
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                f"{self._pidns_shim_dir}{os.pathsep}{existing_pp}"
                if existing_pp
                else str(self._pidns_shim_dir)
            )
        if extra_env:
            env.update(extra_env)
        return env

    def migrate_database(self) -> db_migrate.MigrationResult:
        """Create or migrate ``<data_root>/database/silvasonic.db`` to the current schema."""
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        return db_migrate.run(self.database_path)

    def enable_worker_marker(self, worker: str) -> Path:
        """Create the presence-only activation marker ``<data_root>/config/modules/<w>.enabled``."""
        marker = self.data_root / "config" / "modules" / f"{worker}.enabled"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("", encoding="utf-8")
        return marker

    def disable_worker_marker(self, worker: str) -> None:
        """Remove ``<data_root>/config/modules/<worker>.enabled`` if present."""
        marker = self.data_root / "config" / "modules" / f"{worker}.enabled"
        with contextlib.suppress(FileNotFoundError):
            marker.unlink()

    def write_credential(
        self,
        name: str,
        value: str,
        *,
        dir_name: str = "credentials",
    ) -> Path:
        """Write a systemd-style ``LoadCredential`` file (mode 0600) and return its directory."""
        cred_dir = self.root / dir_name
        cred_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(cred_dir, 0o700)
        cred_file = cred_dir / name
        fd = os.open(cred_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, value.encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(cred_file, stat.S_IRUSR | stat.S_IWUSR)
        self.register_secret(value)
        return cred_dir

    def start_command(
        self,
        name: str,
        argv: Sequence[str],
        *,
        service: str | None = None,
        instance_id: str | None = None,
        systemd_unit: str | None = None,
        extra_env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        with_notify: bool = True,
    ) -> ManagedProcess:
        """Start an arbitrary native command in its own process group with logs and notify."""
        if name in self.processes and self.processes[name].is_running:
            msg = f"Managed process {name!r} is already running"
            raise RuntimeError(msg)

        resolved_service = service or name
        resolved_instance = instance_id or resolved_service
        resolved_unit = systemd_unit or systemd_unit_for(
            resolved_service, instance_id=resolved_instance
        )

        notify: NotifySocketReceiver | None = None
        env = self.base_env(extra_env=extra_env)
        if with_notify:
            sock_path = self.allocate_socket_path(f"n{self._socket_counter}.sock")
            self._socket_counter += 1
            notify = NotifySocketReceiver(sock_path)
            env["NOTIFY_SOCKET"] = str(notify.path)

        stdout_path = self.logs_dir / f"{resolved_unit}.stdout.log"
        stderr_path = self.logs_dir / f"{resolved_unit}.stderr.log"
        stdout_fh = stdout_path.open("wb")
        stderr_fh = stderr_path.open("wb")
        try:
            proc = subprocess.Popen(
                list(argv),
                env=env,
                cwd=str(cwd or self.repo_root),
                stdout=stdout_fh,
                stderr=stderr_fh,
                start_new_session=True,
            )
        except BaseException:
            stdout_fh.close()
            stderr_fh.close()
            if notify is not None:
                notify.close()
            raise

        managed = ManagedProcess(
            name=name,
            service=resolved_service,
            instance_id=resolved_instance,
            systemd_unit=resolved_unit,
            proc=proc,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            stdout_fh=stdout_fh,
            stderr_fh=stderr_fh,
            status_path=self.runtime_path / resolved_instance / STATUS_FILE,
            notify=notify,
            redact_fn=self._redact,
        )
        self.processes[name] = managed
        if name in self._start_order:
            self._start_order.remove(name)
        self._start_order.append(name)
        return managed

    def start_service(
        self,
        service: str,
        *,
        extra_env: Mapping[str, str] | None = None,
        wait_ready: bool = True,
        ready_timeout: float = 20.0,
        api_writes: bool = False,
    ) -> ManagedProcess:
        """Start one native Python station service and optionally wait for readiness."""
        module = PYTHON_SERVICE_MODULES.get(service)
        if module is None:
            valid = ", ".join(sorted(PYTHON_SERVICE_MODULES))
            msg = f"Unknown Python service {service!r}; expected one of: {valid}"
            raise ValueError(msg)

        if service in _DB_CLIENT_SERVICES and not self.database_path.is_file():
            self.migrate_database()

        service_env: dict[str, str] = {}
        if service == "api":
            service_env["SILVASONIC_API_WRITES_ENABLED"] = "true" if api_writes else "false"
        elif service == "fleet-agent":
            service_env["SILVASONIC_FLEET_STATION_API_URL"] = self.api_url
        if extra_env:
            service_env.update(extra_env)

        if service == "api":
            self.release_port("api")

        proc = self.start_command(
            service,
            [sys.executable, "-m", module],
            service=service,
            instance_id=service,
            extra_env=service_env,
        )
        if wait_ready:
            proc.wait_for_notify("READY=1", timeout=ready_timeout)
            if service == "api":
                wait_for_http(
                    "127.0.0.1",
                    self.api_port,
                    path="/api/v1/health",
                    timeout=min(ready_timeout, 15.0),
                    poll_interval=0.1,
                )
        return proc

    def start_recorder(
        self,
        *,
        instance_id: str = "smoke-rec-0001",
        workspace_name: str = "smoke-rec-0001",
        config: RecorderConfig | None = None,
        sysfs_root: Path | None = None,
        mock_source: bool = True,
        mock_file: Path | None = None,
        fast_mock: bool = False,
        poll_interval_ms: int = 100,
        oneshot_segments: int | None = None,
        segment_duration_s: int = 2,
        extra_env: Mapping[str, str] | None = None,
        wait_ready: bool = True,
        ready_timeout: float = 15.0,
    ) -> ManagedProcess:
        """Start the native Rust ``silvasonic-recorder`` binary against this harness."""
        binary = find_recorder_binary()
        if binary is None:
            reason = (
                "Native silvasonic-recorder binary not built "
                "(build with `cargo build -p silvasonic-recorder` or set SILVASONIC_RECORDER_BIN)"
            )
            if is_native_tools_required() or os.environ.get("SILVASONIC_BUILT_SERVICES"):
                pytest.fail(reason)
            pytest.skip(reason)

        resolved_sysfs = sysfs_root or (self.root / "sysfs")
        if config is None:
            create_test_sysfs_usb_card(resolved_sysfs)
            cfg = make_test_recorder_config(
                instance_id=instance_id,
                workspace_name=workspace_name,
                segment_duration_s=segment_duration_s,
            )
            config_path = write_recorder_config(self.data_root, cfg)
        else:
            config_path = write_recorder_config(self.data_root, config)
            instance_id = config.instance_id

        rec_env: dict[str, str] = {
            "SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS": str(poll_interval_ms),
            "SILVASONIC_RECORDER_TEST_SYSFS_ROOT": str(resolved_sysfs),
        }
        if mock_source:
            rec_env["SILVASONIC_RECORDER_TEST_MOCK_SOURCE"] = "1"
        if mock_file is not None:
            rec_env["SILVASONIC_RECORDER_TEST_MOCK_FILE"] = str(mock_file)
        if fast_mock:
            rec_env["SILVASONIC_RECORDER_TEST_FAST_MOCK"] = "1"
        if oneshot_segments is not None:
            rec_env["SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS"] = str(oneshot_segments)
        if extra_env:
            rec_env.update(extra_env)

        proc = self.start_command(
            f"recorder@{instance_id}",
            [
                str(binary),
                "run",
                "--instance",
                instance_id,
                "--config",
                str(config_path),
            ],
            service="recorder",
            instance_id=instance_id,
            systemd_unit=f"silvasonic-recorder@{instance_id}.service",
            extra_env=rec_env,
        )
        if wait_ready:
            proc.wait_for_notify("READY=1", timeout=ready_timeout)
        return proc

    def render_caddyfile(
        self,
        *,
        web_root: Path | None = None,
        admin_off: bool = False,
        output_path: Path | None = None,
        caddy_version: tuple[int, int, int] | None = None,
    ) -> Path:
        """Render the Stage 2 Caddyfile into this harness's temporary directory."""
        template = self.repo_root / STAGE2_CADDYFILE_RELATIVE
        if web_root is None:
            built_web = self.repo_root / "web" / "build"
            if built_web.is_dir():
                resolved_web = built_web
            else:
                resolved_web = self.root / "web"
                resolved_web.mkdir(parents=True, exist_ok=True)
        else:
            resolved_web = web_root

        admin_sock = None if admin_off else self.allocate_socket_path("ca.sock")
        target = output_path or self.caddyfile_path
        return render_native_caddyfile(
            template,
            target,
            api_port=self.api_port,
            web_root=resolved_web,
            admin_socket=admin_sock,
            bind_host="127.0.0.1",
            caddy_version=caddy_version,
        )

    def start_caddy(
        self,
        *,
        web_root: Path | None = None,
        admin_off: bool = False,
        extra_env: Mapping[str, str] | None = None,
        wait_ready: bool = True,
        ready_timeout: float = 15.0,
    ) -> ManagedProcess:
        """Start native ``caddy`` rendering the Stage 2 Caddyfile on loopback."""
        caddy_bin = require_caddy_binary()
        if self._gateway_credentials.password_hash is None:
            pw_hash = _hash_gateway_password(caddy_bin, self._gateway_credentials.password)
            self._gateway_credentials = GatewayCredentials(
                username=self._gateway_credentials.username,
                password=self._gateway_credentials.password,
                password_hash=pw_hash,
            )
            self.register_secret(pw_hash)

        assert self._gateway_credentials.password_hash is not None
        caddyfile = self.render_caddyfile(
            web_root=web_root,
            admin_off=admin_off,
            caddy_version=_detect_caddy_version(caddy_bin),
        )
        caddy_env: dict[str, str] = {
            "SILVASONIC_GATEWAY_ADDRESS": f":{self.caddy_port}",
            "SILVASONIC_GATEWAY_USER": self._gateway_credentials.username,
            "SILVASONIC_GATEWAY_PASSWORD_HASH": self._gateway_credentials.password_hash,
            "XDG_DATA_HOME": str(self.root / "caddy-data"),
            "XDG_CONFIG_HOME": str(self.root / "caddy-config"),
        }
        if extra_env:
            caddy_env.update(extra_env)

        self.release_port("caddy")
        proc = self.start_command(
            "caddy",
            [
                str(caddy_bin),
                "run",
                "--config",
                str(caddyfile),
                "--adapter",
                "caddyfile",
            ],
            service="caddy",
            instance_id="caddy",
            systemd_unit="caddy.service",
            extra_env=caddy_env,
            with_notify=False,
        )
        if wait_ready:
            self._wait_for_caddy_http(proc, timeout=ready_timeout)
        return proc

    def _wait_for_caddy_http(self, proc: ManagedProcess, *, timeout: float) -> None:
        """Poll native Caddy until it answers HTTP (401/200/etc.) or exits early."""
        deadline = time.monotonic() + timeout
        url = f"{self.caddy_url}/"
        while time.monotonic() < deadline:
            if (rc := proc.returncode) is not None:
                msg = f"caddy exited early (rc={rc}):\n{proc.logs()}"
                raise RuntimeError(msg)
            try:
                resp = httpx.get(url, timeout=2.0, trust_env=False)
                if resp.status_code < 500:
                    return
            except httpx.HTTPError:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.1, remaining))
        msg = f"caddy on {url} did not become ready within {timeout:.1f}s:\n{proc.logs()}"
        raise TimeoutError(msg)

    def wait_for_status(
        self,
        instance_id: str,
        *,
        timeout: float = 15.0,
        poll_interval: float = 0.1,
        predicate: Callable[[HeartbeatPayload], bool] | None = None,
    ) -> HeartbeatPayload:
        """Poll ``<runtime_path>/<instance_id>/status.json`` until valid and matching predicate."""
        status_path = self.runtime_path / instance_id / STATUS_FILE
        deadline = time.monotonic() + timeout
        last_raw: str | None = None
        while time.monotonic() < deadline:
            if status_path.is_file():
                with contextlib.suppress(OSError):
                    last_raw = status_path.read_text(encoding="utf-8", errors="replace")
                try:
                    beat = HeartbeatPayload.model_validate_json(status_path.read_bytes())
                except Exception:
                    beat = None
                if beat is not None and (predicate is None or predicate(beat)):
                    return beat
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(poll_interval, remaining))
        msg = (
            f"Timed out after {timeout:.1f}s waiting for {status_path}; "
            f"last_raw={last_raw!r}\n{self.format_logs()}"
        )
        raise TimeoutError(msg)

    def format_logs(self) -> str:
        """Return redacted stdout/stderr logs for every managed process."""
        blocks = [
            self.processes[name].logs() for name in self._start_order if name in self.processes
        ]
        return "\n".join(blocks)

    def stop_service(self, name: str, *, timeout: float = 5.0) -> int:
        """Stop one managed process by *name* and return its exit code."""
        proc = self.processes[name]
        return proc.stop(timeout=timeout)

    def close(
        self,
        *,
        keep_logs: bool = False,
        print_logs: bool = False,
        timeout: float = 5.0,
    ) -> None:
        """Stop all managed process groups, print logs on failure, and remove temporary files."""
        if self._closed:
            return
        self._closed = True

        leaked_pgids: list[int] = []
        try:
            for name in reversed(self._start_order):
                proc = self.processes.get(name)
                if proc is None:
                    continue
                proc.stop(timeout=timeout)
                if _process_group_alive(proc.pgid):
                    leaked_pgids.append(proc.pgid)

            if keep_logs:
                self._scrub_log_files()

            if print_logs:
                formatted = self.format_logs()
                if formatted.strip():
                    print(formatted, file=sys.stderr)
        finally:
            self._release_all_ports()
            shutil.rmtree(self.socket_dir, ignore_errors=True)
            if not keep_logs:
                shutil.rmtree(self.root, ignore_errors=True)

        if leaked_pgids:
            msg = f"NativeStationHarness teardown left surviving process groups: {leaked_pgids}"
            raise RuntimeError(msg)

    def __enter__(self) -> NativeStationHarness:
        """Enter the harness context manager."""
        return self

    def __exit__(self, exc_type: object, _exc_val: object, _exc_tb: object) -> None:
        """Stop all services, preserving/printing logs only when exiting on an exception."""
        failed = exc_type is not None
        self.close(keep_logs=failed, print_logs=failed)


@pytest.fixture
def native_station(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[NativeStationHarness]:
    """Yield an isolated :class:`NativeStationHarness` with automatic leak-free teardown.

    Keeps and prints redacted service logs only when the test fails, and removes
    all harness directories when the test passes.
    """
    failed_before = request.session.testsfailed
    harness = NativeStationHarness(
        tmp_path / "station",
        basetemp=tmp_path_factory.getbasetemp(),
    )
    try:
        yield harness
    finally:
        failed = request.session.testsfailed > failed_before
        harness.close(keep_logs=failed, print_logs=failed)
