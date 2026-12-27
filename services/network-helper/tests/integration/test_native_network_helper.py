"""Container-free integration tests for native network-helper daemon (ADR-0042, ADR-0059).

Boots the selected helper implementation (Python or Rust via ``helper_cmd``) as a
real subprocess with ``SILVASONIC_DEVELOPMENT_MODE=false``,
``SILVASONIC_NETWORK_HELPER_ALLOWED_USERS``, a nested socket directory emulating
``/run/silvasonic/network-helper/network-helper.sock``, and a real ``AF_UNIX``
``NOTIFY_SOCKET``.
"""

from __future__ import annotations

import json
import os
import pwd
import signal
import socket
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest


def _subprocess_env(extra: dict[str, str]) -> dict[str, str]:
    repo_root = Path(__file__).resolve().parents[4]
    pythonpath_parts = [
        str(repo_root / "packages" / "core" / "src"),
        str(repo_root / "services" / "network-helper" / "src"),
    ]
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("SILVASONIC_", "DBUS_"))
        and k not in ("NOTIFY_SOCKET", "WATCHDOG_USEC")
    }
    env["PYTHONPATH"] = ":".join(pythonpath_parts)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    # Guarantee no live system D-Bus call even on hosts where dbus_fast is installed (Rule 4).
    env["DBUS_SYSTEM_BUS_ADDRESS"] = "unix:path=/nonexistent-silvasonic-dbus-bus"
    env.update(extra)
    return env


def _recv_datagram(sock: socket.socket, timeout: float = 5.0) -> bytes:
    sock.settimeout(timeout)
    return sock.recv(1024)


def _drain_datagrams(sock: socket.socket) -> list[bytes]:
    received: list[bytes] = []
    sock.setblocking(False)
    try:
        while True:
            try:
                received.append(sock.recv(1024))
            except BlockingIOError:
                break
    finally:
        sock.setblocking(True)
    return received


@pytest.fixture
def short_tmp_dir() -> Iterator[Path]:
    """Short clone-local directory so nested AF_UNIX socket paths stay under 108 bytes."""
    tmp_root = Path.cwd() / ".tmp"
    tmp_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="nh-", dir=tmp_root) as raw_dir:
        yield Path(raw_dir)


