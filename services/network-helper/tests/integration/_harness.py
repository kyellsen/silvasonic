"""Process harness for black-box integration testing of network-helper (ADR-0059).

Starts the helper binary from ``SILVASONIC_NETWORK_HELPER_BIN`` (defaulting to
``[sys.executable, "-m", "silvasonic.network_helper"]``) and interacts with it
strictly from outside: Unix socket, environment, on-disk files, signals,
``NOTIFY_SOCKET``, and D-Bus.  Imports nothing from ``silvasonic.network_helper``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pwd
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import pytest

REPO_ROOT: Final = Path(__file__).resolve().parents[4]
CONTRACTS_DIR: Final = REPO_ROOT / "contracts" / "network-helper"
MESSAGES_DIR: Final = CONTRACTS_DIR / "messages"
WIRE_VECTORS_PATH: Final = CONTRACTS_DIR / "examples" / "wire_vectors.json"

#: Environment variable selecting an alternate helper executable (e.g. Rust binary).
HELPER_BIN_ENV: Final = "SILVASONIC_NETWORK_HELPER_BIN"

#: Linux AF_UNIX sun_path ceiling is 108 bytes (including NUL); stay well below it.
MAX_SOCKET_PATH_BYTES: Final = 100


def make_short_clone_dir(prefix: str = "nh-") -> Path:
    """Create a short temporary directory strictly beneath this clone's ``.tmp/``."""
    tmp_root = REPO_ROOT / ".tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    created = Path(tempfile.mkdtemp(prefix=prefix, dir=tmp_root))
    sample = created / "network-helper.sock"
    assert len(str(sample).encode("utf-8")) <= MAX_SOCKET_PATH_BYTES, (
        f"Socket path too long ({len(str(sample).encode('utf-8'))} B): {sample}"
    )
    return created


def python_helper_command() -> list[str]:
    """Return the command vector for the Python network-helper implementation."""
    return [sys.executable, "-m", "silvasonic.network_helper"]


def find_rust_network_helper_binary(repo_root: Path | None = None) -> Path | None:
    """Locate the native Rust ``silvasonic-network-helper`` binary.

    Search order:
    1. ``SILVASONIC_NETWORK_HELPER_BIN`` when set (never falls through if invalid).
    2. ``<repo_root>/target/debug/silvasonic-network-helper``.
    3. ``<repo_root>/target/release/silvasonic-network-helper``.
    4. ``silvasonic-network-helper`` on ``PATH``.
    """
    override = os.environ.get(HELPER_BIN_ENV, "").strip()
    if override:
        candidate = Path(override)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
        return None
    root = REPO_ROOT if repo_root is None else repo_root
    for rel in (
        "target/debug/silvasonic-network-helper",
        "target/release/silvasonic-network-helper",
    ):
        candidate = root / rel
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    on_path = shutil.which("silvasonic-network-helper")
    return Path(on_path) if on_path else None


def is_native_helper_required() -> bool:
    """Return True when CI demands hard failures instead of skipping a missing Rust binary."""
    return (
        os.environ.get("SILVASONIC_REQUIRE_NATIVE_TOOLS", "").strip().lower()
        in ("1", "true", "yes")
        or bool(os.environ.get("SILVASONIC_BUILT_SERVICES", "").strip())
        or os.environ.get("CI", "").strip().lower() == "true"
    )


def require_rust_network_helper_binary(repo_root: Path | None = None) -> Path:
    """Return the Rust ``silvasonic-network-helper`` binary, skipping locally or failing in CI."""
    override = os.environ.get(HELPER_BIN_ENV, "").strip()
    if override:
        candidate = Path(override)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
        pytest.fail(f"{HELPER_BIN_ENV} points to a missing or non-executable file: {override}")
    binary = find_rust_network_helper_binary(repo_root=repo_root)
    if binary is None:
        message = (
            "Native silvasonic-network-helper binary not built "
            "(build with `cargo build -p silvasonic-network-helper` or set "
            f"{HELPER_BIN_ENV})"
        )
        if is_native_helper_required():
            pytest.fail(message)
        pytest.skip(message)
    return binary


