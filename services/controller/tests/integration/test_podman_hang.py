"""Integration test: a Podman that accepts and never answers, against the real client.

A stand-in Unix socket plays a hung Podman service.  It accepts every
connection and reads every request, but answers at most the ping and never
anything else, so the timeouts of the real podman-py client and of
``requests`` must fire.  What must hold:

*   A listing raises within its read timeout instead of returning ``[]``, a
    create raises within the start timeout, and both are recognised as
    timeouts.
*   A reconcile cycle on such a listing aborts in bounded time, before
    ``sync_state``.
*   Against a socket that answers nothing, connect and ping fail within the
    ping's limit, and pings from many threads open one connection at a time.

The limits are shortened to about a second; the production values are in
``podman_client.py``.  Nothing touches the host's Podman.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import socket
import tempfile
import threading
import time
from collections.abc import Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.podman_client import (
    PodmanConnectionError,
    PodmanUnavailableError,
    SilvasonicPodmanClient,
    is_timeout,
)
from silvasonic.controller.reconciler import (
    MicrophoneStateEvaluator,
    ReconciliationLoop,
)
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from structlog.testing import capture_logs

PING_RESPONSE = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nContent-Type: text/plain\r\n\r\n"


class HungPodman:
    """A Unix socket that accepts, reads and answers late or never (the ping, if asked, at once).

    With ``stall_s`` ``None`` no request but the ping is ever answered.  With
    a number, each is answered after that many seconds: the container listing
    with ``containers``, anything else with ``{}``.  Both may change while
    the server runs, as a Podman that stalls and recovers.
    """

    def __init__(
        self,
        path: Path,
        *,
        answer_ping: bool,
        stall_s: float | None = None,
        containers: list[dict[str, Any]] | None = None,
    ) -> None:
        """Bind ``path`` and start accepting in a daemon thread."""
        self.path = path
        self.answer_ping = answer_ping
        self.stall_s = stall_s
        self.containers = containers or []
        self.connections = 0
        self.requests: list[str] = []
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(path))
        self._server.listen(64)
        self._server.settimeout(0.1)
        self._threads: list[threading.Thread] = []
        self._accept = threading.Thread(target=self._serve, daemon=True)
        self._accept.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with self._lock:
                self.connections += 1
            thread = threading.Thread(target=self._handle, args=(conn,), daemon=True)
            thread.start()
            self._threads.append(thread)

    def _handle(self, conn: socket.socket) -> None:
        conn.settimeout(0.1)
        buffer = b""
        with conn:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(65536)
                except TimeoutError:
                    continue
                except OSError:
                    return
                if not chunk:
                    return
                buffer += chunk
                while b"\r\n\r\n" in buffer:
                    head, buffer = buffer.split(b"\r\n\r\n", 1)
                    line = head.split(b"\r\n", 1)[0].decode(errors="replace")
                    with self._lock:
                        self.requests.append(line)
                    if self.answer_ping and line.startswith("HEAD ") and "/_ping" in line:
                        conn.sendall(PING_RESPONSE)
                        continue
                    stall_s = self.stall_s
                    if stall_s is None:
                        continue  # read, kept open, never answered
                    if self._stop.wait(stall_s):
                        return
                    body = json.dumps(
                        self.containers if "/containers/json" in line else {}
                    ).encode()
                    try:
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                            + f"Content-Length: {len(body)}\r\n\r\n".encode()
                            + body
                        )
                    except OSError:
                        return  # the client gave up on this request

    def close(self) -> None:
        self._stop.set()
        self._server.close()
        self._accept.join(2)
        for thread in self._threads:
            thread.join(2)


@pytest.fixture
def socket_dir() -> Iterator[Path]:
    # A short path: a Unix socket path may have at most 107 bytes
    path = Path(tempfile.mkdtemp(prefix="hung-", dir="/var/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@contextlib.contextmanager
def _hung(socket_dir: Path, *, answer_ping: bool, **kwargs: Any) -> Generator[HungPodman]:
    server = HungPodman(socket_dir / "podman.sock", answer_ping=answer_ping, **kwargs)
    try:
        yield server
    finally:
        server.close()


def _client(server: HungPodman) -> SilvasonicPodmanClient:
    return SilvasonicPodmanClient(
        socket_path=str(server.path),
        max_retries=1,
        retry_delay=0,
        timeout=(1.0, 1.0),
        start_timeout=(1.0, 2.0),
        ping_timeout=1.0,
    )


def _spec(name: str, service: str) -> Tier2ServiceSpec:
    return Tier2ServiceSpec(
        image=f"localhost/silvasonic_{service}:latest",
        name=name,
        network="silvasonic-net",
        labels={
            "io.silvasonic.owner": "controller-test-hang",
            "io.silvasonic.service": service,
            "io.silvasonic.device_id": name,
        },
        memory_limit="512m",
        cpu_limit=1.0,
        oom_score_adj=-999 if service == "recorder" else 500,
    )


class _Evaluator(MicrophoneStateEvaluator, SystemWorkerEvaluator):
    def __init__(self, specs: list[Tier2ServiceSpec]) -> None:
        self.specs = specs
        self.failed_hardware_ids = frozenset()

    async def evaluate(self, session: Any) -> list[Tier2ServiceSpec]:
        return list(self.specs)


@pytest.mark.integration
class TestPodmanThatNeverAnswers:
    @pytest.mark.timeout(30)
    def test_a_listing_raises_within_its_read_timeout(self, socket_dir: Path) -> None:
        with _hung(socket_dir, answer_ping=True) as server:
            client = _client(server)
            client.connect()
            try:
                began = time.monotonic()
                with capture_logs() as logs, pytest.raises(PodmanUnavailableError) as raised:
                    client.list_containers_or_raise(label="io.silvasonic.owner=controller")
                elapsed = time.monotonic() - began
            finally:
                client.close()

        assert 0.9 <= elapsed < 4.0, elapsed
        assert is_timeout(raised.value)
        failed = [e for e in logs if e["event"] == "podman.list_containers_failed"]
        assert failed and failed[0]["timed_out"] is True
        assert any("/containers/json" in line for line in server.requests), server.requests

    @pytest.mark.timeout(30)
    def test_a_create_raises_within_the_start_timeout(self, socket_dir: Path) -> None:
        with _hung(socket_dir, answer_ping=True) as server:
            client = _client(server)
            client.connect()
            try:
                began = time.monotonic()
                with pytest.raises(Exception) as raised:
                    client.create_and_start(name="silvasonic-hang-test", image="localhost/x")
                elapsed = time.monotonic() - began
            finally:
                client.close()

        assert 1.9 <= elapsed < 6.0, elapsed
        assert is_timeout(raised.value), repr(raised.value)
        assert any("/containers/create" in line for line in server.requests), server.requests
        assert not any("/images/" in line for line in server.requests), "never a pull"

    @pytest.mark.timeout(30)
    async def test_a_cycle_on_a_hung_listing_aborts_in_bounded_time(self, socket_dir: Path) -> None:
        with _hung(socket_dir, answer_ping=True) as server:
            client = _client(server)
            client.connect()
            mgr = ContainerManager(client, owner_profile="controller-test-hang")
            recorder = _spec("silvasonic-recorder-hang", "recorder")
            worker = _spec("silvasonic-bats-hang", "bats")
            loop = ReconciliationLoop(
                mgr,
                hardware_evaluator=_Evaluator([recorder]),
                sys_evaluator=_Evaluator([worker]),
                interval=1.0,
            )
            try:
                with (
                    patch("silvasonic.controller.reconciler.get_session") as session,
                    patch.object(mgr, "sync_state") as sync,
                    patch.object(mgr, "start") as start,
                    capture_logs() as logs,
                ):
                    session.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
                    session.return_value.__aexit__ = AsyncMock()
                    began = time.monotonic()
                    await loop._run_cycle_once()
                    elapsed = time.monotonic() - began
            finally:
                client.close()

        assert elapsed < 4.0, elapsed
        sync.assert_not_called()
        start.assert_not_called()
        assert loop._failed_cycles == 1
        assert loop._backoff.short_runs() == {}
        assert "reconciler.listing_failed" in [e["event"] for e in logs]

    @pytest.mark.timeout(30)
    def test_connect_and_ping_fail_within_the_pings_limit(self, socket_dir: Path) -> None:
        with _hung(socket_dir, answer_ping=False) as server:
            client = _client(server)
            began = time.monotonic()
            with pytest.raises(PodmanConnectionError):
                client.connect()
            connect_s = time.monotonic() - began

            began = time.monotonic()
            assert client.ping() is False
            ping_s = time.monotonic() - began
            client.close()

        assert connect_s < 3.0, connect_s
        assert ping_s < 3.0, ping_s

    @pytest.mark.timeout(30)
    def test_pings_from_many_threads_open_one_connection_at_a_time(self, socket_dir: Path) -> None:
        """Eight threads ping a Podman that hangs; only one request is ever in flight."""
        with _hung(socket_dir, answer_ping=False) as server:
            client = _client(server)
            began = time.monotonic()
            with ThreadPoolExecutor(max_workers=8) as pool:
                answers = list(pool.map(lambda _: client.ping(), range(8)))
            elapsed = time.monotonic() - began
            client.close()

        assert answers == [False] * 8
        assert server.connections == 1, server.connections
        assert len(server.requests) == 1, server.requests
        assert elapsed < 3.0, elapsed


def _listed(spec: Tier2ServiceSpec) -> dict[str, Any]:
    """``spec``'s container as libpod lists it, running with the current config."""
    labels = {**spec.labels, "io.silvasonic.config_hash": spec.config_hash}
    return {"Id": spec.name, "Names": [spec.name], "Labels": labels, "State": "running"}