@pytest.mark.integration
class TestNativeNetworkHelperSubprocess:
    """Real subprocess checks for ALLOWED_USERS, sd_notify, nested 0660 socket, and JSON logs."""

    def test_native_daemon_notifies_ready_serves_allowed_user_emits_json_and_stops(
        self, helper_cmd: list[str], short_tmp_dir: Path, tmp_path: Path
    ) -> None:
        current_user = pwd.getpwuid(os.getuid()).pw_name
        nested_dir = short_tmp_dir / "silvasonic" / "network-helper"
        nested_dir.mkdir(parents=True)
        os.chmod(nested_dir, 0o750)
        sock_path = nested_dir / "network-helper.sock"

        notify_path = str(short_tmp_dir / "n.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify_sock:
            notify_sock.bind(notify_path)

            env = _subprocess_env(
                {
                    "SILVASONIC_DEVELOPMENT_MODE": "false",
                    "SILVASONIC_NETWORK_HELPER_SOCKET": str(sock_path),
                    "SILVASONIC_NETWORK_HELPER_SOCKET_MODE": "0660",
                    "SILVASONIC_NETWORK_HELPER_ALLOWED_USERS": f" {current_user} ",
                    "SILVASONIC_NETWORK_HELPER_STATE_PATH": str(tmp_path / "last_trial.json"),
                    "NOTIFY_SOCKET": notify_path,
                }
            )
            proc = subprocess.Popen(
                helper_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            try:
                # 1. READY=1 arrives strictly after socket is bound, 0660, and accepting.
                assert _recv_datagram(notify_sock, timeout=10.0) == b"READY=1"
                assert sock_path.exists()
                assert stat.S_IMODE(os.stat(sock_path).st_mode) == 0o660
                assert stat.S_IMODE(os.stat(nested_dir).st_mode) == 0o750

                # 2. Immediately connect and send a status request over the Unix socket.
                req_id = str(uuid.uuid4())
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(5.0)
                    client.connect(str(sock_path))
                    client.sendall(
                        json.dumps({"v": 1, "id": req_id, "op": "status", "args": {}}).encode(
                            "utf-8"
                        )
                        + b"\n"
                    )
                    raw_reply = client.makefile("rb").readline()
                reply = json.loads(raw_reply)
                assert reply["v"] == 1
                assert reply["id"] == req_id
                # Peer passed SO_PEERCRED for the resolved username, and isolated D-Bus yields
                # networkmanager_unavailable without ever touching the host system bus.
                assert reply["ok"] is False
                assert reply["error"]["code"] == "networkmanager_unavailable"

                # 3. SIGTERM emits STOPPING=1 and unlinks the socket cleanly.
                proc.send_signal(signal.SIGTERM)
                assert _recv_datagram(notify_sock, timeout=5.0) == b"STOPPING=1"
                stdout, stderr = proc.communicate(timeout=5.0)
                assert proc.returncode == 0, f"stderr={stderr!r}"
                assert stderr == ""
                assert not sock_path.exists()

                # 4. Every stdout line is valid structured JSON for service=network-helper.
                lines = [line for line in stdout.splitlines() if line.strip()]
                assert len(lines) >= 2
                parsed = [json.loads(line) for line in lines]
                assert all(entry["service"] == "network-helper" for entry in parsed)
                events = [entry["event"] for entry in parsed]
                assert "network_helper.listening" in events
                assert "network_helper.stopped" in events
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)

    def test_unknown_allowed_user_exits_nonzero_with_json_error_and_never_binds_socket(
        self, helper_cmd: list[str], short_tmp_dir: Path, tmp_path: Path
    ) -> None:
        nested_dir = short_tmp_dir / "silvasonic" / "network-helper"
        nested_dir.mkdir(parents=True)
        os.chmod(nested_dir, 0o750)
        sock_path = nested_dir / "network-helper.sock"

        notify_path = str(short_tmp_dir / "n.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify_sock:
            notify_sock.bind(notify_path)

            env = _subprocess_env(
                {
                    "SILVASONIC_DEVELOPMENT_MODE": "false",
                    "SILVASONIC_NETWORK_HELPER_SOCKET": str(sock_path),
                    "SILVASONIC_NETWORK_HELPER_ALLOWED_USERS": "silvasonic_unknown_user_404",
                    "SILVASONIC_NETWORK_HELPER_STATE_PATH": str(tmp_path / "last_trial.json"),
                    "NOTIFY_SOCKET": notify_path,
                }
            )
            result = subprocess.run(
                helper_cmd,
                capture_output=True,
                text=True,
                env=env,
                timeout=10.0,
                check=False,
            )

            assert result.returncode != 0
            assert result.stderr == ""
            assert not sock_path.exists()
            assert _drain_datagrams(notify_sock) == []

            lines = [line for line in result.stdout.splitlines() if line.strip()]
            assert lines, "Expected structured JSON error line on stdout"
            parsed = [json.loads(line) for line in lines]
            assert any(
                entry.get("service") == "network-helper"
                and entry.get("event") == "network_helper.unknown_allowed_user"
                and entry.get("username") == "silvasonic_unknown_user_404"
                for entry in parsed
            )

    def test_subprocess_env_isolates_system_dbus_to_dead_socket(self) -> None:
        """L5: subprocess env forces DBUS_SYSTEM_BUS_ADDRESS to a dead socket (Rule 4)."""
        env = _subprocess_env({})
        addr = env.get("DBUS_SYSTEM_BUS_ADDRESS", "")
        assert addr.startswith("unix:path=")
        bus_path = Path(addr.removeprefix("unix:path="))
        assert not bus_path.exists()

    @pytest.mark.skipif(os.getuid() == 0, reason="requires non-root caller to differ from root")
    def test_allowed_users_root_rejects_non_root_peer_differing_from_default_self_uid(
        self, helper_cmd: list[str], short_tmp_dir: Path, tmp_path: Path
    ) -> None:
        """L5: ALLOWED_USERS=root resolves uid 0 and rejects a non-root caller via SO_PEERCRED."""
        nested_dir = short_tmp_dir / "silvasonic" / "network-helper"
        nested_dir.mkdir(parents=True)
        os.chmod(nested_dir, 0o750)
        sock_path = nested_dir / "network-helper.sock"

        notify_path = str(short_tmp_dir / "n.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify_sock:
            notify_sock.bind(notify_path)

            env = _subprocess_env(
                {
                    "SILVASONIC_DEVELOPMENT_MODE": "false",
                    "SILVASONIC_NETWORK_HELPER_SOCKET": str(sock_path),
                    "SILVASONIC_NETWORK_HELPER_SOCKET_MODE": "0660",
                    "SILVASONIC_NETWORK_HELPER_ALLOWED_USERS": "root",
                    "SILVASONIC_NETWORK_HELPER_STATE_PATH": str(tmp_path / "last_trial.json"),
                    "NOTIFY_SOCKET": notify_path,
                }
            )
            proc = subprocess.Popen(
                helper_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            try:
                assert _recv_datagram(notify_sock, timeout=10.0) == b"READY=1"
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(5.0)
                    client.connect(str(sock_path))
                    try:
                        client.sendall(
                            json.dumps(
                                {"v": 1, "id": str(uuid.uuid4()), "op": "status", "args": {}}
                            ).encode("utf-8")
                            + b"\n"
                        )
                        assert client.recv(1024) == b""
                    except ConnectionError:
                        pass

                proc.send_signal(signal.SIGTERM)
                assert _recv_datagram(notify_sock, timeout=5.0) == b"STOPPING=1"
                stdout, stderr = proc.communicate(timeout=5.0)
                assert proc.returncode == 0, f"stderr={stderr!r}"
                parsed = [json.loads(line) for line in stdout.splitlines() if line.strip()]
                assert any(entry.get("event") == "network_helper.peer_rejected" for entry in parsed)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)

    def test_non_utf8_env_vars_never_panic_startup(
        self, helper_cmd: list[str], short_tmp_dir: Path, tmp_path: Path
    ) -> None:
        """M5: unrelated non-UTF-8 env var is ignored; invalid-UTF-8 helper var exits 1 JSON."""
        current_user = pwd.getpwuid(os.getuid()).pw_name
        nested_dir = short_tmp_dir / "silvasonic" / "network-helper"
        nested_dir.mkdir(parents=True)
        os.chmod(nested_dir, 0o750)
        sock_path = nested_dir / "network-helper.sock"
        notify_path = str(short_tmp_dir / "n.sock")
        non_utf8 = os.fsdecode(b"a\xff")

        # 1. Unrelated non-UTF-8 variable must not disrupt startup at all.
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify_sock:
            notify_sock.bind(notify_path)
            env = _subprocess_env(
                {
                    "SILVASONIC_DEVELOPMENT_MODE": "false",
                    "SILVASONIC_NETWORK_HELPER_SOCKET": str(sock_path),
                    "SILVASONIC_NETWORK_HELPER_SOCKET_MODE": "0660",
                    "SILVASONIC_NETWORK_HELPER_ALLOWED_USERS": current_user,
                    "SILVASONIC_NETWORK_HELPER_STATE_PATH": str(tmp_path / "last_trial.json"),
                    "NOTIFY_SOCKET": notify_path,
                    "UNRELATED_BAD_UTF8": non_utf8,
                }
            )
            proc = subprocess.Popen(
                helper_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            try:
                assert _recv_datagram(notify_sock, timeout=10.0) == b"READY=1"
                proc.send_signal(signal.SIGTERM)
                assert _recv_datagram(notify_sock, timeout=5.0) == b"STOPPING=1"
                _stdout, stderr = proc.communicate(timeout=5.0)
                assert proc.returncode == 0, f"stderr={stderr!r}"
                assert stderr == ""
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)

        # 2. Non-UTF-8 value on one of our own vars exits 1 with JSON invalid_config, empty stderr.
        bad_env = _subprocess_env(
            {
                "SILVASONIC_DEVELOPMENT_MODE": "false",
                "SILVASONIC_NETWORK_HELPER_SOCKET": str(sock_path),
                "SILVASONIC_NETWORK_HELPER_STATE_PATH": str(tmp_path / "last_trial.json"),
                "SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S": non_utf8,
            }
        )
        res = subprocess.run(
            helper_cmd,
            capture_output=True,
            text=True,
            env=bad_env,
            timeout=10.0,
            check=False,
        )
        assert res.returncode == 1, f"rc={res.returncode}, stderr={res.stderr!r}"
        assert res.stderr == ""
        parsed = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
        assert any(
            entry.get("service") == "network-helper"
            and entry.get("event") == "network_helper.invalid_config"
            for entry in parsed
        )
