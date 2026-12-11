"""Unit tests for LogForwarder (Phase 5 — ADR-0022).

Covers:
- Container tracking lifecycle (new, removed, finished tasks)
- JSON log line parsing and enrichment
- Non-JSON fallback wrapping
- Redis publish fire-and-forget
- Graceful shutdown
- One long-lived stream per follow, read by its own daemon thread
- Start position (bounded tail, ``since``), exactly-once re-attach by timestamp
- Re-attach backoff and resume points that survive an empty listing
"""

import asyncio
import json
import socket
import struct
import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller.log_forwarder import (
    _REQUEST_TIMEOUT_S,
    INITIAL_TAIL_LINES,
    REATTACH_MAX_DELAY_S,
    RESUME_GRACE_S,
    LogForwarder,
    _frame_lines,
    _LogStream,
    _parse_log_line,
    _ReattachFilter,
    _split_timestamp,
    _StreamEnd,
)
from silvasonic.core.constants import RECONNECT_DELAY_S


# ---------------------------------------------------------------------------
# _parse_log_line tests
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestParseLogLine:
    """Tests for the _parse_log_line helper."""

    def test_valid_json_structlog(self) -> None:
        """Valid structlog JSON is parsed and enriched."""
        raw = json.dumps(
            {
                "event": "Recording started",
                "level": "info",
                "timestamp": "2026-03-14T23:00:00Z",
            }
        )
        result = _parse_log_line(
            raw,
            service="recorder",
            instance_id="mic-01",
            container_name="silvasonic-recorder-ultramic-034f",
        )

        assert result["service"] == "recorder"
        assert result["instance_id"] == "mic-01"
        assert result["container_name"] == "silvasonic-recorder-ultramic-034f"
        assert result["level"] == "info"
        assert result["message"] == "Recording started"
        assert result["timestamp"] == "2026-03-14T23:00:00Z"

    def test_json_with_message_key(self) -> None:
        """JSON with 'message' key (instead of 'event') is supported."""
        raw = json.dumps({"message": "Hello", "level": "debug"})
        result = _parse_log_line(
            raw,
            service="recorder",
            instance_id="mic-01",
            container_name="test-container",
        )
        assert result["message"] == "Hello"
        assert result["level"] == "debug"

    def test_json_without_level(self) -> None:
        """JSON without 'level' defaults to 'info'."""
        raw = json.dumps({"event": "something"})
        result = _parse_log_line(
            raw,
            service="recorder",
            instance_id="mic-01",
            container_name="test-container",
        )
        assert result["level"] == "info"

    def test_non_json_wrapped(self) -> None:
        """Non-JSON line is wrapped with level='raw'."""
        raw = "Traceback (most recent call last):"
        result = _parse_log_line(
            raw,
            service="recorder",
            instance_id="mic-01",
            container_name="test-container",
        )

        assert result["level"] == "raw"
        assert result["message"] == raw
        assert result["service"] == "recorder"
        assert "timestamp" in result

    def test_empty_string_wrapped(self) -> None:
        """Empty string after parse attempt is wrapped as raw."""
        result = _parse_log_line(
            "",
            service="recorder",
            instance_id="mic-01",
            container_name="test-container",
        )
        assert result["level"] == "raw"
        assert result["message"] == ""

    def test_preserves_exc_info(self) -> None:
        """Structlog fields like exc_info are preserved."""
        raw = json.dumps(
            {
                "event": "Error",
                "level": "error",
                "exc_info": "ValueError: bad value",
            }
        )
        result = _parse_log_line(
            raw,
            service="svc",
            instance_id="id",
            container_name="name",
        )
        assert result["exc_info"] == "ValueError: bad value"


# ---------------------------------------------------------------------------
# LogForwarder tests
# ---------------------------------------------------------------------------
def _make_forwarder(
    *,
    containers: list[dict[str, Any]] | None = None,
    is_connected: bool = True,
) -> tuple[LogForwarder, MagicMock]:
    """Create a LogForwarder with a mocked PodmanClient.

    Returns (forwarder, mock_podman_client).
    """
    mock_podman = MagicMock()
    mock_podman.is_connected = is_connected
    mock_podman.list_managed_containers.return_value = containers or []

    forwarder = LogForwarder(mock_podman, redis_url="redis://localhost:6379/0")
    return forwarder, mock_podman


