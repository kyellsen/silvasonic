"""Unit tests for UnixSocketServer, SO_PEERCRED verification, and daemon entrypoint."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import stat
import tempfile
import uuid
from pathlib import Path

import pytest
from silvasonic.core.schemas import network
from silvasonic.network_helper.__main__ import HelperConfig, run_daemon
from silvasonic.network_helper.backend import InMemoryNetworkManagerBackend
from silvasonic.network_helper.server import PeerCredentials, PeerPolicy, UnixSocketServer
from silvasonic.network_helper.service import NetworkHelperService


def _short_socket_path() -> tuple[Path, Path]:
    directory = Path(tempfile.mkdtemp(prefix="nh-srv-"))
    return directory, directory / "helper.sock"


@pytest.mark.unit
class TestPeerPolicy:
    """UID/GID allowlist behavior for SO_PEERCRED."""

    def test_default_policy_allows_current_uid_only(self) -> None:
        policy = PeerPolicy()
        assert policy.is_allowed(PeerCredentials(pid=1, uid=os.getuid(), gid=os.getgid()))
        assert not policy.is_allowed(PeerCredentials(pid=1, uid=os.getuid() + 1, gid=os.getgid()))

    def test_explicit_uid_and_gid_allowlists(self) -> None:
        policy = PeerPolicy(allowed_uids=frozenset({1000}), allowed_gids=frozenset({2000}))
        assert policy.is_allowed(PeerCredentials(pid=1, uid=1000, gid=2000))
        assert not policy.is_allowed(PeerCredentials(pid=1, uid=1001, gid=2000))
        assert not policy.is_allowed(PeerCredentials(pid=1, uid=1000, gid=2001))


@pytest.mark.unit
class TestUnixSocketServer:
    """Real Unix socket tests for SO_PEERCRED, permissions, and message size limits."""

    async def test_socket_accepts_authorized_peer_and_sets_mode(self) -> None:
        directory, sock_path = _short_socket_path()
        service = NetworkHelperService(InMemoryNetworkManagerBackend())
        server = UnixSocketServer(sock_path, service, socket_mode=0o660)
        try:
            await server.start()
            mode = stat.S_IMODE(os.stat(sock_path).st_mode)
            assert mode == 0o660

            reader, writer = await asyncio.open_unix_connection(str(sock_path))
            req_id = str(uuid.uuid4())
            writer.write(
                json.dumps({"v": 1, "id": req_id, "op": "status", "args": {}}).encode() + b"\n"
            )
            await writer.drain()
            line = await reader.readuntil(b"\n")
            writer.close()
            await writer.wait_closed()

            reply = json.loads(line)
            assert reply["ok"] is True
            assert reply["id"] == req_id
        finally:
            await server.stop()
            assert not sock_path.exists()
            shutil.rmtree(directory, ignore_errors=True)

    async def test_socket_rejects_unauthorized_peer_via_so_peercred(self) -> None:
        directory, sock_path = _short_socket_path()
        service = NetworkHelperService(InMemoryNetworkManagerBackend())
        server = UnixSocketServer(
            sock_path,
            service,
            peer_policy=PeerPolicy(allowed_uids=frozenset({os.getuid() + 9999})),
        )
        try:
            await server.start()
            reader, writer = await asyncio.open_unix_connection(str(sock_path))
            writer.write(
                b'{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e01","op":"status","args":{}}\n'
            )
            try:
                await writer.drain()
                data = await reader.read()
                assert data == b""
            except ConnectionError:
                pass  # peer closed immediately upon SO_PEERCRED rejection
            finally:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()
        finally:
            await server.stop()
            shutil.rmtree(directory, ignore_errors=True)

    async def test_oversized_request_returns_unreadable_error(self) -> None:
        directory, sock_path = _short_socket_path()
        service = NetworkHelperService(InMemoryNetworkManagerBackend())
        server = UnixSocketServer(sock_path, service)
        try:
            await server.start()
            reader, writer = await asyncio.open_unix_connection(str(sock_path))
            writer.write(b"x" * (network.MAX_MESSAGE_BYTES + 128) + b"\n")
            await writer.drain()
            line = await reader.readuntil(b"\n")
            writer.close()
            await writer.wait_closed()

            reply = json.loads(line)
            assert reply == network.golden_message("unreadable.error")
        finally:
            await server.stop()
            shutil.rmtree(directory, ignore_errors=True)


@pytest.mark.unit
class TestDaemonEntrypoint:
    """Environment configuration and graceful shutdown of run_daemon."""

    def test_helper_config_from_env(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        sock = tmp_path / "nh.sock"
        state = tmp_path / "trial.json"
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_SOCKET", str(sock))
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_SOCKET_MODE", "0600")
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS", "0, 1000")
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS", "1000")
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_STATE_PATH", str(state))
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S", "45")

        cfg = HelperConfig.from_env()
        assert cfg.socket_path == sock
        assert cfg.socket_mode == 0o600
        assert cfg.allowed_uids == frozenset({0, 1000})
        assert cfg.allowed_gids == frozenset({1000})
        assert cfg.state_path == state
        assert cfg.trial_timeout_s == 45

    async def test_run_daemon_starts_and_stops_cleanly(self, tmp_path: Path) -> None:
        directory, sock_path = _short_socket_path()
        stop_event = asyncio.Event()
        cfg = HelperConfig(
            socket_path=sock_path,
            state_path=tmp_path / "state.json",
        )
        try:
            task = asyncio.create_task(
                run_daemon(
                    cfg,
                    backend=InMemoryNetworkManagerBackend(),
                    stop_event=stop_event,
                )
            )
            for _ in range(50):
                if sock_path.exists():
                    break
                await asyncio.sleep(0.01)
            assert sock_path.exists()
            stop_event.set()
            await task
            assert not sock_path.exists()
        finally:
            shutil.rmtree(directory, ignore_errors=True)
