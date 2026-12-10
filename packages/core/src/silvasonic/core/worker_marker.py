"""Presence-only worker activation markers (ADR-0042 §2.5, Ruling E-1).

Pure standard library (zero ML, numeric, or analysis imports) so both
``BirdNETService`` (a direct ``SilvaService`` subclass) and ``AnalysisWorker``
(subclassed by ``BatsService``) can share the exact same marker helpers while
staying light in idle state.

Contract (Ruling E-1):
    The Controller creates ``<data_root>/config/modules/<analyzer>.enabled``
    atomically to activate a worker and removes the file to deactivate it.
    **File presence is the ONLY signal** — the one-line JSON written into the
    file is for humans inspecting the directory; readers NEVER open or parse
    it, so there is never an existing file that means "disabled".
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from pathlib import Path

from silvasonic.core.paths import _validate_analyzer, worker_markers_dir

#: Default interval (seconds) between marker-presence polls while idle.
MARKER_POLL_INTERVAL_S: float = 2.0

#: Filename suffix for presence-only worker activation markers.
MARKER_SUFFIX: str = ".enabled"


def marker_path(analyzer: str, markers_dir: Path | None = None) -> Path:
    """Return ``<markers_dir>/<analyzer>.enabled``.

    Args:
        analyzer: Module identifier (e.g. ``"birdnet"``, ``"bats"``).
        markers_dir: Explicit override directory; when ``None``, resolves via
            :func:`silvasonic.core.paths.worker_markers_dir`.

    Raises:
        ValueError: If *analyzer* is not a safe single path segment.
    """
    name = _validate_analyzer(analyzer)
    directory = markers_dir if markers_dir is not None else worker_markers_dir()
    return directory / f"{name}{MARKER_SUFFIX}"


def is_marker_present(path: Path) -> bool:
    """Return whether *path* exists as a regular file.

    Presence is the only signal (Ruling E-1): the file is never opened and its
    contents are never read or parsed.
    """
    return path.is_file()


async def wait_for_marker(
    path: Path,
    shutdown_event: asyncio.Event,
    *,
    poll_interval_s: float = MARKER_POLL_INTERVAL_S,
    on_tick: Callable[[], None] | None = None,
) -> bool:
    """Wait until *path* appears or *shutdown_event* is set.

    Calls *on_tick* (e.g. ``health.touch``) on every poll cycle so the process
    keeps its liveness watchdog fresh while idling.

    Args:
        path: Marker file path to watch.
        shutdown_event: Event signalling service shutdown.
        poll_interval_s: Seconds between existence checks.
        on_tick: Optional zero-argument callback invoked on each cycle.

    Returns:
        ``True`` if the marker is present and shutdown was not requested,
        ``False`` if *shutdown_event* was set first.
    """
    interval = max(poll_interval_s, 0.0)
    while True:
        if on_tick is not None:
            on_tick()
        if shutdown_event.is_set():
            return False
        if is_marker_present(path):
            return True
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval)


async def wait_for_marker_removal(
    path: Path,
    shutdown_event: asyncio.Event,
    *,
    poll_interval_s: float = MARKER_POLL_INTERVAL_S,
    on_tick: Callable[[], None] | None = None,
) -> bool:
    """Wait until *path* disappears or *shutdown_event* is set.

    Calls *on_tick* (e.g. ``health.touch``) on every poll cycle so a worker
    running ``ready_model()`` keeps its liveness watchdog fresh while the
    marker remains present.

    Args:
        path: Marker file path to watch.
        shutdown_event: Event signalling service shutdown.
        poll_interval_s: Seconds between existence checks.
        on_tick: Optional zero-argument callback invoked on each cycle.

    Returns:
        ``True`` if the marker disappeared while shutdown was not requested,
        ``False`` if *shutdown_event* was set first.
    """
    interval = max(poll_interval_s, 0.0)
    while True:
        if on_tick is not None:
            on_tick()
        if shutdown_event.is_set():
            return False
        if not is_marker_present(path):
            return True
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
