"""Unit tests for UnixSocketServer, SO_PEERCRED verification, and daemon entrypoint."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pwd
import shutil
import socket
import stat
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.core import sd_notify
from silvasonic.core.schemas import network
from silvasonic.network_helper.__main__ import HelperConfig, main, run_daemon
from silvasonic.network_helper.backend import InMemoryNetworkManagerBackend
from silvasonic.network_helper.server import PeerCredentials, PeerPolicy, UnixSocketServer
from silvasonic.network_helper.service import NetworkHelperService
from structlog.testing import capture_logs

_MAX_SOCKET_PATH_BYTES = 100
_MAX_SOCKET_RELATIVE = Path("silvasonic-network-helper") / "network-helper.sock"
_SESSION_BASETEMP: Path | None = None


@pytest.fixture(scope="session", autouse=True)
def _record_session_basetemp(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Expose pytest's session basetemp to the socket-dir chooser helper."""
    global _SESSION_BASETEMP
    _SESSION_BASETEMP = tmp_path_factory.getbasetemp()
    try:
        yield
    finally:
        _SESSION_BASETEMP = None


def _fits_socket_limit(
    directory: Path,
    relative_socket: Path,
    limit: int = _MAX_SOCKET_PATH_BYTES,
) -> bool:
    return len(str(directory / relative_socket).encode("utf-8")) <= limit


def _try_mkdtemp(parent: Path, prefix: str, relative_socket: Path) -> Path | None:
    # Check worst-case length (prefix + 8 random chars) before touching disk.
    if not _fits_socket_limit(parent / f"{prefix}{'x' * 8}", relative_socket):
        return None
    try:
        parent.mkdir(parents=True, exist_ok=True)
        created = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    except OSError:
        return None
    if not _fits_socket_limit(created, relative_socket):
        shutil.rmtree(created, ignore_errors=True)
        return None
    return created


def _choose_socket_dir(
    *,
    prefix: str = "nh-srv-",
    relative_socket: Path = _MAX_SOCKET_RELATIVE,
    checkout_root: Path | None = None,
    basetemp: Path | None = None,
) -> Path:
    """Return the first writable directory keeping ``<dir>/<relative_socket>`` <= 100 bytes.

    Tries the checkout's ``.tmp`` first, then a short directory under the
    pytest session's base temp, and finally ``tempfile.mkdtemp(prefix="nh")``
    in the system temporary directory.
    """
    root = Path.cwd() if checkout_root is None else checkout_root
    session_base = _SESSION_BASETEMP if basetemp is None else basetemp

    candidates: list[tuple[Path, str]] = [(root / ".tmp", prefix)]
    if session_base is not None:
        candidates.append((session_base, "nh-"))
    for parent, cand_prefix in candidates:
        created = _try_mkdtemp(parent, cand_prefix, relative_socket)
        if created is not None:
            return created

    fallback = Path(tempfile.mkdtemp(prefix="nh"))
    if not _fits_socket_limit(fallback, relative_socket):
        shutil.rmtree(fallback, ignore_errors=True)
        fallback = Path(tempfile.mkdtemp(prefix="nh", dir="/tmp"))
    if not _fits_socket_limit(fallback, relative_socket):
        shutil.rmtree(fallback, ignore_errors=True)
        msg = f"Cannot place socket {relative_socket} within {_MAX_SOCKET_PATH_BYTES} bytes"
        raise OSError(msg)
    return fallback


def _short_socket_path(
    *,
    checkout_root: Path | None = None,
    basetemp: Path | None = None,
) -> tuple[Path, Path]:
    directory = _choose_socket_dir(
        prefix="nh-srv-",
        relative_socket=_MAX_SOCKET_RELATIVE,
        checkout_root=checkout_root,
        basetemp=basetemp,
    )
    return directory, directory / "helper.sock"