@pytest.mark.integration
class TestPodmanThatStallsAndRecovers:
    @pytest.mark.timeout(60)
    async def test_a_stall_then_recovery_never_touches_a_running_recorder(
        self, socket_dir: Path
    ) -> None:
        """Podman silent for a while, then answering in milliseconds again (2026-12-06).

        Seen during a gate run: 5-10 s without an answer, then 0.03 s.  Scaled
        to a read timeout of 1 s: a stall under it only slows the cycle, one
        over it aborts the cycle, and after the recovery the next cycle finds
        everything running and does nothing.
        """
        recorder = _spec("silvasonic-recorder-stall", "recorder")
        worker = _spec("silvasonic-bats-stall", "bats")
        with _hung(
            socket_dir,
            answer_ping=True,
            stall_s=0.5,
            containers=[_listed(recorder), _listed(worker)],
        ) as server:
            client = _client(server)
            client.connect()
            mgr = ContainerManager(client, owner_profile="controller-test-hang")
            loop = ReconciliationLoop(
                mgr,
                hardware_evaluator=_Evaluator([recorder]),
                sys_evaluator=_Evaluator([worker]),
                interval=1.0,
            )
            try:
                with (
                    patch("silvasonic.controller.reconciler.get_session") as session,
                    patch.object(mgr, "sync_state", wraps=mgr.sync_state) as sync,
                    patch.object(mgr, "start") as start,
                    patch.object(mgr, "stop_and_remove") as stop,
                ):
                    session.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
                    session.return_value.__aexit__ = AsyncMock()

                    # A stall under the read timeout: the cycle waits and completes
                    began = time.monotonic()
                    await loop._run_cycle_once()
                    assert time.monotonic() - began >= 0.5
                    assert loop._failed_cycles == 0
                    assert sync.call_count == 1

                    # A stall over it: the cycle aborts in bounded time
                    server.stall_s = 3.0
                    began = time.monotonic()
                    await loop._run_cycle_once()
                    assert time.monotonic() - began < 2.5
                    assert loop._failed_cycles == 1
                    assert sync.call_count == 1

                    # Recovered: answers at once, everything runs, nothing to do
                    server.stall_s = 0.0
                    await loop._run_cycle_once()
                    assert loop._failed_cycles == 0
                    assert sync.call_count == 2
            finally:
                client.close()

        start.assert_not_called()
        stop.assert_not_called()
        assert [c["name"] for c in sync.call_args.args[1]] == [recorder.name, worker.name]
        assert loop._backoff.short_runs() == {}