def helper_command() -> list[str]:
    """Resolve the network-helper command from ``SILVASONIC_NETWORK_HELPER_BIN`` or Python."""
    override = os.environ.get(HELPER_BIN_ENV, "").strip()
    if override:
        if Path(override).exists():
            return [override]
        return shlex.split(override)
    return python_helper_command()


def _pythonpath_for_subprocess() -> str:
    parts = [
        str(REPO_ROOT / "packages" / "core" / "src"),
        str(REPO_ROOT / "services" / "network-helper" / "src"),
    ]
    # Preserve any extra PYTHONPATH entry (e.g. dbus_fast wheel dir in workpack sandboxes)
    # without leaking unrelated site paths or host env vars.
    existing = os.environ.get("PYTHONPATH", "")
    for item in existing.split(":"):
        if item and item not in parts:
            parts.append(item)
    return ":".join(parts)


def build_helper_env(
    *,
    socket_path: Path,
    state_dir: Path,
    state_path: Path | None = None,
    dbus_address: str,
    notify_socket: str | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build a clean, isolated environment for the helper subprocess."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("SILVASONIC_", "DBUS_"))
        and k not in ("NOTIFY_SOCKET", "WATCHDOG_USEC")
    }
    env["PYTHONPATH"] = _pythonpath_for_subprocess()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["SILVASONIC_DEVELOPMENT_MODE"] = "false"
    env["SILVASONIC_NETWORK_HELPER_SOCKET"] = str(socket_path)
    env["SILVASONIC_NETWORK_HELPER_SOCKET_MODE"] = "0660"
    env["SILVASONIC_NETWORK_HELPER_STATE_DIR"] = str(state_dir)
    env["SILVASONIC_NETWORK_HELPER_STATE_PATH"] = str(
        state_path if state_path is not None else state_dir / "last_trial.json"
    )
    env["SILVASONIC_NETWORK_HELPER_ALLOWED_USERS"] = pwd.getpwuid(os.getuid()).pw_name
    env["DBUS_SYSTEM_BUS_ADDRESS"] = dbus_address
    if notify_socket is not None:
        env["NOTIFY_SOCKET"] = notify_socket
    if extra:
        env.update(extra)
    return env


def load_golden(name: str) -> dict[str, Any]:
    """Load one golden message JSON file from ``contracts/network-helper/messages/``."""
    data: dict[str, Any] = json.loads((MESSAGES_DIR / f"{name}.json").read_text(encoding="utf-8"))
    return data


def load_wire_vectors() -> dict[str, Any]:
    """Load ``contracts/network-helper/examples/wire_vectors.json``."""
    data: dict[str, Any] = json.loads(WIRE_VECTORS_PATH.read_text(encoding="utf-8"))
    return data


def build_case_request_bytes(case: dict[str, Any]) -> bytes:
    """Materialize raw request bytes for one case in ``wire_vectors.json``."""
    if "request_hex" in case:
        return bytes.fromhex(case["request_hex"])
    if "request_text" in case:
        return str(case["request_text"]).encode("utf-8")
    if "request_padded_json" in case:
        spec = case["request_padded_json"]
        compact = json.dumps(spec["payload"], separators=(",", ":")).encode("utf-8")
        total = int(spec["total_bytes"])
        pad_len = total - len(compact) - 1
        assert pad_len >= 0
        return compact + (b" " * pad_len) + b"\n"
    if "request_many_unknown_fields" in case:
        spec = case["request_many_unknown_fields"]
        payload: dict[str, Any] = {
            "v": 1,
            "id": spec["id"],
            "op": spec["op"],
            "args": {},
        }
        for idx in range(int(spec["count"])):
            payload[f"k{idx}"] = 1
        return json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n"
    if "request_repeated" in case:
        spec = case["request_repeated"]
        text = str(spec["text"]) * int(spec["count"]) + str(spec.get("suffix", ""))
        return text.encode("utf-8")
    raise AssertionError(f"Case {case['name']!r} has no request bytes specification")


@dataclass
class HelperResult:
    """Captured stdout, stderr, exit code, and sd_notify datagrams of a stopped helper."""

    returncode: int
    stdout: str
    stderr: str
    datagrams: list[bytes]