@pytest.fixture
def notify_dgram_socket(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[socket.socket, str]]:
    """Bind a real AF_UNIX SOCK_DGRAM server under a short writable directory."""
    directory = _choose_socket_dir(
        prefix="nh-sdn-",
        relative_socket=Path("n.sock"),
        basetemp=tmp_path_factory.getbasetemp(),
    )
    try:
        sock_path = str(directory / "n.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
            server.bind(sock_path)
            yield server, sock_path
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _drain_datagrams(server: socket.socket) -> list[bytes]:
    received: list[bytes] = []
    server.setblocking(False)
    try:
        while True:
            try:
                received.append(server.recv(1024))
            except BlockingIOError:
                break
    finally:
        server.setblocking(True)
    return received


async def _wait_for_datagram(server: socket.socket, timeout: float = 5.0) -> bytes:
    loop = asyncio.get_running_loop()
    server.setblocking(False)
    return await asyncio.wait_for(loop.sock_recv(server, 1024), timeout=timeout)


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


@pytest.mark.unit
class TestAllowedUsersConfig:
    """SILVASONIC_NETWORK_HELPER_ALLOWED_USERS resolution and SO_PEERCRED policy (S9-3)."""

    def test_root_daemon_simulation_accepts_resolved_silvasonic_user_and_rejects_others(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        silvasonic_uid = 987
        silvasonic_gid = 987

        def fake_getpwnam(name: str) -> SimpleNamespace:
            if name == "silvasonic":
                return SimpleNamespace(pw_name=name, pw_uid=silvasonic_uid, pw_gid=silvasonic_gid)
            raise KeyError(name)

        monkeypatch.setattr(pwd, "getpwnam", fake_getpwnam)
        monkeypatch.setattr(os, "getuid", lambda: 0)
        monkeypatch.delenv("SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS", raising=False)
        monkeypatch.delenv("SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS", raising=False)
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_ALLOWED_USERS", "  silvasonic ")

        cfg = HelperConfig.from_env()
        assert cfg.allowed_uids == frozenset({silvasonic_uid})

        policy = PeerPolicy(allowed_uids=cfg.allowed_uids, allowed_gids=cfg.allowed_gids)
        assert policy.is_allowed(PeerCredentials(pid=42, uid=silvasonic_uid, gid=silvasonic_gid))
        assert not policy.is_allowed(PeerCredentials(pid=43, uid=1001, gid=1001))
        assert not policy.is_allowed(PeerCredentials(pid=44, uid=0, gid=0))

    def test_allowed_users_unions_cleanly_with_allowed_uids(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        table = {"silvasonic": 987, "operator": 1005}

        def fake_getpwnam(name: str) -> SimpleNamespace:
            if name in table:
                return SimpleNamespace(pw_name=name, pw_uid=table[name], pw_gid=table[name])
            raise KeyError(name)

        monkeypatch.setattr(pwd, "getpwnam", fake_getpwnam)
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS", "0, 1000")
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_ALLOWED_USERS", " silvasonic , operator ")

        cfg = HelperConfig.from_env()
        assert cfg.allowed_uids == frozenset({0, 1000, 987, 1005})

    @pytest.mark.parametrize("raw", ["", "   ", " , , "])
    def test_blank_allowed_users_preserves_default_none(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        monkeypatch.delenv("SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS", raising=False)
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_ALLOWED_USERS", raw)

        cfg = HelperConfig.from_env()
        assert cfg.allowed_uids is None

    def test_comma_only_allowed_uids_and_gids_stay_empty_frozenset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L7a: comma-only UID/GID allowlists remain fail-closed frozenset(), not None."""
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS", " , ")
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS", " , ")
        monkeypatch.delenv("SILVASONIC_NETWORK_HELPER_ALLOWED_USERS", raising=False)

        cfg = HelperConfig.from_env()
        assert cfg.allowed_uids == frozenset()
        assert cfg.allowed_gids == frozenset()
        policy = PeerPolicy(allowed_uids=cfg.allowed_uids, allowed_gids=cfg.allowed_gids)
        assert not policy.is_allowed(PeerCredentials(pid=1, uid=os.getuid(), gid=os.getgid()))

    def test_unknown_username_fails_cleanly_at_startup_without_binding_socket(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from silvasonic.network_helper.__main__ import UnknownAllowedUserError

        directory, sock_path = _short_socket_path()
        try:
            monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_SOCKET", str(sock_path))
            monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_STATE_PATH", str(tmp_path / "state.json"))
            monkeypatch.setenv(
                "SILVASONIC_NETWORK_HELPER_ALLOWED_USERS", "silvasonic_no_such_user_xyz"
            )
            monkeypatch.delenv("SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS", raising=False)

            with pytest.raises(UnknownAllowedUserError) as exc_info:
                HelperConfig.from_env()
            assert exc_info.value.username == "silvasonic_no_such_user_xyz"
            assert "silvasonic_no_such_user_xyz" in str(exc_info.value)
            assert not sock_path.exists()
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    async def test_run_daemon_logs_structured_error_and_never_binds_socket_for_unknown_user(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        notify_dgram_socket: tuple[socket.socket, str],
    ) -> None:
        from silvasonic.network_helper.__main__ import UnknownAllowedUserError

        notify_sock, notify_path = notify_dgram_socket
        directory, sock_path = _short_socket_path()
        try:
            monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_SOCKET", str(sock_path))
            monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_STATE_PATH", str(tmp_path / "state.json"))
            monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_ALLOWED_USERS", "unknown_user_999")
            monkeypatch.setenv("NOTIFY_SOCKET", notify_path)
            monkeypatch.setattr(
                "silvasonic.network_helper.__main__.configure_logging", lambda **_: None
            )

            with capture_logs() as logs, pytest.raises(UnknownAllowedUserError):
                await run_daemon(backend=InMemoryNetworkManagerBackend())

            assert not sock_path.exists()
            assert _drain_datagrams(notify_sock) == []
            assert any(
                entry.get("event") == "network_helper.unknown_allowed_user"
                and entry.get("username") == "unknown_user_999"
                for entry in logs
            )
        finally:
            shutil.rmtree(directory, ignore_errors=True)


@pytest.mark.unit
class TestHardenedSocketParent:
    """Hardened parent directory checks for root and nested socket paths (S9-3, Addendum #4)."""

    async def test_root_refuses_non_root_owned_parent_without_chmod_or_binding(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from silvasonic.network_helper.server import SocketParentError

        directory, _ = _short_socket_path()
        parent = directory / "silvasonic-network-helper"
        parent.mkdir(mode=0o750)
        parent_mode_before = stat.S_IMODE(os.stat(parent).st_mode)
        nested_sock = parent / "network-helper.sock"

        chmod_calls: list[Path] = []
        real_chmod = os.chmod

        def spy_chmod(path: os.PathLike[str] | str, mode: int) -> None:
            chmod_calls.append(Path(path))
            real_chmod(path, mode)

        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "chmod", spy_chmod)
        # Ensure parent looks owned by non-root uid 1000 even if tests run as root
        real_lstat = os.lstat

        def fake_lstat(path: os.PathLike[str] | str, *, dir_fd: int | None = None) -> Any:
            st = real_lstat(path, dir_fd=dir_fd)
            if dir_fd is None and Path(path) == parent:
                return SimpleNamespace(st_mode=st.st_mode, st_uid=1000, st_gid=1000)
            return st

        monkeypatch.setattr(os, "lstat", fake_lstat)

        server = UnixSocketServer(
            nested_sock,
            NetworkHelperService(InMemoryNetworkManagerBackend()),
            socket_mode=0o660,
        )
        try:
            with pytest.raises(SocketParentError):
                await server.start()
            assert not nested_sock.exists()
            assert parent not in chmod_calls
            assert stat.S_IMODE(os.stat(parent).st_mode) == parent_mode_before
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    async def test_root_refuses_missing_parent_without_creating_directory(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from silvasonic.network_helper.server import SocketParentError

        directory, _ = _short_socket_path()
        missing_parent = directory / "silvasonic-network-helper"
        nested_sock = missing_parent / "network-helper.sock"
        monkeypatch.setattr(os, "geteuid", lambda: 0)

        server = UnixSocketServer(
            nested_sock,
            NetworkHelperService(InMemoryNetworkManagerBackend()),
            socket_mode=0o660,
        )
        try:
            with pytest.raises(SocketParentError):
                await server.start()
            assert not missing_parent.exists()
            assert not nested_sock.exists()
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    async def test_root_refuses_symlink_parent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from silvasonic.network_helper.server import SocketParentError

        directory, _ = _short_socket_path()
        target = directory / "real-dir"
        target.mkdir(mode=0o750)
        link = directory / "silvasonic-network-helper"
        link.symlink_to(target)
        nested_sock = link / "network-helper.sock"
        monkeypatch.setattr(os, "geteuid", lambda: 0)

        server = UnixSocketServer(
            nested_sock,
            NetworkHelperService(InMemoryNetworkManagerBackend()),
            socket_mode=0o660,
        )
        try:
            with pytest.raises(SocketParentError):
                await server.start()
            assert not (target / "network-helper.sock").exists()
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    async def test_root_accepts_top_level_root_owned_dir_without_chmod_and_with_lchown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Top-level /run/silvasonic-network-helper (0750 root) binds via umask + lchown."""
        directory, _ = _short_socket_path()
        parent = directory / "silvasonic-network-helper"
        parent.mkdir(parents=True)
        os.chmod(parent, 0o750)
        sock_path = parent / "network-helper.sock"

        real_lstat = os.lstat

        def fake_lstat(path: os.PathLike[str] | str, *, dir_fd: int | None = None) -> Any:
            st = real_lstat(path, dir_fd=dir_fd)
            if dir_fd is None and Path(path) == parent:
                return SimpleNamespace(st_mode=st.st_mode, st_uid=0, st_gid=988)
            return st

        chmod_calls: list[Path] = []
        chown_calls: list[tuple[Path, int, int, bool]] = []
        real_chmod = os.chmod

        def spy_chmod(path: os.PathLike[str] | str, mode: int) -> None:
            chmod_calls.append(Path(path))
            real_chmod(path, mode)

        def spy_chown(
            path: os.PathLike[str] | str,
            uid: int,
            gid: int,
            *,
            follow_symlinks: bool = True,
        ) -> None:
            chown_calls.append((Path(path), uid, gid, follow_symlinks))

        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "lstat", fake_lstat)
        monkeypatch.setattr(os, "chmod", spy_chmod)
        monkeypatch.setattr(os, "chown", spy_chown)
        monkeypatch.setattr(
            "silvasonic.network_helper.server.resolve_group_gid",
            lambda group: 988 if group == "silvasonic-net" else 0,
        )

        umask_before = os.umask(0o022)
        os.umask(umask_before)

        server = UnixSocketServer(
            sock_path,
            NetworkHelperService(InMemoryNetworkManagerBackend()),
            socket_mode=0o660,
            socket_group="silvasonic-net",
        )
        try:
            await server.start()
            assert sock_path.exists()
            assert stat.S_IMODE(os.stat(sock_path).st_mode) == 0o660
            assert stat.S_IMODE(os.stat(parent).st_mode) == 0o750
            assert chmod_calls == []
            assert chown_calls == [(sock_path, -1, 988, False)]
            umask_after = os.umask(umask_before)
            os.umask(umask_before)
            assert umask_after == umask_before
        finally:
            await server.stop()
            shutil.rmtree(directory, ignore_errors=True)

    async def test_symlink_placed_at_socket_path_after_bind_is_not_followed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """C4: swapping socket_path to a symlink after bind leaves target owner/mode intact."""
        import socket as socket_mod

        directory, _ = _short_socket_path()
        parent = directory / "silvasonic-network-helper"
        parent.mkdir(parents=True)
        os.chmod(parent, 0o750)
        sock_path = parent / "network-helper.sock"

        victim = directory / "victim.txt"
        victim.write_text("sensitive", encoding="utf-8")
        os.chmod(victim, 0o600)
        victim_before = victim.stat()

        real_socket_cls = socket_mod.socket
        real_chown = os.chown
        chmod_calls: list[Path] = []
        chown_calls: list[tuple[Path, int, int, bool]] = []

        class _SwappingSocket(real_socket_cls):
            def bind(self, address: Any) -> None:
                super().bind(address)
                if Path(address) == sock_path:
                    sock_path.unlink()
                    sock_path.symlink_to(victim)

        def spy_chmod(path: os.PathLike[str] | str, mode: int) -> None:
            chmod_calls.append(Path(path))

        def spy_chown(
            path: os.PathLike[str] | str,
            uid: int,
            gid: int,
            *,
            follow_symlinks: bool = True,
        ) -> None:
            chown_calls.append((Path(path), uid, gid, follow_symlinks))
            real_chown(path, uid, gid, follow_symlinks=follow_symlinks)

        monkeypatch.setattr(socket_mod, "socket", _SwappingSocket)
        monkeypatch.setattr(os, "chmod", spy_chmod)
        monkeypatch.setattr(os, "chown", spy_chown)

        current_gid = os.getgid()
        server = UnixSocketServer(
            sock_path,
            NetworkHelperService(InMemoryNetworkManagerBackend()),
            socket_mode=0o660,
            socket_group=current_gid,
        )
        try:
            await server.start()
            assert sock_path.is_symlink()
            assert chmod_calls == []
            assert chown_calls == [(sock_path, -1, current_gid, False)]
            victim_after = victim.stat()
            assert stat.S_IMODE(victim_after.st_mode) == 0o600
            assert victim_after.st_uid == victim_before.st_uid
            assert victim_after.st_gid == victim_before.st_gid
        finally:
            await server.stop()
            shutil.rmtree(directory, ignore_errors=True)

    async def test_top_level_helper_directory_binds_with_0660_permissions(self) -> None:
        directory, _ = _short_socket_path()
        parent = directory / "silvasonic-network-helper"
        parent.mkdir(parents=True)
        os.chmod(parent, 0o750)
        sock_path = parent / "network-helper.sock"

        server = UnixSocketServer(
            sock_path,
            NetworkHelperService(InMemoryNetworkManagerBackend()),
            socket_mode=0o660,
        )
        try:
            await server.start()
            assert stat.S_IMODE(os.stat(sock_path).st_mode) == 0o660
            assert stat.S_IMODE(os.stat(parent).st_mode) == 0o750
        finally:
            await server.stop()
            assert not sock_path.exists()
            shutil.rmtree(directory, ignore_errors=True)

    async def test_unknown_socket_group_fails_before_creating_socket(self) -> None:
        directory, sock_path = _short_socket_path()
        server = UnixSocketServer(
            sock_path,
            NetworkHelperService(InMemoryNetworkManagerBackend()),
            socket_group="silvasonic_nonexistent_group_404",
        )
        try:
            with pytest.raises(KeyError):
                await server.start()
            assert not sock_path.exists()
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    async def test_refuses_to_unlink_regular_file_at_socket_path(self) -> None:
        from silvasonic.network_helper.server import SocketParentError

        directory, sock_path = _short_socket_path()
        sock_path.write_text("not a socket", encoding="utf-8")
        server = UnixSocketServer(
            sock_path,
            NetworkHelperService(InMemoryNetworkManagerBackend()),
        )
        try:
            with pytest.raises(SocketParentError):
                await server.start()
            assert sock_path.read_text(encoding="utf-8") == "not a socket"
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    @pytest.mark.parametrize("bad_mode", [0o777, 0o770])
    async def test_root_refuses_group_or_world_writable_root_owned_parent(
        self, monkeypatch: pytest.MonkeyPatch, bad_mode: int
    ) -> None:
        """L8: root refuses group/world-writable parent directories even when owned by root."""
        from silvasonic.network_helper.server import SocketParentError

        directory, _ = _short_socket_path()
        parent = directory / "silvasonic-network-helper"
        parent.mkdir(mode=0o750)
        nested_sock = parent / "network-helper.sock"

        real_lstat = os.lstat

        def fake_lstat(path: os.PathLike[str] | str, *, dir_fd: int | None = None) -> Any:
            st = real_lstat(path, dir_fd=dir_fd)
            if dir_fd is None and Path(path) == parent:
                return SimpleNamespace(st_mode=stat.S_IFDIR | bad_mode, st_uid=0, st_gid=0)
            return st

        chmod_calls: list[Path] = []
        real_chmod = os.chmod

        def spy_chmod(path: os.PathLike[str] | str, mode: int) -> None:
            chmod_calls.append(Path(path))
            real_chmod(path, mode)

        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "lstat", fake_lstat)
        monkeypatch.setattr(os, "chmod", spy_chmod)

        server = UnixSocketServer(
            nested_sock,
            NetworkHelperService(InMemoryNetworkManagerBackend()),
            socket_mode=0o660,
        )
        try:
            with pytest.raises(SocketParentError, match="writable"):
                await server.start()
            assert not nested_sock.exists()
            assert parent not in chmod_calls
        finally:
            await server.stop()
            shutil.rmtree(directory, ignore_errors=True)

    async def test_run_daemon_logs_error_reason_on_socket_setup_failure(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """L4: socket_setup_failed log event includes the failure reason."""
        from silvasonic.network_helper.server import SocketParentError

        directory, sock_path = _short_socket_path()
        sock_path.write_text("not a socket", encoding="utf-8")
        cfg = HelperConfig(socket_path=sock_path, state_path=tmp_path / "state.json")
        monkeypatch.setattr(
            "silvasonic.network_helper.__main__.configure_logging", lambda **_: None
        )
        try:
            with capture_logs() as logs, pytest.raises(SocketParentError):
                await run_daemon(cfg, backend=InMemoryNetworkManagerBackend())
            failed = [
                entry
                for entry in logs
                if entry.get("event") == "network_helper.socket_setup_failed"
            ]
            assert len(failed) == 1
            assert "error" in failed[0]
            assert "non-socket" in str(failed[0]["error"])
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    async def test_run_daemon_logs_unknown_socket_group_with_reason(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """L4: unknown socket group logs group and error cleanly without binding."""
        from silvasonic.network_helper.server import UnknownSocketGroupError

        directory, sock_path = _short_socket_path()
        missing_group = "silvasonic_no_such_group_404"
        cfg = HelperConfig(
            socket_path=sock_path,
            socket_group=missing_group,
            state_path=tmp_path / "state.json",
        )
        monkeypatch.setattr(
            "silvasonic.network_helper.__main__.configure_logging", lambda **_: None
        )
        try:
            with capture_logs() as logs, pytest.raises(UnknownSocketGroupError):
                await run_daemon(cfg, backend=InMemoryNetworkManagerBackend())
            failed = [
                entry
                for entry in logs
                if entry.get("event") == "network_helper.socket_setup_failed"
            ]
            assert len(failed) == 1
            assert failed[0].get("group") == missing_group
            assert missing_group in str(failed[0].get("error", ""))
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    def test_main_exits_1_on_unknown_socket_group_and_propagates_unrelated_keyerror(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L4: main() exits 1 on UnknownSocketGroupError but never swallows unrelated KeyError."""
        from silvasonic.network_helper.server import UnknownSocketGroupError

        async def raise_unknown_group() -> None:
            raise UnknownSocketGroupError("silvasonic_no_such_group_404")

        monkeypatch.setattr("silvasonic.network_helper.__main__.run_daemon", raise_unknown_group)
        with pytest.raises(SystemExit) as exited:
            main()
        assert exited.value.code == 1

        async def raise_unrelated_keyerror() -> None:
            raise KeyError("unrelated_internal_bug")

        monkeypatch.setattr(
            "silvasonic.network_helper.__main__.run_daemon", raise_unrelated_keyerror
        )
        with pytest.raises(KeyError, match="unrelated_internal_bug"):
            main()


@pytest.mark.unit
class TestDaemonSdNotify:
    """sd_notify READY=1 / STOPPING=1 ordering around socket listen & unlink (S9-3)."""

    async def test_ready_sent_strictly_after_socket_accepts_and_stopping_before_unlink(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        notify_dgram_socket: tuple[socket.socket, str],
    ) -> None:
        notify_sock, notify_path = notify_dgram_socket
        directory, _ = _short_socket_path()
        parent = directory / "network-helper"
        parent.mkdir(mode=0o750)
        sock_path = parent / "network-helper.sock"

        monkeypatch.setenv("NOTIFY_SOCKET", notify_path)

        socket_state_at_ready: list[tuple[bool, int | None, bool]] = []
        socket_exists_at_stopping: list[bool] = []
        real_ready = sd_notify.ready
        real_stopping = sd_notify.stopping

        def spy_ready() -> bool:
            exists = sock_path.exists()
            mode = stat.S_IMODE(os.stat(sock_path).st_mode) if exists else None
            connectable = False
            if exists:
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                        probe.settimeout(1.0)
                        probe.connect(str(sock_path))
                        connectable = True
                except OSError:
                    connectable = False
            socket_state_at_ready.append((exists, mode, connectable))
            return real_ready()

        def spy_stopping() -> bool:
            socket_exists_at_stopping.append(sock_path.exists())
            return real_stopping()

        stop_event = asyncio.Event()
        cfg = HelperConfig(
            socket_path=sock_path,
            socket_mode=0o660,
            state_path=tmp_path / "state.json",
        )
        try:
            with (
                patch("silvasonic.network_helper.__main__.sd_notify.ready", side_effect=spy_ready),
                patch(
                    "silvasonic.network_helper.__main__.sd_notify.stopping",
                    side_effect=spy_stopping,
                ),
            ):
                task = asyncio.create_task(
                    run_daemon(
                        cfg,
                        backend=InMemoryNetworkManagerBackend(),
                        stop_event=stop_event,
                    )
                )
                first = await _wait_for_datagram(notify_sock, timeout=5.0)
                assert first == b"READY=1"
                assert socket_state_at_ready == [(True, 0o660, True)]

                stop_event.set()
                second = await _wait_for_datagram(notify_sock, timeout=5.0)
                assert second == b"STOPPING=1"
                await asyncio.wait_for(task, timeout=5.0)

            assert socket_exists_at_stopping == [True]
            assert not sock_path.exists()
        finally:
            shutil.rmtree(directory, ignore_errors=True)


@pytest.mark.unit
class TestSocketDirChooser:
    """``_short_socket_path`` keeps socket paths <= 100 bytes even under deep checkouts."""

    def test_90_byte_checkout_root_skips_dot_tmp_and_stays_within_100_bytes(
        self, tmp_path: Path
    ) -> None:
        checkout_90 = tmp_path
        while len(str(checkout_90).encode("utf-8")) < 90:
            checkout_90 = checkout_90 / ("c" * 24)
        checkout_90.mkdir(parents=True, exist_ok=True)
        assert len(str(checkout_90).encode("utf-8")) >= 90

        short_base = Path(tempfile.mkdtemp(prefix="nb-", dir="/tmp"))
        created_dirs: list[Path] = []
        try:
            # Candidate 2: passes over .tmp and chooses the short basetemp.
            dir_from_base, sock_from_base = _short_socket_path(
                checkout_root=checkout_90,
                basetemp=short_base,
            )
            created_dirs.append(dir_from_base)
            assert not dir_from_base.is_relative_to(checkout_90 / ".tmp")
            assert dir_from_base.is_relative_to(short_base)
            assert len(str(sock_from_base).encode("utf-8")) <= _MAX_SOCKET_PATH_BYTES
            nested_from_base = dir_from_base / _MAX_SOCKET_RELATIVE
            assert len(str(nested_from_base).encode("utf-8")) <= _MAX_SOCKET_PATH_BYTES

            # Candidate 3: when basetemp is also too long, falls back to system temp (prefix="nh").
            long_base = checkout_90 / "basetemp"
            long_base.mkdir(exist_ok=True)
            dir_from_sys, sock_from_sys = _short_socket_path(
                checkout_root=checkout_90,
                basetemp=long_base,
            )
            created_dirs.append(dir_from_sys)
            assert not dir_from_sys.is_relative_to(checkout_90 / ".tmp")
            assert not dir_from_sys.is_relative_to(long_base)
            assert dir_from_sys.name.startswith("nh")
            assert len(str(sock_from_sys).encode("utf-8")) <= _MAX_SOCKET_PATH_BYTES
            nested_from_sys = dir_from_sys / _MAX_SOCKET_RELATIVE
            assert len(str(nested_from_sys).encode("utf-8")) <= _MAX_SOCKET_PATH_BYTES
        finally:
            for directory in created_dirs:
                shutil.rmtree(directory, ignore_errors=True)
            shutil.rmtree(short_base, ignore_errors=True)

    def test_unwritable_dot_tmp_falls_back_to_later_candidate(self) -> None:
        short_root = Path(tempfile.mkdtemp(prefix="nr-", dir="/tmp"))
        short_base = Path(tempfile.mkdtemp(prefix="nb-", dir="/tmp"))
        created_dirs: list[Path] = []
        try:
            # Blocking .tmp with a regular file makes candidate 1 unwritable as a directory.
            (short_root / ".tmp").write_text("not a dir", encoding="utf-8")
            directory, sock_path = _short_socket_path(
                checkout_root=short_root,
                basetemp=short_base,
            )
            created_dirs.append(directory)
            assert directory.is_relative_to(short_base)
            assert len(str(sock_path).encode("utf-8")) <= _MAX_SOCKET_PATH_BYTES
            assert len(str(directory / _MAX_SOCKET_RELATIVE).encode("utf-8")) <= (
                _MAX_SOCKET_PATH_BYTES
            )
        finally:
            for directory in created_dirs:
                shutil.rmtree(directory, ignore_errors=True)
            shutil.rmtree(short_root, ignore_errors=True)
            shutil.rmtree(short_base, ignore_errors=True)
