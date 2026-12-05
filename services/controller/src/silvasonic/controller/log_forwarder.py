"""Live Log Forwarder — streams Tier 2 container logs via Redis Pub/Sub (ADR-0022).

Continuously follows stdout of all managed Tier 2 containers and publishes
each log line as JSON to the ``silvasonic:logs`` Redis channel.

The forwarder is **fire-and-forget**: if no subscriber is connected, Redis
discards the messages.  No persistence, no backpressure.

Architecture::

    Service → stdout (structlog JSON) → Controller (podman logs --follow)
    → PUBLISH silvasonic:logs → Web-Interface (SSE) → Browser

How a container's log is followed:

- One follow task per container opens **one** ``GET /containers/{id}/logs``
  request with ``follow`` and ``timestamps`` and keeps it open.  A daemon
  thread of its own (never asyncio's default executor, which the reconciler
  needs) reads the frames and hands each line to the task through a bounded
  asyncio queue; when the queue is full, lines are dropped (fire-and-forget).
- The first attach to a container asks for the last ``INITIAL_TAIL_LINES``
  lines only.  A re-attach asks for ``since`` the second of the last
  forwarded line.  Only in the overlap this replays, lines are filtered:
  older than the last forwarded line are dropped, at its timestamp as many
  as were forwarded with it are skipped, and the filter stops at the first
  newer line.  A line is neither lost nor repeated across re-attaches, and
  inside a running stream nothing is filtered, so bursts with one timestamp
  and a clock that steps back pass unchanged.  A resume point in the future
  (the clock stepped back) is replaced by the current second, unfiltered.
- A stream of a stopped container that ends is logged at info, a stream
  that fails at warning, once each.  The container is re-attached after a
  backoff (``RECONNECT_DELAY_S``, doubling up to ``REATTACH_MAX_DELAY_S``),
  not on the next poll.
- ``list_managed_containers()`` returns an empty list when the listing
  fails.  An empty listing therefore cancels no follow task (a stream ends
  by itself when its container stops), and resume points outlive a
  container's absence from the listing for ``RESUME_GRACE_S``.
- Cancelling a follow task shuts the request's socket down, which wakes the
  blocked reader; the reader thread then closes the response and ends.
- The request waits for its response headers at most ``_REQUEST_TIMEOUT_S``;
  libpod sends them at once, even for a silent container.  Once they are in,
  the socket timeout is lifted, so a silent stream is not cut.

podman-py internals this relies on (checked with podman-py 5.8.0):

- ``container.client`` is the ``APIClient`` (a ``requests.Session``) and
  ``client.get(path, stream=True, params=...)`` prefixes the libpod path, the
  same call ``Container.logs()`` makes.  ``Container.logs()`` itself is not
  used because it hides the response inside a generator that cannot be closed
  while another thread reads it.
- ``podman.api.stream_frames(response)`` parses the multiplexed frames.
- ``response.raw`` is a urllib3 (>= 2.3) ``HTTPResponse``.  Its public
  ``shutdown()`` shuts down the socket the response was read from (bound when
  the response was made, so never a pooled socket another request took
  since) and wakes a blocked read; checked against a real Podman service.
  Calling ``response.close()`` from another thread instead does not wake the
  read: it blocks as well, on the buffered reader's lock.  The reader thread
  closes the response itself.
- ``response.raw.connection.sock`` is the connected socket while the reader
  owns the response; its timeout is lifted there after the headers.

Usage::

    forwarder = LogForwarder(podman_client, redis_url="redis://redis:6379/0")
    asyncio.create_task(forwarder.run())
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import socket
import threading
import time
from datetime import UTC, datetime
from typing import Any, NoReturn

import structlog
from podman import api as podman_api
from silvasonic.core.constants import RECONNECT_DELAY_S

log = structlog.get_logger()

# Redis channel for live log streaming (ADR-0022)
LOGS_CHANNEL = "silvasonic:logs"

# Default poll interval for container sync (seconds).
DEFAULT_POLL_INTERVAL_S: float = 1.0

# Lines asked for on the first attach to a container (no resume point).
INITIAL_TAIL_LINES: int = 50

# Upper bound of the re-attach backoff (seconds).
REATTACH_MAX_DELAY_S: float = 60.0

# How long a resume point outlives its container's absence from the listing.
RESUME_GRACE_S: float = 600.0

# Lines buffered between a reader thread and its follow task.
_QUEUE_MAX_LINES: int = 1000

# (connect, response headers) bound of a logs request, in seconds.
_REQUEST_TIMEOUT_S: tuple[float, float] = (5.0, 10.0)

# ``2026-12-05T22:26:17.026658000+01:00 <line>`` (libpod ``timestamps=true``)
_TIMESTAMP_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2}) ?(.*)$",
    re.DOTALL,
)


def _parse_log_line(
    raw_line: str,
    *,
    service: str,
    instance_id: str,
    container_name: str,
) -> dict[str, Any]:
    """Parse a single log line into the ADR-0022 payload schema.

    Attempts to parse as JSON (structlog output).  If parsing fails
    (e.g. Python traceback, startup banner), wraps the line in a
    fallback structure with ``level: "raw"``.

    Returns:
        Dict matching the ADR-0022 log payload schema.
    """
    base: dict[str, Any] = {
        "service": service,
        "instance_id": instance_id,
        "container_name": container_name,
    }

    try:
        parsed = json.loads(raw_line)
        if isinstance(parsed, dict):
            base["level"] = parsed.get("level", "info")
            base["message"] = parsed.get("event", parsed.get("message", raw_line))
            base["timestamp"] = parsed.get("timestamp", _iso_now())
            # Preserve any extra structlog fields
            for key in ("logger", "exc_info", "stack_info"):
                if key in parsed:
                    base[key] = parsed[key]
            return base
    except json.JSONDecodeError, TypeError, ValueError:
        pass

    # Fallback: non-JSON line → wrap as raw
    base["level"] = "raw"
    base["message"] = raw_line
    base["timestamp"] = _iso_now()
    return base


def _iso_now() -> str:
    """Return current UTC time as ISO 8601 string."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def _split_timestamp(line: str) -> tuple[int | None, str]:
    """Split libpod's timestamp prefix off a log line.

    Returns:
        ``(nanoseconds since the epoch, line without prefix)``, or
        ``(None, line)`` unchanged when the prefix cannot be parsed.
    """
    match = _TIMESTAMP_RE.match(line)
    if match is None:
        return None, line
    whole, fraction, zone, text = match.groups()
    try:
        seconds = int(datetime.fromisoformat(whole + zone).timestamp())
    except ValueError:
        return None, line
    nanos = int((fraction or "0").ljust(9, "0"))
    return seconds * 1_000_000_000 + nanos, text


