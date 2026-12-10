"""Interruptible wait helpers for the BirdNET worker loop."""

from __future__ import annotations

import asyncio
import contextlib


async def wait_or_shutdown(shutdown_event: asyncio.Event, delay_s: float) -> bool:
    """Wait up to ``delay_s`` seconds, returning at once when ``shutdown_event`` is set.

    Args:
        shutdown_event: Event signalling worker shutdown.
        delay_s: Maximum duration to wait, in seconds.

    Returns:
        ``True`` if ``shutdown_event`` is set when the wait ends, ``False`` if
        the full ``delay_s`` interval elapsed without shutdown.
    """
    if shutdown_event.is_set():
        return True
    if delay_s <= 0:
        await asyncio.sleep(0)
        return shutdown_event.is_set()
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(shutdown_event.wait(), timeout=delay_s)
    return shutdown_event.is_set()
