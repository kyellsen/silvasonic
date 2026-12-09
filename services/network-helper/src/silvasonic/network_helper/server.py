"""Unix domain socket server with ``SO_PEERCRED`` verification (ADR-0048 §2.2).

Listens on a single Unix domain socket, verifies every connecting peer's
UID/GID via Linux ``SO_PEERCRED``, reads one newline-delimited JSON request
(at most :data:`~silvasonic.core.schemas.network.MAX_MESSAGE_BYTES`), writes
one newline-delimited JSON response, and closes the connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import grp
import os
import socket
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import structlog
from silvasonic.core.schemas import network
from silvasonic.network_helper.protocol import handle_raw_request, unreadable_response
from silvasonic.network_helper.service import NetworkHelperService

log = structlog.get_logger()

#: Linux ``SO_PEERCRED`` socket option constant (17 on Linux).
SO_PEERCRED: Final[int] = getattr(socket, "SO_PEERCRED", 17)
_UCRED_FMT: Final[str] = "3i"
_UCRED_SIZE: Final[int] = struct.calcsize(_UCRED_FMT)

#: Default per-connection request read timeout in seconds.
DEFAULT_READ_TIMEOUT_S: Final[float] = 5.0


@dataclass(frozen=True, slots=True)
class PeerCredentials:
    """Kernel-verified identity of a Unix socket peer (``struct ucred``)."""

    pid: int
    uid: int
    gid: int


def read_peer_credentials(sock: socket.socket) -> PeerCredentials:
    """Read ``(pid, uid, gid)`` from a connected Linux Unix domain socket."""
    raw = sock.getsockopt(socket.SOL_SOCKET, SO_PEERCRED, _UCRED_SIZE)
    pid, uid, gid = struct.unpack(_UCRED_FMT, raw)
    return PeerCredentials(pid=pid, uid=uid, gid=gid)


@dataclass(frozen=True, slots=True)
class PeerPolicy:
    """UID/GID allowlist enforced on every incoming connection via ``SO_PEERCRED``.

    If both ``allowed_uids`` and ``allowed_gids`` are ``None``, only the
    helper process's own UID is permitted by default.
    """

    allowed_uids: frozenset[int] | None = None
    allowed_gids: frozenset[int] | None = None

    def is_allowed(self, creds: PeerCredentials) -> bool:
        """Return True iff ``creds`` satisfies the configured UID/GID allowlist."""
        if self.allowed_uids is None and self.allowed_gids is None:
            return creds.uid == os.getuid()
        if self.allowed_uids is not None and creds.uid not in self.allowed_uids:
            return False
        return not (self.allowed_gids is not None and creds.gid not in self.allowed_gids)


def resolve_group_gid(group: str | int) -> int:
    """Resolve a group name or numeric GID string to an integer GID."""
    if isinstance(group, int):
        return group
    if group.isdigit():
        return int(group)
    return grp.getgrnam(group).gr_gid


class UnixSocketServer:
    """Async Unix domain socket server for :class:`NetworkHelperService`."""

    def __init__(
        self,
        socket_path: Path,
        service: NetworkHelperService,
        *,
        peer_policy: PeerPolicy | None = None,
        socket_mode: int = 0o660,
        socket_group: str | int | None = None,
        read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
    ) -> None:
        """Configure the Unix socket server."""
        self.socket_path = socket_path
        self.service = service
        self.peer_policy = peer_policy if peer_policy is not None else PeerPolicy()
        self.socket_mode = socket_mode
        self.socket_group = socket_group
        self.read_timeout_s = read_timeout_s
        self._server: asyncio.AbstractServer | None = None
        self._connections: set[asyncio.Task[Any]] = set()

    async def start(self) -> None:
        """Bind the Unix socket, apply permissions, and begin serving."""
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self.socket_path.unlink(missing_ok=True)
        self._server = await asyncio.start_unix_server(
            self._handle_connection,
            path=str(self.socket_path),
            limit=network.MAX_MESSAGE_BYTES - 1,
        )
        os.chmod(self.socket_path, self.socket_mode)
        if self.socket_group is not None:
            gid = resolve_group_gid(self.socket_group)
            os.chown(self.socket_path, -1, gid)
        log.info(
            "network_helper.listening",
            socket=str(self.socket_path),
            mode=oct(self.socket_mode),
        )

    async def stop(self) -> None:
        """Stop accepting connections, cancel in-flight handlers, and unlink the socket."""
        if self._server is not None:
            self._server.close()
            for task in list(self._connections):
                task.cancel()
            if self._connections:
                await asyncio.gather(*self._connections, return_exceptions=True)
            await self._server.wait_closed()
            self._server = None
        await self.service.shutdown()
        self.socket_path.unlink(missing_ok=True)
        log.info("network_helper.stopped", socket=str(self.socket_path))

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._connections.add(task)
        try:
            sock: socket.socket | None = writer.get_extra_info("socket")
            if sock is None:
                return
            try:
                creds = read_peer_credentials(sock)
            except OSError as exc:
                log.warning("network_helper.peercred_failed", error=type(exc).__name__)
                return

            if not self.peer_policy.is_allowed(creds):
                log.warning(
                    "network_helper.peer_rejected",
                    peer_pid=creds.pid,
                    peer_uid=creds.uid,
                    peer_gid=creds.gid,
                )
                return

            try:
                async with asyncio.timeout(self.read_timeout_s):
                    line = await reader.readuntil(b"\n")
            except asyncio.LimitOverrunError:
                response = unreadable_response()
                writer.write(network.encode_response(response))
                await writer.drain()
                log.warning(
                    "network_helper.request_too_large",
                    peer_pid=creds.pid,
                    peer_uid=creds.uid,
                )
                return
            except asyncio.IncompleteReadError, TimeoutError, ConnectionError:
                return

            response, op = await handle_raw_request(line, self.service)
            encoded = network.encode_response(response)
            writer.write(encoded)
            await writer.drain()
            log.info(
                "network_helper.request",
                op=op,
                request_id=str(response.id) if response.id is not None else None,
                outcome="ok" if response.ok else (response.error.code if response.error else "err"),
                peer_pid=creds.pid,
                peer_uid=creds.uid,
            )
        except ConnectionError:
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            if task is not None:
                self._connections.discard(task)
