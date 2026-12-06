"""Workspace directory management for the Recorder service.

Creates and maintains the standardized workspace directory structure
required by the Dual Stream Architecture (ADR-0011, ADR-0024).
"""

import contextlib
import re
from collections.abc import Callable
from pathlib import Path

import structlog
from silvasonic.recorder.clock import clock_synchronized
from silvasonic.recorder.durable import DurableMover
from silvasonic.recorder.ffmpeg_pipeline import (
    UNSYNCED_SUFFIX,
    TimestampRegistry,
    segment_start_time,
)

log = structlog.get_logger()

# FFmpeg's name for a segment in .buffer/: {run_id}_{seq:08d}.wav
_BUFFER_NAME = re.compile(r"^(?P<run_id>[0-9a-f]{8})_(?P<seq>\d+)$")

# Subdirectories that MUST exist before recording starts.
# .buffer/ holds in-progress segments; data/ holds promoted (complete) files.
_WORKSPACE_DIRS = [
    "data/raw",
    "data/processed",
    ".buffer/raw",
    ".buffer/processed",
]


def _rescued_name(
    wav: Path,
    registry: TimestampRegistry,
    segment_duration_s: int,
    clock_synced: bool | None,
) -> str:
    """Name an orphan from ``.buffer/`` the way the SegmentPromoter would.

    ``{timestamp}_{duration}s_{run_id}_{seq:08d}[_unsynced].wav`` (ADR-0011):
    the start is the file's mtime minus the audio it holds, read from its
    header and bounded by its size, so a segment FFmpeg never finalised is
    named for the audio it has.  Both streams of a segment share the
    ``registry`` and so the name.  A buffer name of another form keeps its
    name.
    """
    match = _BUFFER_NAME.match(wav.stem)
    if match is None:
        log.warning("workspace.orphan_unexpected_name", filename=wav.name)
        return wav.name
    run_id, seq = match["run_id"], int(match["seq"])
    start = segment_start_time(wav, segment_duration_s)
    stamp = registry.get_stamp((run_id, seq), start, clock_synced)
    marker = UNSYNCED_SUFFIX if stamp.unsynced else ""
    return f"{stamp.timestamp}_{segment_duration_s}s_{run_id}_{seq:08d}{marker}.wav"


def ensure_workspace(
    base: Path,
    segment_duration_s: int = 10,
    clock_state: Callable[[], bool | None] = clock_synchronized,
) -> None:
    """Create the full workspace directory structure.

    Idempotent — safe to call on every startup.  Creates all directories
    needed for both Raw and Processed streams (``data/`` and ``.buffer/``).

    Also rescues any orphan ``.wav`` files left in ``.buffer/`` from
    a previous crash (segments that were never promoted): they move to
    ``data/`` under the name the SegmentPromoter would have given them, so
    the Processor's Indexer registers them.  Naming reads one WAV header per
    orphan, at most a few files; a failure leaves the file under its buffer
    name and never stops the start.  Each orphan is moved durably like a
    promoted segment; a disk that does not answer delays the start by at most
    one sync wait (:mod:`silvasonic.recorder.durable`).

    Args:
        base: Workspace root path (e.g. ``/app/workspace``).
        segment_duration_s: Configured segment length, the ``{duration}s``
            in a segment's name.
        clock_state: Whether the system clock is synchronised, as the
            promoter asks it: ``False`` adds the ``_unsynced`` marker.
    """
    for subdir in _WORKSPACE_DIRS:
        path = base / subdir
        path.mkdir(parents=True, exist_ok=True)

    # Clean up orphan segments from previous recording sessions.
    # These are WAV files left in .buffer/ after an unclean shutdown
    # (e.g. power loss, OOM kill) where the SegmentPromoter never
    # got a chance to promote them.  We promote them now so the
    # Indexer can pick them up.
    orphans_promoted = 0
    registry = TimestampRegistry()
    mover = DurableMover("orphans")
    clock: list[bool | None] = []  # asked once, at the first orphan
    for stream in ("raw", "processed"):
        buffer_dir = base / ".buffer" / stream
        data_dir = base / "data" / stream
        for wav in sorted(buffer_dir.glob("*.wav")):
            try:
                if not clock:
                    clock.append(clock_state())
                name = _rescued_name(wav, registry, segment_duration_s, clock[0])
            except Exception:
                log.exception("workspace.orphan_naming_failed", filename=wav.name)
                name = wav.name
            dst = data_dir / name
            with contextlib.suppress(OSError):
                moved = mover.move(wav, dst)
                orphans_promoted += 1
                log.info(
                    "workspace.orphan_promoted",
                    stream=stream,
                    filename=name,
                    durable=moved.durable,
                    sync_s=round(moved.sync_s, 3),
                )

    log.info(
        "workspace.ensured",
        base=str(base),
        dirs=len(_WORKSPACE_DIRS),
        orphans_promoted=orphans_promoted,
    )
