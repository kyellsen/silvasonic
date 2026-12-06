"""Podman client wrapper for Tier 2 container management (ADR-0013).

Provides a managed connection to the host Podman engine via the
mounted Unix socket.  Includes retry logic for startup scenarios
where the socket may not be available immediately.

Usage::

    client = SilvasonicPodmanClient()
    client.connect()          # blocks, retries up to MAX_RETRIES
    assert client.ping()
    containers = client.list_containers()
    client.close()
"""

from __future__ import annotations

import os
import time
from typing import Any

import structlog

log = structlog.get_logger()

# Defaults ────────────────────────────────────────────────────────────────────
DEFAULT_SOCKET_PATH = "/var/run/container.sock"
MAX_RETRIES = 5
RETRY_DELAY_SECONDS = 2.0


class PodmanConnectionError(Exception):
    """Raised when the Podman socket cannot be reached after retries."""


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
    ) -> None:
        """Initialize with socket path and retry configuration.

        Args:
            socket_path: Path to the Podman socket.  Defaults to
                ``SILVASONIC_CONTAINER_SOCKET`` env var or ``/var/run/container.sock``.
            max_retries: Number of connection attempts before giving up.
            retry_delay: Seconds to wait between retries.
        """
        self._socket_path = socket_path or os.environ.get(
            "SILVASONIC_CONTAINER_SOCKET", DEFAULT_SOCKET_PATH
        )
        self._max_retries = max_retries
        self._retry_delay = retry_delay
        self._client: Any = None  # podman.PodmanClient instance
        self._connected = False

    @property
    def is_connected(self) -> bool:
        """True if the client is connected and healthy."""
        return self._connected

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
        if not client.ping():
            msg = "Podman ping returned False"
            raise ConnectionError(msg)
        self._client = client
        self._connected = True
        log.info("podman.connected", socket=self._socket_path)

    def ping(self) -> bool:
        """Check if the Podman engine is reachable.

        Without a client (the initial ``connect()`` failed, e.g. because the
        socket was not up yet), each call makes one fresh connection attempt,
        so the client recovers as soon as the engine answers.

        Returns:
            ``True`` if the engine responds, ``False`` otherwise.
        """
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
            result: bool = self._client.ping()
            self._connected = result
            return result
        except ConnectionError, OSError:
            self._connected = False
            return False
        except Exception as e:
            log.warning("podman.ping_failed", error_type=type(e).__name__)
            self._connected = False
            return False

    def list_containers(self, **filters: object) -> list[dict[str, object]]:
        """List containers, optionally filtered.

        Args:
            **filters: Passed as ``filters`` kwarg to
                ``podman.containers.list()``.

        Returns:
            List of container info dicts.  Empty list if not connected.
        """
        if self._client is None:
            return []
        try:
            # Running containers only (podman-py's default, ``all=False``): an
            # exited worker is then missing from the list, so ``sync_state``
            # creates it again instead of adopting it as running.
            containers = self._client.containers.list(filters=filters if filters else None)
            return [container_info(c) for c in containers]
        except Exception as e:
            expected = isinstance(e, (ConnectionError, OSError))
            log.warning(
                "podman.list_containers_failed",
                error_type=type(e).__name__,
                exc_info=not expected,
            )
            return []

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

    def close(self) -> None:
        """Disconnect from the Podman socket."""
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                log.debug("podman.close_error")
            finally:
                self._client = None
                self._connected = False
                log.info("podman.disconnected")