@pytest.mark.unit
class TestLogForwarderSync:
    """Tests for _sync_follow_tasks logic."""

    async def test_no_containers_no_tasks(self) -> None:
        """No managed containers → no follow tasks spawned."""
        forwarder, _ = _make_forwarder(containers=[])
        mock_redis = AsyncMock()

        with patch(
            "silvasonic.controller.log_forwarder.asyncio.to_thread",
            new_callable=AsyncMock,
            return_value=[],
        ):
            await forwarder._sync_follow_tasks(mock_redis)

        assert len(forwarder._follow_tasks) == 0

    async def test_new_container_spawns_follow_task(self) -> None:
        """New worker container detected → follow task created."""
        containers: list[dict[str, Any]] = [
            {
                "id": "abc123",
                "name": "silvasonic-birdnet",
                "status": "running",
                "labels": {
                    "io.silvasonic.service": "birdnet",
                    "io.silvasonic.device_id": "birdnet",
                },
            },
        ]
        forwarder, _ = _make_forwarder(containers=containers)
        mock_redis = AsyncMock()

        with (
            patch(
                "silvasonic.controller.log_forwarder.asyncio.to_thread",
                new_callable=AsyncMock,
                return_value=containers,
            ),
            patch.object(
                forwarder,
                "_follow_container",
                new_callable=AsyncMock,
            ),
        ):
            await forwarder._sync_follow_tasks(mock_redis)

        assert "silvasonic-birdnet" in forwarder._follow_tasks

    async def test_recorder_container_is_ignored(self) -> None:
        """Native Recorders log to journald; any container labelled recorder is ignored."""
        containers: list[dict[str, Any]] = [
            {
                "id": "rec123",
                "name": "silvasonic-recorder-ultramic-034f",
                "status": "running",
                "labels": {
                    "io.silvasonic.service": "recorder",
                    "io.silvasonic.device_id": "0869-0389-00000000034F",
                },
            },
        ]
        forwarder, _ = _make_forwarder(containers=containers)
        mock_redis = AsyncMock()

        with (
            patch(
                "silvasonic.controller.log_forwarder.asyncio.to_thread",
                new_callable=AsyncMock,
                return_value=containers,
            ),
            patch.object(
                forwarder,
                "_follow_container",
                new_callable=AsyncMock,
            ),
        ):
            await forwarder._sync_follow_tasks(mock_redis)

        assert forwarder._follow_tasks == {}

    async def test_removed_container_cancels_task(self) -> None:
        """Container disappears from a non-empty listing → follow task cancelled."""
        listed = [{"id": "k1", "name": "kept-container", "labels": {}}]
        forwarder, _ = _make_forwarder(containers=listed)
        mock_redis = AsyncMock()

        # Pre-populate follow tasks
        mock_task = MagicMock(spec=asyncio.Task)
        mock_task.done.return_value = False
        forwarder._follow_tasks["old-container"] = mock_task
        kept_task = MagicMock(spec=asyncio.Task)
        kept_task.done.return_value = False
        forwarder._follow_tasks["kept-container"] = kept_task

        with patch(
            "silvasonic.controller.log_forwarder.asyncio.to_thread",
            new_callable=AsyncMock,
            return_value=listed,
        ):
            await forwarder._sync_follow_tasks(mock_redis)

        mock_task.cancel.assert_called_once()
        kept_task.cancel.assert_not_called()
        assert "old-container" not in forwarder._follow_tasks

    async def test_finished_tasks_cleaned_up(self) -> None:
        """Completed follow tasks are removed from the tracking map."""
        forwarder, _ = _make_forwarder(containers=[])
        mock_redis = AsyncMock()

        # Pre-populate a finished task
        mock_task = MagicMock(spec=asyncio.Task)
        mock_task.done.return_value = True
        forwarder._follow_tasks["finished-container"] = mock_task

        with patch(
            "silvasonic.controller.log_forwarder.asyncio.to_thread",
            new_callable=AsyncMock,
            return_value=[],
        ):
            await forwarder._sync_follow_tasks(mock_redis)

        assert "finished-container" not in forwarder._follow_tasks

    async def test_not_connected_noop(self) -> None:
        """If Podman is not connected, sync is a no-op."""
        forwarder, _ = _make_forwarder(is_connected=False)
        mock_redis = AsyncMock()

        await forwarder._sync_follow_tasks(mock_redis)

        assert len(forwarder._follow_tasks) == 0

    async def test_labels_extracted_correctly(self) -> None:
        """Container labels are used for service and instance_id."""
        containers: list[dict[str, Any]] = [
            {
                "id": "xyz789",
                "name": "silvasonic-birdnet",
                "status": "running",
                "labels": {
                    "io.silvasonic.service": "birdnet",
                    "io.silvasonic.device_id": "birdnet",
                },
            },
        ]
        forwarder, _ = _make_forwarder(containers=containers)
        mock_redis = AsyncMock()

        follow_calls: list[dict[str, Any]] = []

        async def capture_follow(**kwargs: Any) -> None:
            follow_calls.append(kwargs)

        with (
            patch(
                "silvasonic.controller.log_forwarder.asyncio.to_thread",
                new_callable=AsyncMock,
                return_value=containers,
            ),
            patch.object(
                forwarder,
                "_follow_container",
                side_effect=capture_follow,
            ),
        ):
            await forwarder._sync_follow_tasks(mock_redis)
            await asyncio.sleep(0)

        assert "silvasonic-birdnet" in forwarder._follow_tasks
        assert len(follow_calls) == 1
        assert follow_calls[0]["service"] == "birdnet"
        assert follow_calls[0]["instance_id"] == "birdnet"


@pytest.mark.unit
class TestLogForwarderShutdown:
    """Tests for graceful shutdown."""

    async def test_cancel_all_tasks(self) -> None:
        """_cancel_all_tasks cancels all active follow tasks."""
        forwarder, _ = _make_forwarder()

        task1 = MagicMock(spec=asyncio.Task)
        task1.done.return_value = False
        task1.cancel.return_value = None

        task2 = MagicMock(spec=asyncio.Task)
        task2.done.return_value = False
        task2.cancel.return_value = None

        forwarder._follow_tasks = {"c1": task1, "c2": task2}

        with patch(
            "silvasonic.controller.log_forwarder.asyncio.gather",
            new_callable=AsyncMock,
        ):
            await forwarder._cancel_all_tasks()

        task1.cancel.assert_called_once()
        task2.cancel.assert_called_once()
        assert len(forwarder._follow_tasks) == 0

    async def test_cancel_all_tasks_empty(self) -> None:
        """_cancel_all_tasks is safe to call with no tasks."""
        forwarder, _ = _make_forwarder()
        await forwarder._cancel_all_tasks()
        assert len(forwarder._follow_tasks) == 0


# ---------------------------------------------------------------------------
# A logs request over a real socket pair
# ---------------------------------------------------------------------------
def _frame(data: bytes) -> bytes:
    """Wrap data in a libpod multiplexed-stream frame (stdout)."""
    return struct.pack(">BxxxL", 1, len(data)) + data


