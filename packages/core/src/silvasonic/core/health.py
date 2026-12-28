"""Minimal health-check HTTP server for Silvasonic services.

Runs in a background daemon thread so the main service loop
is not blocked.  Uses only the standard library — no frameworks needed.

Provides three health primitives:

*   **Component health** — ``update_status()`` tracks named sub-systems
    (e.g. ``recording``, ``disk_space``).  Overall status is ``ok`` only
    when *all* components are healthy.

*   **Liveness watchdog** (opt-in) — the main service loop calls
    ``touch()`` on every iteration.  If ``touch()`` is never called the
    watchdog stays disabled (backward-compatible).  Once enabled, the
    HTTP endpoint returns ``503`` if no ``touch()`` has been received for
    longer than ``liveness_timeout`` seconds — signalling Podman that the
    service is frozen and should be restarted.

*   **Process conditions** — ``report_condition()`` records a fault that
    holds for the whole process and is noticed far from the service's own
    health code, such as a database at a schema version the code refuses
    (ADR-0039).  Every ``HealthMonitor`` of the process reports it as an
    unhealthy required component until it is cleared.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from silvasonic.core.schemas.status import ComponentHealthState, HealthComponent

_conditions_lock = threading.Lock()
_conditions: dict[str, str] = {}


def _require_health_component(component: HealthComponent | str) -> HealthComponent:
    """Validate that a writer's component name belongs to the closed ``HealthComponent`` enum."""
    if isinstance(component, HealthComponent):
        return component
    try:
        return HealthComponent(component)
    except ValueError as exc:
        allowed = ", ".join(member.value for member in HealthComponent)
        msg = f"Unknown HealthComponent {component!r}; expected one of: {allowed}"
        raise ValueError(msg) from exc


def report_condition(component: HealthComponent | str, details: str | None) -> bool:
    """Report a fault of this process, or clear it.

    The service keeps running; its health endpoint answers ``503`` and its
    heartbeat carries the component with ``details`` until the fault is
    cleared.  Whoever reports a condition clears it as well.

    Args:
        component: Name of the component in the health status.
        details: What is wrong and what resolves it, or ``None`` once it
            no longer holds.

    Returns:
        Whether the call changed what is reported, so the caller can log a
        change of state once instead of every time it checks.
    """
    key = _require_health_component(component).value
    with _conditions_lock:
        if details is None:
            return _conditions.pop(key, None) is not None
        changed = _conditions.get(key) != details
        _conditions[key] = details
        return changed


def process_conditions() -> dict[str, str]:
    """The faults reported for this process, by component."""
    with _conditions_lock:
        return dict(_conditions)


