r"""Minimal pure-stdlib systemd ``sd_notify(3)`` client (ADR-0042 §2.4, §2.10).

Communicates with systemd over the ``NOTIFY_SOCKET`` ``AF_UNIX`` datagram
socket without third-party dependencies.  Supports both filesystem sockets
(leading ``/``) and Linux abstract sockets (leading ``@``, mapped to ``\0``).
When ``NOTIFY_SOCKET`` is absent, empty, or unreachable, every call is a clean
no-op returning ``False``.
"""

from __future__ import annotations

import os
import socket

#: Environment variable naming systemd's notification datagram socket.
NOTIFY_SOCKET_ENV = "NOTIFY_SOCKET"

#: Environment variable naming the watchdog timeout in microseconds.
WATCHDOG_USEC_ENV = "WATCHDOG_USEC"

#: Environment variable restricting watchdog supervision to a single PID.
WATCHDOG_PID_ENV = "WATCHDOG_PID"

#: Short blocking timeout (seconds) for datagram delivery so a momentarily full
#: kernel notify queue does not immediately drop ``READY=1`` while a wedged
#: socket still fails fast.
SEND_TIMEOUT_S: float = 0.5


def notify(state: str) -> bool:
    """Send a raw ``sd_notify`` payload string to ``NOTIFY_SOCKET``.

    Args:
        state: Newline-delimited ``KEY=VALUE`` notification payload.

    Returns:
        ``True`` if the datagram was handed to the kernel socket, ``False``
        when ``NOTIFY_SOCKET`` is unset/invalid or delivery failed.
    """
    addr = os.environ.get(NOTIFY_SOCKET_ENV, "")
    if len(addr) < 2 or addr[0] not in ("@", "/"):
        return False

    target = f"\0{addr[1:]}" if addr[0] == "@" else addr
    payload = state.encode("utf-8")

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.settimeout(SEND_TIMEOUT_S)
            sock.sendto(payload, target)
    except OSError:
        return False
    return True


def ready() -> bool:
    """Send ``READY=1`` to signal that service startup has completed."""
    return notify("READY=1")


def watchdog() -> bool:
    """Send ``WATCHDOG=1`` to refresh the systemd watchdog timer."""
    return notify("WATCHDOG=1")


def stopping() -> bool:
    """Send ``STOPPING=1`` to signal that graceful shutdown has started."""
    return notify("STOPPING=1")


def status(text: str) -> bool:
    """Send a single-line ``STATUS=...`` description to systemd.

    Carriage returns and newlines are replaced with spaces so callers cannot
    inject extra notification fields.
    """
    cleaned = text.replace("\r", " ").replace("\n", " ")
    return notify(f"STATUS={cleaned}")


def watchdog_usec() -> int | None:
    """Return the systemd watchdog interval in microseconds, or ``None``.

    Parses ``WATCHDOG_USEC`` and respects ``WATCHDOG_PID`` when set (per
    ``sd_watchdog_enabled(3)``): if ``WATCHDOG_PID`` names another PID or
    cannot be parsed, returns ``None``.
    """
    raw_usec = os.environ.get(WATCHDOG_USEC_ENV, "").strip()
    if not raw_usec:
        return None
    try:
        usec = int(raw_usec)
    except ValueError:
        return None
    if usec <= 0:
        return None

    raw_pid = os.environ.get(WATCHDOG_PID_ENV, "").strip()
    if raw_pid:
        try:
            pid = int(raw_pid)
        except ValueError:
            return None
        if pid != os.getpid():
            return None

    return usec
