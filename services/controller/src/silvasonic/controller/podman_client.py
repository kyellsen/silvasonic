"""Podman client wrapper for Tier 2 container management (ADR-0013).

Provides a managed connection to the host Podman engine via the
mounted Unix socket.  Includes retry logic for startup scenarios
where the socket may not be available immediately.

**No call waits without end.**  podman-py takes a timeout per request:
``(connect, read)``, where *read* is the silence allowed between two
received bytes, not a total.  Every request has ``DEFAULT_TIMEOUT``; the
create and start of a container ``START_TIMEOUT`` (a heavy start on a loaded
Pi must not be cut off by mistake); a ping ``PING_TIMEOUT``, and only one
ping runs at a time, so a hung Podman holds at most one thread with pings.
A ping that fails is not yet a lost engine: only ``PING_FAILURES_TO_DISCONNECT``
failed pings in a row clear ``is_connected``, which refuses every start and
stop.  A Podman stalled behind its store lock (a ``podman ps`` took 19 s on
the workstation) thus costs no Recorder its start; a start or stop that
meets the stall has its own limit and fails on its own.
``Container.stop(timeout=t)`` keeps podman-py's own ``1.5 * t``.  A call
that times out has not necessarily failed on Podman's side: the caller
must not take it for "nothing there" (see ``ContainerManager``).

Usage::

    client = SilvasonicPodmanClient()
    client.connect()          # blocks, retries up to MAX_RETRIES
    assert client.ping()
    containers = client.list_containers()
    client.close()
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import structlog

log = structlog.get_logger()

# Defaults ────────────────────────────────────────────────────────────────────
DEFAULT_SOCKET_PATH = "/var/run/container.sock"
MAX_RETRIES = 5
RETRY_DELAY_SECONDS = 2.0
#: (connect, read) seconds for every request without its own limit.
DEFAULT_TIMEOUT: tuple[float, float] = (5.0, 30.0)
#: (connect, read) seconds for creating and for starting a container.
START_TIMEOUT: tuple[float, float] = (5.0, 120.0)
#: Seconds a ping may take.
PING_TIMEOUT = 5.0
#: Failed pings in a row that clear ``is_connected``.  At the health monitor's
#: 10-s poll that is about 30 s, the read limit of every other request.
PING_FAILURES_TO_DISCONNECT = 3


class PodmanConnectionError(Exception):
    """Raised when the Podman socket cannot be reached after retries."""


class PodmanUnavailableError(Exception):
    """A Podman call failed or timed out: its answer is unknown, not empty."""


def is_timeout(exc: BaseException) -> bool:
    """Whether ``exc`` is, or was caused by, a request that timed out.

    podman-py wraps the ``OSError`` of a timed-out request in an ``APIError``.
    """
    import requests

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (requests.exceptions.Timeout, TimeoutError)):
            return True
        current = current.__cause__ or current.__context__
    return False


def is_connection_failure(exc: BaseException) -> bool:
    """Whether ``exc`` is, or was caused by, a connection that failed.

    A refused or missing socket: the request never reached Podman.  Like a
    timeout, podman-py may wrap it in an ``APIError``.
    """
    import requests

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (requests.exceptions.ConnectionError, ConnectionError)):
            return True
        current = current.__cause__ or current.__context__
    return False


def created_age_s(c: Any, now: float | None = None) -> float | None:
    """Seconds since Podman created the container, or ``None`` if unreadable.

    Read from the inspect data's ``Created`` (RFC 3339 with nanoseconds).
    Never raises.
    """
    try:
        created = c.attrs.get("Created")
        if not isinstance(created, str) or not created:
            return None
        text = created.replace("Z", "+00:00")
        # Python parses at most microseconds: cut the fraction to six digits
        if "." in text:
            head, rest = text.split(".", 1)
            digits = rest[: len(rest) - len(rest.lstrip("0123456789"))]
            zone = rest[len(digits) :]
            text = f"{head}.{digits[:6].ljust(6, '0')}{zone}"
        stamp = datetime.fromisoformat(text).timestamp()
        return (time.time() if now is None else now) - stamp
    except Exception:
        return None


def container_info(c: Any) -> dict[str, object]:
    """Extract standard info dict from a Podman container object.

    Handles podman-py sparse mode (default in v5.7+) where ``attrs["State"]``
    is a plain string (e.g. ``"running"``) instead of a dict
    ``{"Status": "running"}``.
    """
    # Podman API may prefix names with "/" — normalize for consistent matching.
    name = c.name.lstrip("/") if isinstance(c.name, str) else c.name

    # In sparse mode (default), attrs["State"] is a string like "running".
    # In full mode, attrs["State"] is a dict like {"Status": "running"}.
    # c.status accesses attrs["State"]["Status"] which crashes in sparse mode.
    state = c.attrs.get("State", "")
    status = state if isinstance(state, str) else state.get("Status", "unknown")

    return {"id": c.id, "name": name, "status": status, "labels": c.labels}


def _after_refused_start(container: Any, error: Exception) -> Any:
    """Remove a container whose start Podman refused, unless it runs after all.

    An earlier start whose answer timed out may complete while this one
    waits for the container's lock; Podman then refuses this one because
    the container already runs.  Removing it with force would kill a
    Recorder that has just started, without a graceful stop.  So the
    container is inspected again first: running, it is returned as
    started; of unknown state, it is left and the outcome is unknown.

    Returns:
        The container, reloaded, if it runs.

    Raises:
        PodmanUnavailableError: its state could not be read; nothing removed.
        Exception: ``error`` again, after the container was removed.
    """
    try:
        container.reload()
    except Exception as inspect_error:
        log.warning(
            "podman.refused_start_state_unknown",
            error=str(error)[:200],
            inspect_error=str(inspect_error)[:200],
        )
        msg = "start refused and the container's state cannot be read"
        raise PodmanUnavailableError(msg) from error
    if container_info(container)["status"] == "running":
        log.info("podman.refused_start_already_running", error=str(error)[:200])
        return container
    try:
        container.remove(force=True)
    except Exception:
        log.debug("podman.remove_after_failed_start_failed", exc_info=True)
    raise error


def exit_reason(c: Any) -> dict[str, object]:
    """Why a container ended: ``exit_code`` and ``oom_killed``, where readable.

    Only the full inspect data (``containers.get``) carries them, not a
    listing's sparse data.  Never raises: what cannot be read is left out,
    so logging the reason can never keep a container from being replaced.
    """
    try:
        state = c.attrs.get("State")
        if not isinstance(state, dict):
            return {}
        reason: dict[str, object] = {}
        exit_code = state.get("ExitCode")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            reason["exit_code"] = exit_code
        oom_killed = state.get("OOMKilled")
        if isinstance(oom_killed, bool):
            reason["oom_killed"] = oom_killed
        return reason
    except Exception:
        return {}


class SilvasonicPodmanClient:
    """Managed Podman client with reconnect logic.

    Wraps ``podman.PodmanClient`` and adds:

    * Retry-based ``connect()`` (up to *MAX_RETRIES* x *RETRY_DELAY_SECONDS*).
    * ``ping()`` — returns ``True``/``False`` without raising.
    * ``list_containers()`` — thin wrapper with sensible defaults.
    * ``close()`` — safe disconnect.

    The socket path is read from the ``SILVASONIC_CONTAINER_SOCKET`` environment
    variable (set in ``compose.yml``), falling back to
    ``/var/run/container.sock``.
    """

    def __init__(
        self,
        socket_path: str | None = None,
        max_retries: int = MAX_RETRIES,
        retry_delay: float = RETRY_DELAY_SECONDS,
        *,
        timeout: tuple[float, float] = DEFAULT_TIMEOUT,
        start_timeout: tuple[float, float] = START_TIMEOUT,
        ping_timeout: float = PING_TIMEOUT,
        ping_failures_to_disconnect: int = PING_FAILURES_TO_DISCONNECT,
    ) -> None:
        """Initialize with socket path and retry configuration.

        Args:
            socket_path: Path to the Podman socket.  Defaults to
                ``SILVASONIC_CONTAINER_SOCKET`` env var or ``/var/run/container.sock``.
            max_retries: Number of connection attempts before giving up.
            retry_delay: Seconds to wait between retries.
            timeout: (connect, read) seconds for every request.
            start_timeout: (connect, read) seconds to create and to start a container.
            ping_timeout: Seconds a ping may take.
            ping_failures_to_disconnect: Failed pings in a row that clear
                ``is_connected``.
        """
        self._socket_path = socket_path or os.environ.get(
            "SILVASONIC_CONTAINER_SOCKET", DEFAULT_SOCKET_PATH
        )
        self._max_retries = max_retries
        self._retry_delay = retry_delay
        self._timeout = timeout
        self._start_timeout = start_timeout
        self._ping_timeout = ping_timeout
        self._client: Any = None  # podman.PodmanClient instance
        # A second client whose requests may take START_TIMEOUT (create, start)
        self._start_client: Any = None
        self._connected = False
        self._ping_failures_to_disconnect = max(ping_failures_to_disconnect, 1)
        # Failed pings since the last good one (or the connection)
        self._ping_failures = 0
        # Held while a ping runs; a ping that finds it held does not wait
        self._ping_lock = threading.Lock()
        # Names whose create or start request is in flight in this process
        self._starting: set[str] = set()
        self._starting_lock = threading.Lock()

    @property
    def is_connected(self) -> bool:
        """True if the client is connected and healthy."""
        return self._connected

    @property
    def ping_failures(self) -> int:
        """Failed pings in a row since the last good one."""
        return self._ping_failures

    @property
    def socket_url(self) -> str:
        """The ``unix://`` URL for the Podman socket."""
        return f"unix://{self._socket_path}"

    @property
    def socket_path(self) -> str:
        """Filesystem path to the Podman socket."""
        return self._socket_path  # pragma: no cover — integration-tested

    @property
    def containers(self) -> Any:  # pragma: no cover — integration-tested
        """Expose the Podman containers API."""
        if self._client is None:
            msg = "PodmanClient is not connected — call connect() first"
            raise RuntimeError(msg)
        return self._client.containers

    def connect(self) -> None:
        """Connect to the Podman socket with retry logic.

        Attempts up to ``max_retries`` times with ``retry_delay`` seconds
        between attempts.  On success, ``is_connected`` is ``True``.

        Raises:
            PodmanConnectionError: If all retries are exhausted.
        """
        for attempt in range(1, self._max_retries + 1):
            try:
                log_fn = log.info if attempt == 1 else log.debug
                log_fn(
                    "podman.connecting",
                    socket=self._socket_path,
                    attempt=attempt,
                    max_retries=self._max_retries,
                )
                self._open()
                return
            except Exception as e:
                expected = isinstance(e, (ConnectionError, OSError))
                log.warning(
                    "podman.connect_failed",
                    socket=self._socket_path,
                    attempt=attempt,
                    max_retries=self._max_retries,
                    error_type=type(e).__name__,
                    exc_info=not expected,
                )
                if attempt < self._max_retries:
                    time.sleep(self._retry_delay)

        self._connected = False
        msg = (
            f"Failed to connect to Podman socket at {self._socket_path} "
            f"after {self._max_retries} attempts"
        )
        raise PodmanConnectionError(msg)

    def _open(self) -> None:
        """Make one connection attempt and keep the client if the engine answers.

        Raises:
            ConnectionError: If the engine's ping returns ``False``.
        """
        from podman import PodmanClient

        client = PodmanClient(base_url=self.socket_url)
        # Per request, not in the constructor: podman-py hands a constructor
        # timeout to its socket pool, which takes no (connect, read) pair.
        # Each request passes it on to requests, which does (podman-py's
        # annotation says float only, hence Any).
        api: Any = client.api
        api.timeout = self._timeout
        if not api.head("/_ping", timeout=self._ping_timeout).ok:
            msg = "Podman ping returned False"
            raise ConnectionError(msg)
        start_client = PodmanClient(base_url=self.socket_url)
        start_api: Any = start_client.api
        start_api.timeout = self._start_timeout
        self._client = client
        self._start_client = start_client
        self._connected = True
        self._ping_failures = 0
        log.info("podman.connected", socket=self._socket_path)

    def ping(self) -> bool:
        """Check if the Podman engine is reachable.

        Without a client (the initial ``connect()`` failed, e.g. because the
        socket was not up yet), each call makes one fresh connection attempt,
        so the client recovers as soon as the engine answers.

        At most one ping runs at a time: a call that finds one running
        returns the last known state at once instead of waiting, so a Podman
        that does not answer binds one thread, not one per call.

        Returns:
            ``True`` if the engine responds, ``False`` otherwise.
        """
        if not self._ping_lock.acquire(blocking=False):
            log.debug("podman.ping_in_flight")
            return self._connected
        try:
            return self._ping()
        finally:
            self._ping_lock.release()

    def _ping(self) -> bool:
        """One ping, or one connection attempt while no client exists."""
        if self._client is None:
            try:
                self._open()
            except Exception as e:
                log.debug(
                    "podman.reconnect_failed",
                    socket=self._socket_path,
                    error_type=type(e).__name__,
                )
                self._connected = False
                return False
            return True
        try:
            ok = bool(self._client.api.head("/_ping", timeout=self._ping_timeout).ok)
            error_type = None if ok else "not ok"
        except ConnectionError, OSError:
            # Requests' ConnectionError is an OSError: a refused socket or a timeout
            ok, error_type = False, "unreachable"
        except Exception as e:
            ok, error_type = False, type(e).__name__
        if ok:
            if self._ping_failures:
                log.info("podman.ping_recovered", failed_pings=self._ping_failures)
            self._ping_failures = 0
            self._connected = True
            return True
        self._ping_failures += 1
        if self._ping_failures >= self._ping_failures_to_disconnect:
            self._connected = False
        log.warning(
            "podman.ping_failed",
            error_type=error_type,
            failed_pings=self._ping_failures,
            connected=self._connected,
        )
        return self._connected

    def list_containers(self, **filters: object) -> list[dict[str, object]]:
        """List containers, optionally filtered.

        Args:
            **filters: Passed as ``filters`` kwarg to
                ``podman.containers.list()``.

        Returns:
            List of container info dicts.  Empty list if not connected.
        """
        try:
            return self.list_containers_or_raise(**filters)
        except PodmanUnavailableError:
            return []

    def list_containers_or_raise(self, **filters: object) -> list[dict[str, object]]:
        """List running containers; a listing that fails raises, never ``[]``.

        Raises:
            PodmanUnavailableError: Not connected, or the listing failed or
                timed out.  Then what runs is unknown.
        """
        if self._client is None:
            msg = "not connected"
            raise PodmanUnavailableError(msg)
        try:
            # Running containers only (podman-py's default, ``all=False``): an
            # exited worker is then missing from the list, so ``sync_state``
            # creates it again instead of adopting it as running.
            containers = self._client.containers.list(filters=filters if filters else None)
            return [container_info(c) for c in containers]
        except Exception as e:
            expected = isinstance(e, (ConnectionError, OSError)) or is_timeout(e)
            log.warning(
                "podman.list_containers_failed",
                error_type=type(e).__name__,
                timed_out=is_timeout(e),
                exc_info=not expected,
            )
            raise PodmanUnavailableError(str(e)) from e

    def list_managed_containers(self, owner_profile: str = "controller") -> list[dict[str, object]]:
        """List containers owned by this Controller.

        Convenience method that filters by
        ``io.silvasonic.owner=<owner_profile>``.

        Args:
            owner_profile: Value to match against the ``io.silvasonic.owner``
                label.  Defaults to ``"controller"`` (production).  Tests use
                a unique value like ``"controller-test-<uuid>"`` to isolate
                test containers from the production stack.

        Returns:
            List of managed container info dicts.
        """
        return self.list_containers(label=f"io.silvasonic.owner={owner_profile}")

    def list_managed_containers_or_raise(
        self, owner_profile: str = "controller"
    ) -> list[dict[str, object]]:
        """Like :meth:`list_managed_containers`; a listing that fails raises.

        Raises:
            PodmanUnavailableError: Not connected, or the listing failed or
                timed out.
        """
        return self.list_containers_or_raise(label=f"io.silvasonic.owner={owner_profile}")

    def create_and_start(self, **kwargs: Any) -> Any:
        """Create a container and start it; never pulls an image.

        podman-py's ``containers.run()`` pulls an image it does not find; a
        station must never do that, so a missing image raises at once
        (``ImageNotFound``).  Both requests may take ``START_TIMEOUT``.

        A start that Podman refuses removes the created container again, so
        the next cycle creates it afresh.  A start that times out leaves it:
        Podman may still be starting it.

        Args:
            **kwargs: ``containers.create()`` arguments (``detach`` is ignored).

        Returns:
            The started container, reloaded.
        """
        if self._start_client is None:
            msg = "not connected"
            raise PodmanUnavailableError(msg)
        kwargs.pop("detach", None)
        with self._in_flight(str(kwargs.get("name", ""))):
            container = self._start_client.containers.create(**kwargs)
            try:
                container.start()
            except Exception as e:
                if is_timeout(e):
                    raise
                return _after_refused_start(container, e)
            container.reload()
            return container

    def start_existing(self, name: str) -> Any:
        """Start a container that exists but was never started; never pulls.

        For a container left in ``created`` by a create whose answer timed
        out, or by podman-py's follow-up request that failed: nobody else
        would send its start.  The request may take ``START_TIMEOUT``.  A
        start that Podman refuses removes the container, as after a create,
        unless it runs meanwhile (``_after_refused_start``); one that times
        out leaves it.

        Returns:
            The started container, reloaded.
        """
        if self._start_client is None:
            msg = "not connected"
            raise PodmanUnavailableError(msg)
        with self._in_flight(name):
            container = self._start_client.containers.get(name)
            try:
                container.start()
            except Exception as e:
                if is_timeout(e):
                    raise
                # Refused: created afresh in the next cycle, as after a create
                return _after_refused_start(container, e)
            container.reload()
            return container

    def is_starting(self, name: str) -> bool:
        """Whether a create or start request for ``name`` is in flight in this process."""
        with self._starting_lock:
            return name in self._starting

    @contextmanager
    def _in_flight(self, name: str) -> Generator[None]:
        with self._starting_lock:
            self._starting.add(name)
        try:
            yield
        finally:
            with self._starting_lock:
                self._starting.discard(name)

    def close(self) -> None:
        """Disconnect from the Podman socket."""
        if self._start_client is not None:
            try:
                self._start_client.close()
            except Exception:
                log.debug("podman.close_error")
            self._start_client = None
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                log.debug("podman.close_error")
            finally:
                self._client = None
                self._connected = False
                log.info("podman.disconnected")