class HelperProcess:
    """Runs the network helper as a real OS subprocess and talks to it over its Unix socket."""

    def __init__(
        self,
        *,
        work_dir: Path,
        dbus_address: str,
        extra_env: dict[str, str] | None = None,
        state_dir: Path | None = None,
        state_path: Path | None = None,
        socket_path: Path | None = None,
        command: Sequence[str] | None = None,
    ) -> None:
        self.work_dir = work_dir
        self.socket_path = socket_path or (work_dir / "helper.sock")
        self.state_dir = state_dir or (work_dir / "state")
        self.state_path = state_path or (self.state_dir / "last_trial.json")
        self.notify_path = str(work_dir / "n.sock")
        self.dbus_address = dbus_address
        self.extra_env = dict(extra_env or {})
        self._command = list(command) if command is not None else None
        self._notify_sock: socket.socket | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_path = work_dir / "helper.stdout.log"
        self._stderr_path = work_dir / "helper.stderr.log"
        self._stdout_file: Any | None = None
        self._stderr_file: Any | None = None
        self._argv: list[str] = []
        self.datagrams: list[bytes] = []

    @property
    def pid(self) -> int:
        assert self._proc is not None
        return self._proc.pid

    def cmdline_bytes(self) -> bytes | None:
        """Read ``/proc/<pid>/cmdline`` when ``/proc`` matches the current PID namespace."""
        self_proc = Path(f"/proc/{os.getpid()}/cmdline")
        if not self_proc.exists():
            return None
        target = Path(f"/proc/{self.pid}/cmdline")
        return target.read_bytes() if target.exists() else None

    @property
    def argv(self) -> list[str]:
        """The exact argument vector passed to ``subprocess.Popen``."""
        return list(self._argv)

    async def start(self, *, expect_ready: bool = True, timeout_s: float = 10.0) -> None:
        """Spawn the helper process and optionally wait for ``READY=1`` on ``NOTIFY_SOCKET``."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        nsock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        nsock.bind(self.notify_path)
        nsock.setblocking(False)
        self._notify_sock = nsock

        env = build_helper_env(
            socket_path=self.socket_path,
            state_dir=self.state_dir,
            state_path=self.state_path,
            dbus_address=self.dbus_address,
            notify_socket=self.notify_path,
            extra=self.extra_env,
        )
        self._stdout_file = self._stdout_path.open("w", encoding="utf-8")
        self._stderr_file = self._stderr_path.open("w", encoding="utf-8")
        self._argv = list(self._command) if self._command is not None else helper_command()
        self._proc = subprocess.Popen(
            self._argv,
            stdout=self._stdout_file,
            stderr=self._stderr_file,
            text=True,
            env=env,
        )
        if expect_ready:
            loop = asyncio.get_running_loop()
            try:
                msg = await asyncio.wait_for(loop.sock_recv(nsock, 1024), timeout=timeout_s)
            except TimeoutError:
                out, err = self._force_collect()
                msg_err = (
                    f"Helper did not emit READY=1 within {timeout_s}s; "
                    f"rc={self._proc.returncode if self._proc else None}, "
                    f"stdout={out!r}, stderr={err!r}"
                )
                raise AssertionError(msg_err) from None
            self.datagrams.append(msg)
            assert msg == b"READY=1", f"Expected READY=1, got {msg!r}"

    def _drain_notify(self) -> None:
        if self._notify_sock is None:
            return
        while True:
            try:
                self.datagrams.append(self._notify_sock.recv(1024))
            except BlockingIOError, OSError:
                break

    def _close_logs_and_read(self) -> tuple[str, str]:
        for handle in (self._stdout_file, self._stderr_file):
            if handle is not None:
                with contextlib.suppress(OSError):
                    handle.close()
        self._stdout_file = None
        self._stderr_file = None
        out = (
            self._stdout_path.read_text(encoding="utf-8", errors="replace")
            if self._stdout_path.exists()
            else ""
        )
        err = (
            self._stderr_path.read_text(encoding="utf-8", errors="replace")
            if self._stderr_path.exists()
            else ""
        )
        return out, err

    def _force_collect(self) -> tuple[str, str]:
        if self._proc is None:
            return self._close_logs_and_read()
        if self._proc.poll() is None:
            self._proc.kill()
        self._proc.wait(timeout=5.0)
        return self._close_logs_and_read()

    async def stop(self, *, sig: signal.Signals = signal.SIGTERM) -> HelperResult:
        """Send ``sig`` to the helper, wait for exit, and return captured output."""
        assert self._proc is not None
        if self._proc.poll() is None:
            self._proc.send_signal(sig)
        rc = await asyncio.to_thread(self._proc.wait, 10.0)
        stdout, stderr = self._close_logs_and_read()
        self._drain_notify()
        self.cleanup_notify()
        self._proc = None
        return HelperResult(
            returncode=rc,
            stdout=stdout,
            stderr=stderr,
            datagrams=list(self.datagrams),
        )

    async def wait_exit(self, timeout_s: float = 10.0) -> HelperResult:
        """Wait for a helper expected to exit on its own (e.g. startup config error)."""
        assert self._proc is not None
        rc = await asyncio.to_thread(self._proc.wait, timeout_s)
        stdout, stderr = self._close_logs_and_read()
        self._drain_notify()
        self.cleanup_notify()
        self._proc = None
        return HelperResult(
            returncode=rc,
            stdout=stdout,
            stderr=stderr,
            datagrams=list(self.datagrams),
        )

    def cleanup_notify(self) -> None:
        if self._notify_sock is not None:
            with contextlib.suppress(OSError):
                self._notify_sock.close()
            self._notify_sock = None
        with contextlib.suppress(OSError):
            Path(self.notify_path).unlink(missing_ok=True)

    async def send_raw(self, payload: bytes, *, timeout_s: float = 5.0) -> bytes:
        """Send raw bytes over a single Unix socket connection and read until EOF."""
        async with asyncio.timeout(timeout_s):
            reader, writer = await asyncio.open_unix_connection(str(self.socket_path))
            try:
                if payload:
                    with contextlib.suppress(OSError):
                        writer.write(payload)
                        await writer.drain()
                with contextlib.suppress(OSError):
                    writer.write_eof()
                try:
                    return await reader.read()
                except OSError:
                    return b""
            finally:
                with contextlib.suppress(OSError):
                    writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()

    async def send_without_eof(self, payload: bytes, *, timeout_s: float = 15.0) -> bytes:
        """Send bytes without closing the write half and wait for the helper to close."""
        async with asyncio.timeout(timeout_s):
            reader, writer = await asyncio.open_unix_connection(str(self.socket_path))
            try:
                if payload:
                    with contextlib.suppress(OSError):
                        writer.write(payload)
                        await writer.drain()
                try:
                    return await reader.read()
                except OSError:
                    return b""
            finally:
                with contextlib.suppress(OSError):
                    writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()

    async def call_op(
        self,
        op: str,
        args: dict[str, Any] | None = None,
        *,
        req_id: str | None = None,
        timeout_s: float = 5.0,
    ) -> dict[str, Any]:
        """Send a well-formed v1 request and parse the single-line JSON reply."""
        request_id = req_id or str(uuid.uuid4())
        body: dict[str, Any] = {
            "v": 1,
            "id": request_id,
            "op": op,
            "args": {} if args is None else args,
        }
        raw = json.dumps(body, separators=(",", ":")).encode("utf-8") + b"\n"
        reply_bytes = await self.send_raw(raw, timeout_s=timeout_s)
        assert reply_bytes.endswith(b"\n"), f"Reply missing newline: {reply_bytes!r}"
        assert reply_bytes.count(b"\n") == 1, f"Expected 1 line, got: {reply_bytes!r}"
        parsed: dict[str, Any] = json.loads(reply_bytes.decode("utf-8"))
        assert parsed["v"] == 1
        assert parsed["id"] == request_id
        return parsed


def remove_tree(path: Path) -> None:
    """Remove a temporary clone-local directory quietly."""
    shutil.rmtree(path, ignore_errors=True)
