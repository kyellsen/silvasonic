"""Integration tests: LogForwarder ↔ a real Podman service.

Follows a throwaway container through the real libpod logs endpoint and
checks what mocks cannot: one logs request per follow, every line exactly
once and in order, ``since`` on re-attach without replay or loss, and that
cancelling a follow on a silent container ends its reader thread.

Skipped when no Podman socket is reachable or no small image with ``sh`` is
already in the local store.  Nothing is pulled or built, and no
``localhost/silvasonic_*`` image is used.  Each test starts one container
named ``silvasonic-logfwd-test-<epoch>-<random>`` and removes it in
``finally``, even when a pytest timeout interrupts the stop.  One that a
killed run left behind is removed by a later test once it is older than
``ORPHAN_AGE_S``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import threading
import time
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from podman import PodmanClient
from silvasonic.controller.log_forwarder import INITIAL_TAIL_LINES, LogForwarder

# Small images with ``sh`` that may already be in the local store.
_CANDIDATE_IMAGES = (
    "docker.io/library/redis:8-alpine",
    "docker.io/library/python:3.14-slim-trixie",
    "docker.io/library/python:3.14-slim-bookworm",
)

# Budgets for a Podman that has company.  Alone, the first lines of a follow
# arrive within about two seconds and a short container is followed to its end
# in 1.6 s.  Beside a heavy run (load 16) following to the end took up to 16 s,
# and the re-attach test was 36 s into its run when the 30 s pytest timeout of
# that time ended it.  The budgets are a net for that case, not what a step takes.
FIRST_LINES_BUDGET_S = 40
READER_EXIT_BUDGET_S = 10
FOLLOW_TO_END_BUDGET_S = 40

# A test container this much older than its test is an orphan of a killed run.
# No test here runs longer than two minutes; other sessions share this Podman,
# so a younger container may be another run's live one and is left alone.
_CONTAINER_PREFIX = "silvasonic-logfwd-test-"
ORPHAN_AGE_S = 15 * 60


def _socket_path() -> Path:
    configured = os.environ.get("SILVASONIC_CONTAINER_SOCKET")
    if configured:
        return Path(configured)
    return Path(f"/run/user/{os.getuid()}/podman/podman.sock")


@pytest.fixture
def podman() -> Iterator[PodmanClient]:
    """A podman-py client on the local socket, or skip."""
    path = _socket_path()
    if not path.exists():
        pytest.skip(f"no Podman socket at {path}")
    client = PodmanClient(base_url=f"unix://{path}")
    try:
        if not client.ping():
            pytest.skip("Podman service does not answer")
        yield client
    finally:
        client.close()


@pytest.fixture
def shell_image(podman: PodmanClient) -> str:
    """An image with ``sh`` that is already in the local store, or skip."""
    for image in _CANDIDATE_IMAGES:
        if podman.images.exists(image):
            return image
    pytest.skip(f"none of {_CANDIDATE_IMAGES} is in the local store (nothing is pulled)")


def _remove_orphans(podman: PodmanClient) -> None:
    """Remove test containers of earlier runs older than ``ORPHAN_AGE_S``."""
    now = time.time()
    for container in podman.containers.list(all=True, filters={"name": _CONTAINER_PREFIX}):
        epoch, _, _ = container.name.removeprefix(_CONTAINER_PREFIX).partition("-")
        if epoch.isdigit() and now - int(epoch) > ORPHAN_AGE_S:
            with contextlib.suppress(Exception):
                container.remove(force=True)


@contextlib.contextmanager
def _throwaway_container(
    podman: PodmanClient, image: str, script: str, log_driver: str = "k8s-file"
) -> Generator[Any]:
    # k8s-file by default: the driver of the station, the one whose bursts
    # share a timestamp, and unlike journald it does not drop lines under load.
    _remove_orphans(podman)
    name = f"{_CONTAINER_PREFIX}{int(time.time())}-{secrets.token_hex(4)}"
    container = podman.containers.create(
        image,
        command=[script],
        entrypoint=["sh", "-c"],
        name=name,
        log_config={"Type": log_driver},
    )
    try:
        container.start()
        yield container
    finally:
        # The removal runs even when pytest-timeout's exception, which is no
        # ``Exception``, interrupts the stop; that once left a container behind.
        try:
            # ``sh`` as PID 1 ignores SIGTERM; kill at once instead of waiting 10 s
            with contextlib.suppress(Exception):
                container.stop(timeout=0)
        finally:
            with contextlib.suppress(Exception):
                container.remove(force=True)


class _CountingClient:
    """Wraps a container's APIClient and records every logs request."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self.logs_params: list[dict[str, Any]] = []

    def get(self, path: str, **kwargs: Any) -> Any:
        if path.endswith("/logs"):
            self.logs_params.append(dict(kwargs.get("params") or {}))
        return self._client.get(path, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def _forwarder_for(container: Any) -> tuple[LogForwarder, _CountingClient]:
    counting = _CountingClient(container.client)
    container.client = counting
    podman = MagicMock()
    podman.containers.get.return_value = container
    return LogForwarder(podman, redis_url="redis://unused"), counting


def _capturing_redis() -> tuple[AsyncMock, list[str]]:
    messages: list[str] = []

    async def capture(channel: str, data: str) -> int:
        messages.append(json.loads(data)["message"])
        return 0

    redis = AsyncMock()
    redis.publish = capture
    return redis, messages


async def _wait_until(condition: Any, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        await asyncio.sleep(0.05)


def _reader_thread(name: str) -> threading.Thread:
    (thread,) = [t for t in threading.enumerate() if t.name == f"logfwd-{name}"]
    return thread


async def _cancel(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


@pytest.mark.integration
class TestLogForwarderRealPodman:
    """The forwarder against the real libpod logs endpoint."""

    @pytest.mark.timeout(120)  # two waits for lines and one for the reader thread
    @pytest.mark.parametrize("log_driver", ["k8s-file", "journald"])
    async def test_one_request_every_line_once_and_reattach_without_replay(
        self, podman: PodmanClient, shell_image: str, log_driver: str
    ) -> None:
        """Numbered lines every 50 ms arrive once, in order, through one request.

        After cancelling and re-attaching, the second request carries
        ``since`` and the stream continues at the next number: no replay
        from line 1, no line lost, none repeated.
        """
        script = (
            "sleep 1; i=1; while [ $i -le 600 ]; do echo $i; i=$((i+1)); sleep 0.05; done; "
            "sleep 3600"
        )
        with _throwaway_container(podman, shell_image, script, log_driver) as container:
            forwarder, counting = _forwarder_for(container)
            redis, messages = _capturing_redis()
            follow = {"name": container.name, "service": "t", "instance_id": "t", "redis": redis}

            first = asyncio.create_task(forwarder._follow_container(**follow))
            await _wait_until(lambda: len(messages) >= 40, timeout=FIRST_LINES_BUDGET_S)
            reader = _reader_thread(container.name)
            await _cancel(first)
            reader.join(timeout=READER_EXIT_BUDGET_S)
            assert not reader.is_alive(), "reader thread still blocked after cancel"

            # The first attach asks for a bounded tail: where the run starts
            # depends on how fast the attach was, but it has no gap or repeat.
            phase1 = [int(m) for m in messages]
            assert phase1 == list(range(phase1[0], phase1[0] + len(phase1)))
            assert len(counting.logs_params) == 1
            assert counting.logs_params[0]["tail"] == INITIAL_TAIL_LINES
            assert counting.logs_params[0]["follow"] is True

            await asyncio.sleep(1.0)  # lines written while nobody follows
            second = asyncio.create_task(forwarder._follow_container(**follow))
            await _wait_until(
                lambda: len(messages) >= len(phase1) + 40, timeout=FIRST_LINES_BUDGET_S
            )
            await _cancel(second)

            numbers = [int(m) for m in messages]
            expected = list(range(phase1[0], phase1[0] + len(numbers)))
            assert numbers == expected, "a line was lost or repeated across the re-attach"
            assert len(counting.logs_params) == 2
            assert "since" in counting.logs_params[1]
            assert "tail" not in counting.logs_params[1]

    async def test_cancel_on_a_silent_container_ends_the_reader_thread(
        self, podman: PodmanClient, shell_image: str
    ) -> None:
        """A follow cancelled while its container is silent leaves no blocked thread."""
        with _throwaway_container(podman, shell_image, "echo ready; sleep 3600") as container:
            forwarder, _ = _forwarder_for(container)
            redis, messages = _capturing_redis()

            task = asyncio.create_task(
                forwarder._follow_container(
                    name=container.name, service="t", instance_id="t", redis=redis
                )
            )
            await _wait_until(lambda: messages == ["ready"], timeout=20)
            reader = _reader_thread(container.name)
            await asyncio.sleep(0.5)  # the reader is now blocked on a silent socket
            assert reader.is_alive()

            started = time.monotonic()
            await _cancel(task)
            reader.join(timeout=3)

            assert not reader.is_alive(), "reader thread still blocked after cancel"
            assert time.monotonic() - started < 3

    async def test_lines_of_one_write_all_arrive(
        self, podman: PodmanClient, shell_image: str
    ) -> None:
        """A multi-line write (a traceback) arrives whole, including a re-attach."""
        script = "sleep 1; printf 'tb 1\\ntb 2\\ntb 3\\n'; sleep 3600"
        with _throwaway_container(podman, shell_image, script) as container:
            forwarder, counting = _forwarder_for(container)
            redis, messages = _capturing_redis()
            follow = {"name": container.name, "service": "t", "instance_id": "t", "redis": redis}

            first = asyncio.create_task(forwarder._follow_container(**follow))
            await _wait_until(lambda: len(messages) >= 3, timeout=20)
            await _cancel(first)
            second = asyncio.create_task(forwarder._follow_container(**follow))
            await asyncio.sleep(1.0)  # the replay of the resume second
            await _cancel(second)

            assert messages == ["tb 1", "tb 2", "tb 3"]
            assert len(counting.logs_params) == 2

    @pytest.mark.timeout(60)
    async def test_normal_container_stop_logs_no_warning(
        self, podman: PodmanClient, shell_image: str
    ) -> None:
        """A container that prints and exits ends its stream at info, no warning."""
        with _throwaway_container(podman, shell_image, "sleep 1; echo one; echo two") as container:
            forwarder, _ = _forwarder_for(container)
            redis, messages = _capturing_redis()

            with patch("silvasonic.controller.log_forwarder.log") as mock_log:
                await asyncio.wait_for(
                    forwarder._follow_container(
                        name=container.name, service="t", instance_id="t", redis=redis
                    ),
                    timeout=FOLLOW_TO_END_BUDGET_S,
                )

            assert messages == ["one", "two"]
            mock_log.warning.assert_not_called()
            assert mock_log.info.call_args.args[0] == "log_forwarder.stream_ended"


def _capturing_payloads() -> tuple[AsyncMock, list[dict[str, Any]]]:
    payloads: list[dict[str, Any]] = []

    async def capture(channel: str, data: str) -> int:
        payloads.append(json.loads(data))
        return 0

    redis = AsyncMock()
    redis.publish = capture
    return redis, payloads


@pytest.mark.integration
class TestLongLinesRealPodman:
    """A JSON line longer than conmon's 8 KiB buffer, through the real logs endpoint."""

    @pytest.mark.parametrize("log_driver", ["k8s-file", "journald"])
    async def test_a_20_kib_json_line_arrives_as_one_structured_line(
        self, podman: PodmanClient, shell_image: str, log_driver: str
    ) -> None:
        size = 20 * 1024
        script = (
            f"sleep 1; head -c {size} /dev/zero | tr '\\0' A > /tmp/pad; "
            'printf \'{"event":"big","level":"error","pad":"\'; cat /tmp/pad; '
            'printf \'"}\\n\'; printf \'{"event":"after","level":"info"}\\n\''
        )
        with _throwaway_container(podman, shell_image, script, log_driver) as container:
            forwarder, _ = _forwarder_for(container)
            redis, payloads = _capturing_payloads()
            await asyncio.wait_for(
                forwarder._follow_container(
                    name=container.name, service="t", instance_id="t", redis=redis
                ),
                timeout=30,
            )

        assert [p["message"] for p in payloads] == ["big", "after"], [
            str(p["message"])[:60] for p in payloads
        ]
        big = payloads[0]
        assert big["level"] == "error"
        assert big["fields"]["truncated_fields"] == ["pad"]
        assert not any(p["level"] == "raw" for p in payloads)