class HealthMonitor:
    """Thread-safe object to track health of service components.

    One instance is created by ``SilvaService`` and passed explicitly to
    ``start_health_server()``.  There is no global singleton — each service
    process owns exactly one ``HealthMonitor`` instance, which makes the
    class straightforward to instantiate and test.

    Args:
        liveness_timeout: Seconds after which a missing ``touch()`` causes
            the liveness check to fail.  Default: 60 s.
    """

    def __init__(self, liveness_timeout: float = 60.0) -> None:
        """Initialize the health monitor."""
        self._lock = threading.Lock()
        self._components: dict[str, Any] = {}
        self._liveness_timeout = liveness_timeout
        self._last_touch: float = 0.0
        self._liveness_enabled: bool = False

    def update_status(
        self,
        component: HealthComponent | str,
        is_healthy: bool,
        details: str = "",
        *,
        required: bool = True,
        state: ComponentHealthState | None = None,
    ) -> None:
        """Update the health status of a component.

        Args:
            component: Name of the component (e.g. ``HealthComponent.DATABASE``).
            is_healthy: Whether the component is currently healthy.
            details: Human-readable details string.
            required: If ``False``, this component is **optional** and
                will not affect the aggregated ``status`` field.  Use
                this for external dependencies that may be unavailable
                in certain environments (e.g. Podman socket in smoke
                tests).  Default: ``True``.
            state: Typed lifecycle state of this component. Defaults to
                ``ComponentHealthState.RUNNING`` when healthy and
                ``ComponentHealthState.FAILED`` when unhealthy.
        """
        key = _require_health_component(component).value
        resolved_state = (
            state
            if state is not None
            else (ComponentHealthState.RUNNING if is_healthy else ComponentHealthState.FAILED)
        )
        resolved_details = details if details or state is None else state.value
        with self._lock:
            self._components[key] = {
                "healthy": is_healthy,
                "details": resolved_details,
                "required": required,
                "state": resolved_state.value,
            }

    def touch(self) -> None:
        """Signal that the main service loop is alive.

        Call this once per main-loop iteration.  The first call enables
        the watchdog; subsequent calls reset the timer.
        """
        with self._lock:
            self._last_touch = time.monotonic()
            self._liveness_enabled = True

    def is_live(self) -> bool:
        """Return ``True`` if the service is considered alive.

        If the watchdog has never been enabled (``touch()`` was never
        called), always returns ``True`` — preserving backward compat
        for services without a main loop (e.g. pure event listeners).
        """
        with self._lock:
            if not self._liveness_enabled:
                return True
            return (time.monotonic() - self._last_touch) < self._liveness_timeout

    def get_status(self) -> dict[str, Any]:
        """Get the current health status of all monitored components.

        The aggregated ``status`` is ``"ok"`` only when **all required
        components** are healthy *and* the liveness watchdog has not
        timed out.  Optional components (``required=False``) are
        included in the ``components`` dict but do **not** influence
        the top-level ``status``.  A process condition
        (``report_condition()``) counts as an unhealthy required component.
        """
        with self._lock:
            components = self._components.copy()
        for component, details in process_conditions().items():
            components[component] = {
                "healthy": False,
                "details": details,
                "required": True,
                "state": ComponentHealthState.FAILED.value,
            }

        live = self.is_live()
        required = [c for c in components.values() if c.get("required", True)]
        all_healthy = all(c["healthy"] for c in required) if required else True

        return {
            "status": "ok" if (all_healthy and live) else "error",
            "live": live,
            "components": components,
        }


def _make_handler(monitor: HealthMonitor) -> type[BaseHTTPRequestHandler]:
    """Return a request handler class bound to the given ``HealthMonitor``.

    Using a factory instead of a class attribute avoids any global/singleton
    state: the handler closes over the concrete ``monitor`` instance.
    """

    class _HealthHandler(BaseHTTPRequestHandler):
        """Respond to GET /healthy with 200 OK (if healthy) or 503 (if not)."""

        _monitor = monitor

        def do_GET(self) -> None:
            """Handle GET requests."""
            if self.path == "/healthy":
                status = self._monitor.get_status()

                if status["status"] == "ok":
                    self.send_response(200)
                else:
                    self.send_response(503)

                self.send_header("Content-Type", "application/json")
                self.end_headers()

                response_body = json.dumps(status).encode("utf-8")
                self.wfile.write(response_body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            """Suppress default stderr logging (we use structlog)."""

    return _HealthHandler


def start_health_server(
    port: int,
    monitor: HealthMonitor,
    *,
    poll_interval: float = 0.5,
) -> HTTPServer:
    """Start the health HTTP server on a daemon thread.

    Args:
        port: TCP port to listen on.
        monitor: The ``HealthMonitor`` instance whose status is served.
        poll_interval: ``serve_forever()`` poll interval in seconds.
            Lower values make ``shutdown()`` faster (useful in tests).

    Returns:
        The running ``HTTPServer`` instance.  Callers can invoke
        ``server.shutdown()`` for a clean stop (useful in tests).
    """
    handler_cls = _make_handler(monitor)
    server = HTTPServer(("0.0.0.0", port), handler_cls)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": poll_interval},
        daemon=True,
    )
    thread.start()
    return server