class _ReattachFilter:
    """Drop what a ``since`` re-attach replays of lines already forwarded.

    ``since`` counts in whole seconds, so a re-attach replays the second of
    the last forwarded line.  Lines older than that line are dropped; at its
    timestamp, as many lines as were forwarded with it are skipped.  The
    first newer line ends the filter for good, so a running stream is never
    filtered.
    """

    def __init__(self, last: tuple[int, int] | None) -> None:
        self._last = last
        self._skipped = 0

    def drop(self, line_ns: int | None) -> bool:
        """Whether a line with this timestamp was forwarded before."""
        if self._last is None or line_ns is None:
            return False
        last_ns, count = self._last
        if line_ns < last_ns:
            return True
        if line_ns == last_ns and self._skipped < count:
            self._skipped += 1
            return True
        self._last = None
        return False


class _StreamEnd:
    """Queue marker: the reader thread is done (``error`` is ``None`` on EOF)."""

    def __init__(self, error: BaseException | None) -> None:
        self.error = error


class _LogStream:
    """One open logs request of one container, read by its own daemon thread.

    The thread makes the request, reads frames until the stream ends or
    :meth:`close` is called, and always closes the response before it ends.
    Lines and finally one :class:`_StreamEnd` arrive on :attr:`queue`.
    """

    def __init__(
        self,
        container: Any,
        params: dict[str, Any],
        *,
        name: str,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.queue: asyncio.Queue[str | _StreamEnd] = asyncio.Queue(maxsize=_QUEUE_MAX_LINES)
        self.dropped = 0
        self._container = container
        self._params = params
        self._loop = loop
        self._lock = threading.Lock()
        self._closed = False
        self._woken = False
        self._done = False
        self._response: Any = None
        self.name = name
        self.thread = threading.Thread(target=self._read, name=f"logfwd-{name}", daemon=True)

    def start(self) -> None:
        """Start the reader thread."""
        self.thread.start()

    def close(self) -> None:
        """Stop reading: wake a blocked read so the thread ends (non-blocking).

        A reader that has finished needs no wake-up: after a normal end of
        stream it has closed the response itself, and urllib3 then refuses
        ``shutdown()`` with ``ValueError``.  A reader that is still running and
        cannot be woken is reported once at warning; it ends with its
        container's next line or stop.
        """
        with self._lock:
            skip = self._woken or self._done
            self._closed = True
            self._woken = True
            response = self._response
        if response is None or skip:
            return
        try:
            response.raw.shutdown()
        except RuntimeError, OSError:
            pass  # released to the pool or closed: the reader is past reading
        except Exception as exc:
            with self._lock:
                done = self._done  # finished meanwhile: nothing to wake
            if not done:
                log.warning("log_forwarder.reader_not_woken", name=self.name, error=repr(exc))

    def _read(self) -> None:
        """Thread body: request, read frames, hand over lines, close."""
        response: Any = None
        error: BaseException | None = None
        try:
            response = self._container.client.get(
                f"/containers/{self._container.id}/logs",
                stream=True,
                params=self._params,
                timeout=_REQUEST_TIMEOUT_S,
            )
            with self._lock:
                self._response = response
                closed = self._closed
            if not closed:
                response.raise_for_status()
                self._lift_read_timeout(response)
                for frame in podman_api.stream_frames(response):
                    if self._closed:
                        break
                    if not isinstance(frame, bytes):  # only with demux=True
                        continue
                    for line in _frame_lines(frame):
                        self._hand_over(line)
        except Exception as exc:
            if not self._closed:
                error = exc
        finally:
            with self._lock:
                self._done = True
            if response is not None:
                with contextlib.suppress(Exception):
                    response.close()
            self._hand_over(_StreamEnd(error))

    def _lift_read_timeout(self, response: Any) -> None:
        """Let a silent stream wait for its next line without a time limit."""
        sock = getattr(getattr(getattr(response, "raw", None), "connection", None), "sock", None)
        if isinstance(sock, socket.socket):
            sock.settimeout(None)
        else:
            log.warning(
                "log_forwarder.read_timeout_kept",
                name=self.name,
                read_timeout_s=_REQUEST_TIMEOUT_S[1],
            )

    def _hand_over(self, item: str | _StreamEnd) -> None:
        """Pass an item to the event loop (from the reader thread)."""
        with contextlib.suppress(RuntimeError):  # loop already closed
            self._loop.call_soon_threadsafe(self._offer, item)

    def _offer(self, item: str | _StreamEnd) -> None:
        """Queue an item (in the event loop); drop a line when full."""
        if self.queue.full():
            if not isinstance(item, _StreamEnd):
                self.dropped += 1
                return
            # The end marker must arrive: make room for it.
            self.queue.get_nowait()
            self.dropped += 1
        self.queue.put_nowait(item)


def _frame_lines(frame: bytes) -> list[str]:
    r"""Split a frame into lines at ``\n`` only, not at every line boundary.

    ``str.splitlines()`` would also split at ``\r`` (progress output),
    ``\x0b``, ``\x85`` and more.  A trailing ``\r`` is removed; the empty
    rest after a final ``\n`` is not a line.
    """
    parts = frame.decode("utf-8", errors="replace").split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return [part.removesuffix("\r") for part in parts]


class LogForwarder:
    """Forward Tier 2 container logs to Redis Pub/Sub (ADR-0022).

    Tracks managed containers by periodically polling the Podman client.
    For each running container, an asyncio task opens one streamed logs
    request, keeps it open and publishes each line to the
    ``silvasonic:logs`` Redis channel as it arrives (see the module
    docstring for start positions, backoff and cancellation).

    The forwarder is resilient to:
    - Container restarts (follow task ends, re-attached after a backoff)
    - Redis disconnections (reconnects with backoff)
    - Non-JSON log output (wrapped in fallback payload)
    - A failed container listing (resume points are kept for a while)
    """

    def __init__(
        self,
        podman_client: Any,
        redis_url: str = "redis://localhost:6379/0",
        *,
        poll_interval: float = DEFAULT_POLL_INTERVAL_S,
    ) -> None:
        """Initialize with a Podman client and Redis URL.

        Args:
            podman_client: A ``SilvasonicPodmanClient`` instance.
            redis_url: Redis connection URL.
            poll_interval: Seconds between container list polls.
        """
        self._podman = podman_client
        self._redis_url = redis_url
        self._poll_interval = poll_interval
        # container_name → asyncio.Task following that container's logs
        self._follow_tasks: dict[str, asyncio.Task[None]] = {}
        # container ID → Unix second to resume at (``since``).
        # A recreated container has a new ID and starts with a bounded tail.
        self._resume_at: dict[str, int] = {}
        # container ID → (timestamp in ns of the last forwarded line,
        #                  how many lines in a row were forwarded with it)
        self._last_line: dict[str, tuple[int, int]] = {}
        # container ID → monotonic time its resume point is forgotten
        self._forget_at: dict[str, float] = {}
        # container_name → monotonic start of its current follow task
        self._started_at: dict[str, float] = {}
        # container_name → (monotonic time of the next attach, current delay)
        self._retry: dict[str, tuple[float, float]] = {}

    async def run(self) -> NoReturn:
        """Main loop: track managed containers and forward their logs.

        Polls ``list_managed_containers()`` every ``poll_interval`` seconds.
        For each new container: spawns a follow task.
        For each removed container: cancels its follow task.
        """
        import redis.asyncio as aioredis

        while True:
            redis: Any = None
            try:
                redis = aioredis.from_url(self._redis_url)
                log.info("log_forwarder.connected", channel=LOGS_CHANNEL)

                while True:
                    await self._sync_follow_tasks(redis)
                    await asyncio.sleep(self._poll_interval)  # pragma: no cover

            except asyncio.CancelledError:  # pragma: no cover — integration-tested
                await self._cancel_all_tasks()
                raise  # pragma: no cover
            except Exception:
                log.warning("log_forwarder.error", reconnect_in=RECONNECT_DELAY_S)
                await self._cancel_all_tasks()
                await asyncio.sleep(RECONNECT_DELAY_S)
            finally:
                if redis is not None:
                    await redis.aclose()

    async def _sync_follow_tasks(self, redis: Any) -> None:
        """Synchronize follow tasks with currently running containers.

        - Start follow tasks for new containers (after their backoff).
        - Cancel follow tasks for removed containers.
        - Clean up completed/failed tasks and schedule their re-attach.
        - Forget resume points of containers absent for ``RESUME_GRACE_S``.
        """
        if not self._podman.is_connected:
            return

        # Get currently managed containers (synchronous → to_thread)
        containers = await asyncio.to_thread(
            self._podman.list_managed_containers,
        )
        current_names = {str(c.get("name", "")) for c in containers if c.get("name")}

        # Build a lookup for container info (labels etc.)
        container_info = {str(c.get("name", "")): c for c in containers}

        now = time.monotonic()
        self._expire_resume_points({str(c.get("id", "")) for c in containers}, now)

        # Clean up finished tasks; their container is re-attached after a backoff
        finished = [name for name, task in self._follow_tasks.items() if task.done()]
        for name in finished:
            del self._follow_tasks[name]
            self._schedule_retry(name, now)

        # Cancel tasks for containers that no longer exist.  A failed listing
        # is an empty list too: then cancel nothing, or every stream would be
        # requested again on every flap.  A stream ends by itself when its
        # container stops.
        if containers or not self._follow_tasks:
            orphaned = set(self._follow_tasks.keys()) - current_names
        else:
            log.debug("log_forwarder.empty_listing", following=len(self._follow_tasks))
            orphaned = set()
        for name in orphaned:
            log.debug("log_forwarder.stopping_follow", name=name)
            self._follow_tasks[name].cancel()
            del self._follow_tasks[name]
            self._started_at.pop(name, None)

        # Forget backoffs of containers that are gone and due anyway
        for name in [n for n, (due, _) in self._retry.items() if n not in current_names]:
            if self._retry[name][0] <= now:
                del self._retry[name]

        # Start follow tasks for new containers
        for name in current_names - set(self._follow_tasks.keys()):
            retry = self._retry.get(name)
            if retry is not None and retry[0] > now:
                continue
            info = container_info.get(name, {})
            labels = info.get("labels", {}) or {}
            service = str(labels.get("io.silvasonic.service", "unknown"))
            instance_id = str(labels.get("io.silvasonic.device_id", name))

            log.debug(
                "log_forwarder.starting_follow",
                name=name,
                service=service,
            )
            task = asyncio.create_task(
                self._follow_container(
                    name=name,
                    service=service,
                    instance_id=instance_id,
                    redis=redis,
                ),
            )
            self._follow_tasks[name] = task
            self._started_at[name] = now

    def _schedule_retry(self, name: str, now: float) -> None:
        """Set when a container whose follow task ended is attached again.

        The delay doubles from ``RECONNECT_DELAY_S`` up to
        ``REATTACH_MAX_DELAY_S`` and starts over after a follow task that
        lasted at least ``REATTACH_MAX_DELAY_S``.
        """
        started = self._started_at.pop(name, None)
        previous = self._retry.get(name, (0.0, 0.0))[1]
        if previous <= 0 or (started is not None and now - started >= REATTACH_MAX_DELAY_S):
            delay = RECONNECT_DELAY_S
        else:
            delay = min(previous * 2, REATTACH_MAX_DELAY_S)
        self._retry[name] = (now + delay, delay)

    def _expire_resume_points(self, current_ids: set[str], now: float) -> None:
        """Forget resume points of containers absent for ``RESUME_GRACE_S``."""
        for container_id in current_ids:
            self._forget_at.pop(container_id, None)
        for container_id in set(self._resume_at) - current_ids:
            deadline = self._forget_at.setdefault(container_id, now + RESUME_GRACE_S)
            if deadline <= now:
                del self._resume_at[container_id]
                self._last_line.pop(container_id, None)
                del self._forget_at[container_id]

    def _stream_params(self, container_id: str) -> dict[str, Any]:
        """Query parameters of a container's logs request.

        The same parameters ``Container.logs()`` builds in podman-py 5.8.0,
        with ``timestamps`` on and a start position: ``since`` the resume
        point, or a bounded ``tail`` on the first attach.  A resume point in
        the future (the clock stepped back) becomes the current second.
        """
        params: dict[str, Any] = {
            "follow": True,
            "stdout": True,
            "stderr": True,
            "timestamps": True,
        }
        since = self._resume_at.get(container_id)
        if since is None:
            params["tail"] = INITIAL_TAIL_LINES
        else:
            params["since"] = min(since, int(time.time()))
        return params

    async def _follow_container(
        self,
        *,
        name: str,
        service: str,
        instance_id: str,
        redis: Any,
    ) -> None:
        """Follow a single container's logs through one stream and publish them.

        Runs in its own asyncio task.  Ends when the stream ends (info) or
        fails (warning) or when the task is cancelled; in every case
        the reader thread is told to stop and a resume point is recorded.

        Args:
            name: Container name.
            service: Service type from container labels.
            instance_id: Instance ID from container labels.
            redis: Async Redis client for publishing.
        """
        try:
            container = await asyncio.to_thread(
                self._podman.containers.get,
                name,
            )
            container_id = str(container.id)
            params = self._stream_params(container_id)
            stream = _LogStream(
                container,
                params,
                name=name,
                loop=asyncio.get_running_loop(),
            )
            # Filter the overlap only when resuming exactly where we stopped
            # (not after a clock step moved ``since`` to now).
            resuming = "since" in params and params["since"] == self._resume_at.get(container_id)
            overlap = _ReattachFilter(self._last_line.get(container_id) if resuming else None)
            attached_at = time.time()
            last_received: float | None = None
            saw_timestamp = False
            stream.start()
            try:
                while True:
                    item = await stream.queue.get()
                    if isinstance(item, _StreamEnd):
                        if item.error is None:
                            log.info(
                                "log_forwarder.stream_ended", name=name, dropped=stream.dropped
                            )
                        else:
                            log.warning(
                                "log_forwarder.stream_failed",
                                name=name,
                                error=repr(item.error),
                                dropped=stream.dropped,
                            )
                        return

                    line_ns, raw_line = _split_timestamp(item)
                    if overlap.drop(line_ns):
                        continue  # forwarded before the re-attach
                    if line_ns is not None:
                        saw_timestamp = True
                        self._remember_line(container_id, line_ns)
                    else:
                        last_received = time.time()
                    if not raw_line:
                        continue

                    payload = _parse_log_line(
                        raw_line,
                        service=service,
                        instance_id=instance_id,
                        container_name=name,
                    )
                    try:
                        await redis.publish(
                            LOGS_CHANNEL,
                            json.dumps(payload),
                        )
                    except Exception:
                        log.debug(
                            "log_forwarder.publish_failed",
                            name=name,
                        )
            finally:
                stream.close()
                # Resume at the second of the last forwarded line; the
                # overlap filter skips what was forwarded of that second.
                # Without timestamps, resume at the second the last line
                # arrived, or at the attach.
                last_line = self._last_line.get(container_id)
                if last_line is not None and (saw_timestamp or last_received is None):
                    self._resume_at[container_id] = last_line[0] // 1_000_000_000
                elif last_received is not None:
                    self._resume_at[container_id] = int(last_received)
                else:
                    self._resume_at.setdefault(container_id, int(attached_at))

        except asyncio.CancelledError:
            log.debug("log_forwarder.follow_cancelled", name=name)
            raise
        except Exception as exc:
            log.warning("log_forwarder.follow_failed", name=name, error=repr(exc))

    def _remember_line(self, container_id: str, line_ns: int) -> None:
        """Record a forwarded line's timestamp for the next re-attach."""
        last = self._last_line.get(container_id)
        if last is not None and last[0] == line_ns:
            self._last_line[container_id] = (line_ns, last[1] + 1)
        else:
            self._last_line[container_id] = (line_ns, 1)

    async def _cancel_all_tasks(self) -> None:
        """Cancel all active follow tasks."""
        for _name, task in list(self._follow_tasks.items()):
            if not task.done():
                task.cancel()
        # Wait for all tasks to complete cancellation
        if self._follow_tasks:
            await asyncio.gather(
                *self._follow_tasks.values(),
                return_exceptions=True,
            )
        self._follow_tasks.clear()
        log.debug("log_forwarder.all_tasks_cancelled")