class _SocketResponse:
    """A streamed logs response whose body comes through a real socket pair.

    The forwarder reads it with ``podman.api.stream_frames`` like a real one;
    the test writes frames into the other end.  ``raw.connection.sock`` is
    the reading socket, so cancellation can shut it down as it does in
    production.
    """

    def __init__(self, *, error: BaseException | None = None) -> None:
        self.sock, self._writer = socket.socketpair()
        self.raw = SimpleNamespace(
            read=self._read,
            shutdown=self._shutdown,
            connection=SimpleNamespace(sock=self.sock),
        )
        self.closed = False
        self._error = error

    def _read(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = self.sock.recv(size - len(data))
            if not chunk:
                if self._error is not None:
                    raise self._error
                break
            data += chunk
        return data

    def _shutdown(self) -> None:
        # Like urllib3 2.8: once the response is closed, shutdown() refuses.
        if self.closed:
            raise ValueError("Cannot shutdown socket as self._sock_shutdown is not set")
        self.sock.shutdown(socket.SHUT_RD)

    def write(self, *lines: bytes) -> None:
        """Send log lines as frames."""
        for line in lines:
            self._writer.sendall(_frame(line))

    def end(self) -> None:
        """End the stream (the container stopped)."""
        self._writer.shutdown(socket.SHUT_WR)

    def raise_for_status(self) -> None:
        """A successful response."""

    def close(self) -> None:
        """Close both ends."""
        self.closed = True
        self.sock.close()
        self._writer.close()


class _FakeContainer:
    """A container whose every logs request gets a fresh response.

    ``fill`` writes into each new response; by default every request starts
    at the first line and ends, which is what Podman does without ``since``
    for a stopped container.  A mock that hands out one shared iterator would
    hide a forwarder that opens the stream again and again.
    """

    def __init__(
        self,
        lines: list[bytes] | None = None,
        *,
        container_id: str = "abc123",
        end: bool = True,
        error: BaseException | None = None,
    ) -> None:
        self.id = container_id
        self.responses: list[_SocketResponse] = []
        self._lines = lines or []
        self._end = end
        self._error = error
        self.client = MagicMock()
        self.client.get.side_effect = self._get

    def _get(
        self, path: str, *, stream: bool, params: dict[str, Any], timeout: Any
    ) -> _SocketResponse:
        assert path == f"/containers/{self.id}/logs"
        assert stream is True
        assert timeout is not None
        response = _SocketResponse(error=self._error)
        self.responses.append(response)
        response.write(*self._lines)
        if self._end:
            response.end()
        return response

    @property
    def params(self) -> dict[str, Any]:
        """Query parameters of the last logs request."""
        return dict(self.client.get.call_args.kwargs["params"])


def _container_with_log(lines: list[bytes], *, container_id: str = "abc123") -> _FakeContainer:
    """Return a container whose every logs request starts at the first line."""
    return _FakeContainer(lines, container_id=container_id)


async def _run_inline(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Stand in for ``asyncio.to_thread``: run the call in the event loop."""
    return fn(*args, **kwargs)


def _capturing_redis() -> tuple[AsyncMock, list[dict[str, Any]]]:
    """Return a Redis mock and the list its ``publish`` appends payloads to."""
    published: list[dict[str, Any]] = []

    async def capture(channel: str, data: str) -> int:
        published.append(json.loads(data))
        return 0

    redis = AsyncMock()
    redis.publish = capture
    return redis, published


async def _follow(forwarder: LogForwarder, redis: Any, name: str = "birdnet") -> None:
    with patch("silvasonic.controller.log_forwarder.asyncio.to_thread", side_effect=_run_inline):
        await asyncio.wait_for(
            forwarder._follow_container(
                name=name, service="birdnet", instance_id="birdnet", redis=redis
            ),
            timeout=5,
        )


async def _wait_until(condition: Any, timeout: float = 5.0) -> None:
    """Poll ``condition()`` until it is true or fail after ``timeout``."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        await asyncio.sleep(0.01)


def _reader_threads(name: str = "birdnet") -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == f"logfwd-{name}"]


def _ts_line(second: int, nanos: int, text: str) -> bytes:
    """A log line with libpod's ``timestamps=true`` prefix (UTC)."""
    stamp = datetime.fromtimestamp(second, UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{stamp}.{nanos:09d}Z {text}\n".encode()


@pytest.mark.unit
class TestLogForwarderPublish:
    """Tests for log payload publishing."""

    async def test_publishes_json_log_line(self) -> None:
        """Valid JSON log line is parsed, enriched, and published."""
        forwarder, mock_podman = _make_forwarder()
        mock_podman.containers.get.return_value = _container_with_log(
            [b'{"event": "Recording started", "level": "info"}\n']
        )
        redis, published = _capturing_redis()

        await _follow(forwarder, redis, name="test-container")

        assert len(published) == 1
        payload = published[0]
        assert payload["service"] == "birdnet"
        assert payload["container_name"] == "test-container"
        assert payload["message"] == "Recording started"
        assert payload["level"] == "info"

    async def test_publishes_non_json_fallback(self) -> None:
        """Non-JSON stdout is wrapped and published with level='raw'."""
        forwarder, mock_podman = _make_forwarder()
        mock_podman.containers.get.return_value = _container_with_log(
            [b"Python startup banner v3.13\n"]
        )
        redis, published = _capturing_redis()

        await _follow(forwarder, redis)

        assert published[0]["level"] == "raw"
        assert published[0]["message"] == "Python startup banner v3.13"


# ---------------------------------------------------------------------------
# run() main loop tests (L127-148)
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestLogForwarderRun:
    """Tests for the run() main loop."""

    async def test_run_cancelled_cleans_up(self) -> None:
        """CancelledError in run() cancels all follow tasks and re-raises."""
        forwarder, _ = _make_forwarder()

        call_count = 0

        async def mock_sync(redis: Any) -> None:
            nonlocal call_count
            call_count += 1
            raise asyncio.CancelledError

        mock_redis = AsyncMock()

        with (
            patch.object(forwarder, "_sync_follow_tasks", side_effect=mock_sync),
            patch.object(forwarder, "_cancel_all_tasks", new_callable=AsyncMock) as mock_cancel,
            patch("redis.asyncio.from_url", return_value=mock_redis),
            pytest.raises(asyncio.CancelledError),
        ):
            await forwarder.run()

        mock_cancel.assert_awaited_once()

    async def test_run_reconnects_on_error(self) -> None:
        """Generic exception in run() triggers reconnect with backoff."""
        forwarder, _ = _make_forwarder()

        call_count = 0

        async def mock_sync(redis: Any) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ConnectionError("Redis down")
            # Second call: cancel to stop the loop
            raise asyncio.CancelledError

        mock_redis = AsyncMock()

        with (
            patch.object(forwarder, "_sync_follow_tasks", side_effect=mock_sync),
            patch.object(forwarder, "_cancel_all_tasks", new_callable=AsyncMock) as mock_cancel,
            patch("redis.asyncio.from_url", return_value=mock_redis),
            patch(
                "silvasonic.controller.log_forwarder.asyncio.sleep",
                new_callable=AsyncMock,
            ) as mock_sleep,
            pytest.raises(asyncio.CancelledError),
        ):
            await forwarder.run()

        # First error → _cancel_all_tasks + sleep(5), then CancelledError → _cancel_all_tasks
        assert mock_cancel.await_count >= 1
        # Verify reconnect sleep was called with centralized delay
        mock_sleep.assert_any_call(RECONNECT_DELAY_S)

    async def test_run_closes_redis_in_finally(self) -> None:
        """Redis connection is closed in the finally block."""
        forwarder, _ = _make_forwarder()

        async def mock_sync(redis: Any) -> None:
            raise asyncio.CancelledError

        mock_redis = AsyncMock()

        with (
            patch.object(forwarder, "_sync_follow_tasks", side_effect=mock_sync),
            patch.object(forwarder, "_cancel_all_tasks", new_callable=AsyncMock),
            patch("redis.asyncio.from_url", return_value=mock_redis),
            pytest.raises(asyncio.CancelledError),
        ):
            await forwarder.run()

        mock_redis.aclose.assert_awaited_once()


# ---------------------------------------------------------------------------
# Reading the stream to its end, and a stream that cannot be opened
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestReadToEndOfStream:
    """Tests for reading a stream to its end and for a failing request."""

    async def test_more_lines_than_one_batch_are_all_published(self) -> None:
        """Every line of a stream is published, however many there are."""
        forwarder, mock_podman = _make_forwarder()
        mock_podman.containers.get.return_value = _container_with_log(
            [f"line {i}\n".encode() for i in range(15)]
        )
        redis, published = _capturing_redis()

        await _follow(forwarder, redis)

        assert len(published) == 15

    async def test_failing_logs_call_ends_the_follow(self) -> None:
        """A failing logs request ends the follow without raising."""
        forwarder, mock_podman = _make_forwarder()
        container = _FakeContainer()
        container.client.get.side_effect = RuntimeError("container dead")
        mock_podman.containers.get.return_value = container

        await _follow(forwarder, AsyncMock())

        assert container.client.get.call_count == 1


# ---------------------------------------------------------------------------
# _follow_container error paths
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestFollowContainerErrors:
    """Tests for _follow_container exception handling."""

    async def test_publish_failure_continues(self) -> None:
        """Redis publish failure doesn't crash the follow loop."""
        forwarder, mock_podman = _make_forwarder()
        mock_podman.containers.get.return_value = _container_with_log(
            [b'{"event": "line1", "level": "info"}\n', b"line2\n"]
        )
        attempts: list[str] = []

        async def fail_publish(channel: str, data: str) -> None:
            attempts.append(data)
            raise ConnectionError("Redis disconnected")

        redis = AsyncMock()
        redis.publish = fail_publish

        await _follow(forwarder, redis)

        assert len(attempts) == 2

    async def test_follow_cancelled_re_raises(self) -> None:
        """CancelledError in _follow_container is re-raised."""
        forwarder, _ = _make_forwarder()

        async def cancel_on_get(fn: Any, *args: Any, **kwargs: Any) -> Any:
            raise asyncio.CancelledError

        with (
            patch(
                "silvasonic.controller.log_forwarder.asyncio.to_thread",
                side_effect=cancel_on_get,
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await forwarder._follow_container(
                name="cancel-test",
                service="recorder",
                instance_id="mic-01",
                redis=AsyncMock(),
            )

    async def test_follow_generic_exception_caught(self) -> None:
        """Generic exception in _follow_container is caught (not re-raised)."""
        forwarder, _ = _make_forwarder()

        async def raise_error(fn: Any, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("podman socket error")

        with patch(
            "silvasonic.controller.log_forwarder.asyncio.to_thread",
            side_effect=raise_error,
        ):
            # Should not raise — generic exceptions are caught
            await forwarder._follow_container(
                name="generic-error",
                service="recorder",
                instance_id="mic-01",
                redis=AsyncMock(),
            )


# ---------------------------------------------------------------------------
# Edge case: JSON array (non-dict) fallback
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestParseLogLineEdgeCases:
    """Additional edge cases for _parse_log_line."""

    def test_json_array_wrapped_as_raw(self) -> None:
        """A valid JSON array (not dict) is treated as non-JSON (raw)."""
        raw = json.dumps([1, 2, 3])
        result = _parse_log_line(
            raw,
            service="svc",
            instance_id="id",
            container_name="name",
        )
        assert result["level"] == "raw"
        assert result["message"] == raw

    def test_json_number_wrapped_as_raw(self) -> None:
        """A valid JSON number (not dict) is treated as non-JSON (raw)."""
        result = _parse_log_line(
            "42",
            service="svc",
            instance_id="id",
            container_name="name",
        )
        assert result["level"] == "raw"
        assert result["message"] == "42"


# ---------------------------------------------------------------------------
# One open stream per follow task
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestOneStreamPerFollow:
    """The follow task opens a container's log once and reads it to the end.

    Regression: the forwarder asked Podman for the log again after every ten
    lines.  Each request started at the container's first line, so a
    container with ten or more lines was requested about 120 times a second
    on a Raspberry Pi 5, and the same ten lines went to Redis without end.
    """

    async def test_log_is_requested_once(self) -> None:
        """A log longer than the old batch size costs one logs request."""
        forwarder, mock_podman = _make_forwarder()
        container = _container_with_log([f"line {i}\n".encode() for i in range(25)])
        mock_podman.containers.get.return_value = container
        redis, _ = _capturing_redis()

        await _follow(forwarder, redis)

        assert container.client.get.call_count == 1

    async def test_each_line_is_published_once_in_order(self) -> None:
        """No line is repeated or skipped."""
        forwarder, mock_podman = _make_forwarder()
        mock_podman.containers.get.return_value = _container_with_log(
            [f"line {i}\n".encode() for i in range(25)]
        )
        redis, published = _capturing_redis()

        await _follow(forwarder, redis)

        assert [p["message"] for p in published] == [f"line {i}" for i in range(25)]

    async def test_hundred_lines_arriving_over_time_cost_one_request(self) -> None:
        """Lines written while the stream is open arrive through that stream.

        On the old code this made eleven requests (one per ten lines) and
        published the first ten lines again and again.
        """
        forwarder, mock_podman = _make_forwarder()
        container = _FakeContainer(end=False)
        mock_podman.containers.get.return_value = container
        redis, published = _capturing_redis()

        def write_over_time() -> None:
            while not container.responses:
                time.sleep(0.005)
            response = container.responses[0]
            for start in range(0, 100, 10):
                response.write(*(f"line {i}\n".encode() for i in range(start, start + 10)))
                time.sleep(0.02)
            response.end()

        writer = threading.Thread(target=write_over_time, daemon=True)
        writer.start()
        await _follow(forwarder, redis)
        writer.join(timeout=5)

        assert container.client.get.call_count == 1
        assert [p["message"] for p in published] == [f"line {i}" for i in range(100)]

    async def test_line_is_published_while_the_stream_stays_open(self) -> None:
        """A line reaches Redis when it is written, not when more follow it."""
        forwarder, mock_podman = _make_forwarder()
        container = _FakeContainer([b"first\n"], end=False)
        mock_podman.containers.get.return_value = container
        redis, published = _capturing_redis()

        task = asyncio.create_task(_follow(forwarder, redis))
        await _wait_until(lambda: len(published) == 1)
        assert not task.done()

        container.responses[0].write(b"second\n")
        container.responses[0].end()
        await task

        assert [p["message"] for p in published] == ["first", "second"]

    async def test_blank_lines_are_not_published(self) -> None:
        """A blank line neither ends the follow nor reaches Redis."""
        forwarder, mock_podman = _make_forwarder()
        mock_podman.containers.get.return_value = _container_with_log([b"one\n", b"\n", b"two\n"])
        redis, published = _capturing_redis()

        await _follow(forwarder, redis)

        assert [p["message"] for p in published] == ["one", "two"]

    async def test_stream_that_fails_midway_keeps_what_it_read(self) -> None:
        """A read error ends the follow; the lines before it are published."""
        forwarder, mock_podman = _make_forwarder()
        container = _FakeContainer([b"before\n"], error=ConnectionError("podman went away"))
        mock_podman.containers.get.return_value = container
        redis, published = _capturing_redis()

        await _follow(forwarder, redis)

        assert [p["message"] for p in published] == ["before"]
        assert container.client.get.call_count == 1


@pytest.mark.unit
class TestStartPosition:
    """Where a (re-)attach starts reading."""

    async def test_first_follow_asks_for_a_bounded_tail(self) -> None:
        """Without a resume point, the request asks for the last lines only.

        A Controller restart must not replay hours of a chatty log.
        """
        forwarder, mock_podman = _make_forwarder()
        container = _container_with_log([b"one\n"])
        mock_podman.containers.get.return_value = container
        redis, _ = _capturing_redis()

        await _follow(forwarder, redis)

        params = container.params
        assert params["tail"] == INITIAL_TAIL_LINES
        assert "since" not in params
        assert params["follow"] is True
        assert params["timestamps"] is True

    async def test_second_follow_resumes_where_the_first_ended(self) -> None:
        """Without timestamps, the next follow resumes at the second of the last line."""
        forwarder, mock_podman = _make_forwarder()
        container = _container_with_log([b"one\n"])
        mock_podman.containers.get.return_value = container
        redis, _ = _capturing_redis()

        with patch("silvasonic.controller.log_forwarder.time.time", return_value=1_700_000_000.7):
            await _follow(forwarder, redis)
        await _follow(forwarder, redis)

        assert container.client.get.call_count == 2
        assert container.params["since"] == 1_700_000_000
        assert "tail" not in container.params

    async def test_recreated_container_starts_with_a_tail(self) -> None:
        """A container with a new ID has no resume point."""
        forwarder, mock_podman = _make_forwarder()
        redis, _ = _capturing_redis()
        old = _container_with_log([b"one\n"], container_id="old-id")
        new = _container_with_log([b"one\n"], container_id="new-id")

        mock_podman.containers.get.return_value = old
        await _follow(forwarder, redis)
        mock_podman.containers.get.return_value = new
        await _follow(forwarder, redis)

        assert "since" not in new.params
        assert new.params["tail"] == INITIAL_TAIL_LINES

    async def test_cancelled_follow_leaves_a_resume_point(self) -> None:
        """A follow cancelled while reading still records where it stopped."""
        forwarder, mock_podman = _make_forwarder()
        container = _FakeContainer([b"one\n"], end=False)
        mock_podman.containers.get.return_value = container
        redis, published = _capturing_redis()

        task = asyncio.create_task(_follow(forwarder, redis))
        await _wait_until(lambda: len(published) == 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert "abc123" in forwarder._resume_at


@pytest.mark.unit
class TestTimestamps:
    """The timestamp prefix: stripped, and the key for exactly-once re-attach."""

    def test_split_timestamp(self) -> None:
        """The prefix is parsed to nanoseconds and removed from the line."""
        ns, text = _split_timestamp("2026-12-05T22:26:17.026658000+01:00 hello world")
        assert text == "hello world"
        assert ns == 1_796_505_977_026_658_000

    def test_line_without_parsable_prefix_is_unchanged(self) -> None:
        """A line without a prefix is returned as it is."""
        assert _split_timestamp("no prefix here") == (None, "no prefix here")
        assert _split_timestamp("2026-13-45T99:99:99Z x") == (None, "2026-13-45T99:99:99Z x")

    async def test_prefix_does_not_reach_the_payload(self) -> None:
        """``message`` and the parsed JSON fields carry the line without prefix."""
        forwarder, mock_podman = _make_forwarder()
        mock_podman.containers.get.return_value = _container_with_log(
            [
                _ts_line(1_700_000_000, 1, '{"event": "started", "level": "info"}'),
                _ts_line(1_700_000_000, 2, "plain text"),
            ]
        )
        redis, published = _capturing_redis()

        await _follow(forwarder, redis)

        assert [(p["level"], p["message"]) for p in published] == [
            ("info", "started"),
            ("raw", "plain text"),
        ]

    async def test_reattach_neither_loses_nor_repeats_a_line(self) -> None:
        """The second stream starts at the second of the last forwarded line.

        Lines of that second that were forwarded already are dropped by their
        timestamp, so every line is published exactly once.
        """
        forwarder, mock_podman = _make_forwarder()
        first = [_ts_line(1_700_000_000, n, f"line {n}") for n in (1, 2, 3)]
        # ``since`` replays the whole second: lines 1-3 again, then line 4
        second = [*first, _ts_line(1_700_000_001, 0, "line 4")]
        container = _FakeContainer(first)
        mock_podman.containers.get.return_value = container
        redis, published = _capturing_redis()

        await _follow(forwarder, redis)
        container._lines = second
        await _follow(forwarder, redis)

        assert container.params["since"] == 1_700_000_000
        assert [p["message"] for p in published] == ["line 1", "line 2", "line 3", "line 4"]


@pytest.mark.unit
class TestReaderThread:
    """Each stream has its own daemon thread, and cancellation ends it."""

    async def test_reader_runs_in_its_own_daemon_thread(self) -> None:
        """The blocking read does not occupy asyncio's default executor."""
        forwarder, mock_podman = _make_forwarder()
        mock_podman.containers.get.return_value = _FakeContainer([b"one\n"], end=False)
        redis, published = _capturing_redis()

        task = asyncio.create_task(_follow(forwarder, redis))
        await _wait_until(lambda: len(published) == 1)
        threads = _reader_threads()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(threads) == 1
        assert threads[0].daemon

    async def test_cancel_on_a_silent_stream_ends_the_reader(self) -> None:
        """Cancelling wakes the blocked read; the thread closes the response."""
        forwarder, mock_podman = _make_forwarder()
        container = _FakeContainer([b"one\n"], end=False)
        mock_podman.containers.get.return_value = container
        redis, published = _capturing_redis()

        task = asyncio.create_task(_follow(forwarder, redis))
        await _wait_until(lambda: len(published) == 1)
        (reader,) = _reader_threads()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        reader.join(timeout=3)
        assert not reader.is_alive()
        assert container.responses[0].closed

    async def test_full_queue_drops_lines_but_keeps_the_end(self) -> None:
        """Lines beyond the queue bound are dropped; the end marker never is."""
        loop = asyncio.get_running_loop()
        stream = _LogStream(_FakeContainer(), {}, name="x", loop=loop)
        stream.queue = asyncio.Queue(maxsize=2)

        for item in ("a", "b", "c"):
            stream._offer(item)
        stream._offer(_StreamEnd(None))

        assert stream.dropped == 2
        assert stream.queue.get_nowait() == "b"
        assert isinstance(stream.queue.get_nowait(), _StreamEnd)


@pytest.mark.unit
class TestStreamEndReporting:
    """A stream that ends or fails is reported once at warning."""

    async def test_failing_stream_is_logged_at_warning(self) -> None:
        """The warning names the container and the error."""
        forwarder, mock_podman = _make_forwarder()
        container = _FakeContainer()
        container.client.get.side_effect = ConnectionError("socket gone")
        mock_podman.containers.get.return_value = container

        with patch("silvasonic.controller.log_forwarder.log") as mock_log:
            await _follow(forwarder, AsyncMock())

        mock_log.warning.assert_called_once()
        event, kwargs = mock_log.warning.call_args.args[0], mock_log.warning.call_args.kwargs
        assert event == "log_forwarder.stream_failed"
        assert kwargs["name"] == "birdnet"
        assert "socket gone" in kwargs["error"]

    async def test_failing_container_lookup_is_logged_at_warning(self) -> None:
        """A follow that fails before streaming is not hidden at debug."""
        forwarder, mock_podman = _make_forwarder()
        mock_podman.containers.get.side_effect = RuntimeError("no such container")

        with patch("silvasonic.controller.log_forwarder.log") as mock_log:
            await _follow(forwarder, AsyncMock())

        mock_log.warning.assert_called_once()
        assert "no such container" in mock_log.warning.call_args.kwargs["error"]


_BIRDNET = {"id": "abc123", "name": "silvasonic-birdnet", "labels": {}}


@pytest.mark.unit
class TestReattachBackoff:
    """A container whose stream ended is attached again after a backoff."""

    async def test_ended_follow_is_not_restarted_on_the_next_poll(self) -> None:
        """One poll after the end: no new task, so no new logs request."""
        forwarder, _ = _make_forwarder(containers=[_BIRDNET])
        finished = MagicMock(spec=asyncio.Task)
        finished.done.return_value = True
        forwarder._follow_tasks["silvasonic-birdnet"] = finished

        with patch.object(forwarder, "_follow_container", new_callable=AsyncMock) as follow:
            await forwarder._sync_follow_tasks(AsyncMock())
            await forwarder._sync_follow_tasks(AsyncMock())

        follow.assert_not_called()
        assert "silvasonic-birdnet" not in forwarder._follow_tasks
        due, delay = forwarder._retry["silvasonic-birdnet"]
        assert delay == RECONNECT_DELAY_S
        assert due > time.monotonic()

    async def test_follow_is_restarted_once_the_backoff_has_passed(self) -> None:
        """When the backoff is due, the next poll attaches again."""
        forwarder, _ = _make_forwarder(containers=[_BIRDNET])
        forwarder._retry["silvasonic-birdnet"] = (time.monotonic() - 1, RECONNECT_DELAY_S)

        with patch.object(forwarder, "_follow_container", new_callable=AsyncMock):
            await forwarder._sync_follow_tasks(AsyncMock())
            await forwarder._cancel_all_tasks()

        assert forwarder._retry["silvasonic-birdnet"][1] == RECONNECT_DELAY_S

    def test_backoff_doubles_up_to_the_cap_and_resets_after_a_long_stream(self) -> None:
        """Short-lived streams double the delay; a long one starts over."""
        forwarder, _ = _make_forwarder()
        name = "silvasonic-birdnet"
        delays = []
        for _ in range(6):
            forwarder._started_at[name] = 100.0
            forwarder._schedule_retry(name, now=101.0)
            delays.append(forwarder._retry[name][1])
        forwarder._started_at[name] = 100.0
        forwarder._schedule_retry(name, now=100.0 + REATTACH_MAX_DELAY_S)

        assert delays == [5.0, 10.0, 20.0, 40.0, 60.0, 60.0]
        assert forwarder._retry[name][1] == RECONNECT_DELAY_S


@pytest.mark.unit
class TestResumePointsSurviveAnEmptyListing:
    """A failed listing (an empty list) must not make every log start over."""

    async def test_empty_listing_keeps_resume_points(self) -> None:
        """Resume points outlive one empty listing."""
        forwarder, _ = _make_forwarder(containers=[])
        forwarder._resume_at = {"abc123": 1_700_000_000}
        forwarder._last_line = {"abc123": (1_700_000_000_000_000_000, 1)}

        await forwarder._sync_follow_tasks(AsyncMock())

        assert forwarder._resume_at == {"abc123": 1_700_000_000}
        assert "abc123" in forwarder._last_line

    async def test_container_back_in_the_listing_resumes_with_since(self) -> None:
        """After an empty listing, the container is followed from its resume point."""
        forwarder, mock_podman = _make_forwarder(containers=[])
        forwarder._resume_at = {"abc123": 1_700_000_000}
        await forwarder._sync_follow_tasks(AsyncMock())

        mock_podman.list_managed_containers.return_value = [_BIRDNET]
        await forwarder._sync_follow_tasks(AsyncMock())

        assert "abc123" not in forwarder._forget_at
        assert forwarder._stream_params("abc123")["since"] == 1_700_000_000

    async def test_resume_points_are_forgotten_after_the_grace_period(self) -> None:
        """Containers that stay away lose their resume points eventually."""
        forwarder, _ = _make_forwarder(containers=[_BIRDNET])
        forwarder._resume_at = {"abc123": 1, "gone": 2}
        forwarder._last_line = {"gone": (2_000_000_000, 1)}
        forwarder._forget_at = {"gone": time.monotonic() - 1}

        with patch.object(forwarder, "_follow_container", new_callable=AsyncMock):
            await forwarder._sync_follow_tasks(AsyncMock())
            await forwarder._cancel_all_tasks()

        assert forwarder._resume_at == {"abc123": 1}
        assert forwarder._last_line == {}

    def test_grace_period_is_set_on_first_absence(self) -> None:
        """The grace period starts when the container first goes missing."""
        forwarder, _ = _make_forwarder()
        forwarder._resume_at = {"gone": 2}

        forwarder._expire_resume_points(set(), now=1000.0)

        assert forwarder._forget_at == {"gone": 1000.0 + RESUME_GRACE_S}
        assert forwarder._resume_at == {"gone": 2}


@pytest.mark.unit
class TestNothingIsFilteredInARunningStream:
    """De-duplication applies to the re-attach overlap only.

    Regression (review of the first hardening): every line with the same or
    an older timestamp than the line before it was dropped, so a traceback
    flushed in one write kept only its first line, and after the clock
    stepped back the live log went silent.
    """

    async def test_burst_with_one_timestamp_is_forwarded_whole(self) -> None:
        """Several lines with one timestamp all arrive."""
        forwarder, mock_podman = _make_forwarder()
        mock_podman.containers.get.return_value = _container_with_log(
            [
                _ts_line(1_700_000_000, 0, "Traceback (most recent call last):"),
                _ts_line(1_700_000_000, 0, "  File x, line 1"),
                _ts_line(1_700_000_000, 0, "ValueError: boom"),
            ]
        )
        redis, published = _capturing_redis()

        await _follow(forwarder, redis)

        assert [p["message"] for p in published] == [
            "Traceback (most recent call last):",
            "  File x, line 1",
            "ValueError: boom",
        ]
        assert forwarder._last_line["abc123"] == (1_700_000_000_000_000_000, 3)

    async def test_clock_step_back_in_a_running_stream(self) -> None:
        """Lines after a backward clock step arrive; the resume point follows them."""
        forwarder, mock_podman = _make_forwarder()
        mock_podman.containers.get.return_value = _container_with_log(
            [
                _ts_line(1_700_000_360, 0, "before step"),
                _ts_line(1_700_000_000, 0, "clock stepped back 6 min"),
                _ts_line(1_700_000_001, 0, "still talking"),
            ]
        )
        redis, published = _capturing_redis()

        await _follow(forwarder, redis)

        assert [p["message"] for p in published] == [
            "before step",
            "clock stepped back 6 min",
            "still talking",
        ]
        assert forwarder._resume_at["abc123"] == 1_700_000_001


@pytest.mark.unit
class TestReattachOverlap:
    """What a ``since`` re-attach replays is skipped, and nothing more."""

    async def test_identical_timestamps_across_a_reattach(self) -> None:
        """At the resume timestamp, exactly the lines forwarded before are skipped."""
        forwarder, mock_podman = _make_forwarder()
        first = [_ts_line(1_700_000_000, 5, f"a{n}") for n in (1, 2)]
        # The replay of that second: an older line, a1, a2, then a3 with the
        # same timestamp (written after the first stream ended) and b.
        second = [
            _ts_line(1_700_000_000, 1, "older"),
            *first,
            _ts_line(1_700_000_000, 5, "a3"),
            _ts_line(1_700_000_000, 9, "b"),
            _ts_line(1_700_000_000, 2, "older again, after the overlap"),
        ]
        container = _FakeContainer(first)
        mock_podman.containers.get.return_value = container
        redis, published = _capturing_redis()

        await _follow(forwarder, redis)
        container._lines = second
        await _follow(forwarder, redis)

        assert container.params["since"] == 1_700_000_000
        assert [p["message"] for p in published] == [
            "a1",
            "a2",
            "a3",
            "b",
            "older again, after the overlap",
        ]

    async def test_resume_point_in_the_future_is_not_used(self) -> None:
        """After the clock stepped back, ``since`` is now and nothing is filtered."""
        forwarder, mock_podman = _make_forwarder()
        future = int(time.time()) + 3600
        forwarder._resume_at["abc123"] = future
        forwarder._last_line["abc123"] = (future * 1_000_000_000, 1)
        now = int(time.time())
        container = _container_with_log([_ts_line(now, 0, "live again")])
        mock_podman.containers.get.return_value = container
        redis, published = _capturing_redis()

        await _follow(forwarder, redis)

        assert container.params["since"] <= int(time.time())
        assert [p["message"] for p in published] == ["live again"]
        assert forwarder._resume_at["abc123"] == now

    def test_filter_stops_at_the_first_newer_line(self) -> None:
        """Once past the overlap, an older timestamp is forwarded."""
        overlap = _ReattachFilter((100, 2))
        decisions = [overlap.drop(ns) for ns in (99, 100, 100, 100, 50, None)]
        assert decisions == [True, True, True, False, False, False]
        assert _ReattachFilter(None).drop(1) is False


@pytest.mark.unit
class TestFlappingListing:
    """A failed listing (an empty list) cancels no follow task."""

    async def test_flapping_listing_makes_no_new_requests(self) -> None:
        """Alternating full and empty listings keep the one follow task."""
        forwarder, mock_podman = _make_forwarder()
        starts = 0

        async def follow_forever(**kwargs: Any) -> None:
            nonlocal starts
            starts += 1
            await asyncio.Event().wait()

        with patch.object(forwarder, "_follow_container", side_effect=follow_forever):
            for listing in ([_BIRDNET], [], [_BIRDNET], [], [_BIRDNET], []):
                mock_podman.list_managed_containers.return_value = listing
                await forwarder._sync_follow_tasks(AsyncMock())
                await asyncio.sleep(0)
            task = forwarder._follow_tasks["silvasonic-birdnet"]
            assert not task.done()
            await forwarder._cancel_all_tasks()

        assert starts == 1


@pytest.mark.unit
class TestFrameLines:
    r"""Frames are split at ``\n`` only."""

    def test_split_at_newline_only(self) -> None:
        r"""``\r``, ``\x0b`` and ``\x85`` stay inside the line."""
        frame = "a\rb\x0bc\x85d\n\ne\r\n".encode()
        assert _frame_lines(frame) == ["a\rb\x0bc\x85d", "", "e"]

    def test_line_without_final_newline(self) -> None:
        """A frame without a final newline is one line."""
        assert _frame_lines(b"partial") == ["partial"]


@pytest.mark.unit
class TestRequestAndWakeUp:
    """The request is bounded until its headers, and a reader can be woken."""

    async def test_header_timeout_is_set_and_lifted_after_the_headers(self) -> None:
        """The request carries a timeout; the open stream reads without one."""
        forwarder, mock_podman = _make_forwarder()
        container = _FakeContainer([b"one\n"], end=False)
        mock_podman.containers.get.return_value = container
        redis, published = _capturing_redis()

        task = asyncio.create_task(_follow(forwarder, redis))
        await _wait_until(lambda: len(published) == 1)
        assert container.client.get.call_args.kwargs["timeout"] == _REQUEST_TIMEOUT_S
        assert container.responses[0].sock.gettimeout() is None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def test_plain_end_of_stream_is_info(self) -> None:
        """A stopped container's stream end is not a warning."""
        forwarder, mock_podman = _make_forwarder()
        mock_podman.containers.get.return_value = _container_with_log([b"bye\n"])

        with patch("silvasonic.controller.log_forwarder.log") as mock_log:
            await _follow(forwarder, AsyncMock())

        mock_log.warning.assert_not_called()
        assert mock_log.info.call_args.args[0] == "log_forwarder.stream_ended"

    async def test_reader_that_cannot_be_woken_is_reported_once(self) -> None:
        """Without ``raw.shutdown`` the close warns once instead of staying silent."""
        loop = asyncio.get_running_loop()
        stream = _LogStream(_FakeContainer(), {}, name="birdnet", loop=loop)
        stream._response = SimpleNamespace(raw=SimpleNamespace())

        with patch("silvasonic.controller.log_forwarder.log") as mock_log:
            stream.close()
            stream.close()

        mock_log.warning.assert_called_once()
        assert mock_log.warning.call_args.args[0] == "log_forwarder.reader_not_woken"
        assert mock_log.warning.call_args.kwargs["name"] == "birdnet"


@pytest.mark.unit
class TestNoFalseWakeUpWarning:
    """A reader that has finished is not reported as one that cannot be woken.

    Regression (review of the fix round): every normal stream end logged
    ``reader_not_woken`` with urllib3's ``ValueError``, because the reader had
    closed the response before the follow task asked it to stop.
    """

    async def test_normal_end_of_stream_logs_no_warning(self) -> None:
        """A stopped container's stream ends without any warning."""
        forwarder, mock_podman = _make_forwarder()
        container = _container_with_log([b"one\n", b"two\n"])
        mock_podman.containers.get.return_value = container

        with patch("silvasonic.controller.log_forwarder.log") as mock_log:
            await _follow(forwarder, AsyncMock())

        mock_log.warning.assert_not_called()
        assert container.responses[0].closed

    async def test_close_after_the_reader_finished_does_not_shut_down(self) -> None:
        """``close()`` on a finished reader does not touch the response."""
        loop = asyncio.get_running_loop()
        stream = _LogStream(_container_with_log([b"one\n"]), {}, name="birdnet", loop=loop)
        stream.start()
        stream.thread.join(timeout=3)
        response = MagicMock()
        stream._response = response

        with patch("silvasonic.controller.log_forwarder.log") as mock_log:
            stream.close()

        response.raw.shutdown.assert_not_called()
        mock_log.warning.assert_not_called()
