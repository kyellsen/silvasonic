"""Workspace directory management for the Recorder service.

Creates and maintains the standardized workspace directory structure
required by the Dual Stream Architecture (ADR-0011, ADR-0024).
"""

import re
from collections.abc import Callable
from pathlib import Path

import structlog
from silvasonic.recorder.clock import clock_synchronized
from silvasonic.recorder.durable import DurableMover, recorded_target
from silvasonic.recorder.ffmpeg_pipeline import (
    UNSYNCED_SUFFIX,
    TimestampRegistry,
    segment_start_from,
    wav_duration_s,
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
    duration_s: float | None,
    *,
    use_recorded: bool = True,
) -> str:
    """Name an orphan from ``.buffer/`` the way the SegmentPromoter would.

    A file the promoter had already named carries that name
    (:data:`~silvasonic.recorder.durable.TARGET_XATTR`): a power cut undid
    its move, the Indexer may have listed it, so it keeps the name, clock
    marker included.  The recorded name counts only if it is a segment name
    for this file's own ``{run_id}_{seq}``.  Any other orphan is named
    ``{timestamp}_{duration}s_{run_id}_{seq:08d}[_unsynced].wav`` (ADR-0011):
    the start is the file's mtime minus the audio it holds, read from its
    header and bounded by its size (``duration_s``, read once by the caller),
    so a segment FFmpeg never finalised is named for the audio it has.  Both
    streams of a segment share the ``registry`` and so the name.  A buffer
    name of another form keeps its name.
    """
    match = _BUFFER_NAME.match(wav.stem)
    if match is None:
        log.warning("workspace.orphan_unexpected_name", filename=wav.name)
        return wav.name
    run_id, seq = match["run_id"], int(match["seq"])
    recorded = recorded_target(wav) if use_recorded else None
    if recorded is not None:
        if (
            recorded.removesuffix(".wav")
            .removesuffix(UNSYNCED_SUFFIX)
            .endswith(f"_{run_id}_{seq:08d}")
        ):
            return recorded
        log.warning("workspace.orphan_recorded_name_foreign", filename=wav.name, recorded=recorded)
    start = segment_start_from(wav, duration_s, segment_duration_s)
    stamp = registry.get_stamp((run_id, seq), start, clock_synced)
    marker = UNSYNCED_SUFFIX if stamp.unsynced else ""
    return f"{stamp.timestamp}_{segment_duration_s}s_{run_id}_{seq:08d}{marker}.wav"


def ensure_workspace(
    base: Path,
    segment_duration_s: int = 10,
    clock_state: Callable[[], bool | None] = clock_synchronized,
    mover: DurableMover | None = None,
) -> None:
    """Create the full workspace directory structure.

    Idempotent — safe to call on every startup.  Creates all directories
    needed for both Raw and Processed streams (``data/`` and ``.buffer/``).

    Also rescues any orphan ``.wav`` files left in ``.buffer/`` from
    a previous crash (segments that were never promoted): they move to
    ``data/`` under the name the SegmentPromoter would have given them, so
    the Processor's Indexer registers them.  Naming reads one WAV header per
    orphan, at most a few files; a failure leaves the file under its buffer
    name and never stops the start.  An orphan that holds no audio (0 bytes,
    or a header and no frame, typically the segment being written at a power
    cut) is deleted: there is nothing in it to index.

    The rescue never waits for a sync: each orphan is moved at once and
    synced in the background by the orphan mover's helper thread
    (:mod:`silvasonic.recorder.durable`), so a slow disk does not delay the
    start of recording.

    Args:
        base: Workspace root path (e.g. ``/app/workspace``).
        segment_duration_s: Configured segment length, the ``{duration}s``
            in a segment's name.
        clock_state: Whether the system clock is synchronised, as the
            promoter asks it: ``False`` adds the ``_unsynced`` marker.
        mover: Mover of the orphans; tests pass their own to wait for it.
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
    orphans_empty = 0
    registry = TimestampRegistry()
    mover = mover or DurableMover("orphans")
    clock: list[bool | None] = []  # asked once, at the first orphan
    for stream in ("raw", "processed"):
        buffer_dir = base / ".buffer" / stream
        data_dir = base / "data" / stream
        for wav in sorted(buffer_dir.glob("*.wav")):
            duration: float | None = None
            try:
                # Read once: an unfinalised header is logged at each read.
                duration = wav_duration_s(wav) if wav.stat().st_size else 0.0
                # 0 bytes, or a header without a single frame
                if duration == 0.0:
                    wav.unlink()
                    orphans_empty += 1
                    log.info("workspace.orphan_empty_removed", stream=stream, filename=wav.name)
                    continue
            except OSError:
                log.exception("workspace.orphan_check_failed", filename=wav.name)
            try:
                if not clock:
                    clock.append(clock_state())
                name = _rescued_name(wav, registry, segment_duration_s, clock[0], duration)
                if (data_dir / name).exists():
                    # Never over a file already in data/: name it from its
                    # mtime instead, as before the recorded names.
                    name = _rescued_name(
                        wav, registry, segment_duration_s, clock[0], duration, use_recorded=False
                    )
            except Exception:
                log.exception("workspace.orphan_naming_failed", filename=wav.name)
                name = wav.name
            dst = data_dir / name
            try:
                if dst.exists():
                    # Both names are taken: the orphan stays in .buffer/
                    # under a name no promoter takes, for a person to look at.
                    kept = wav.with_name(f"{wav.name}.collision")
                    wav.rename(kept)
                    log.warning(
                        "workspace.orphan_name_taken", stream=stream, filename=name, kept=kept.name
                    )
                    continue
                mover.move(wav, dst, wait_s=0.0)
                orphans_promoted += 1
                log.info("workspace.orphan_promoted", stream=stream, filename=name)
            except Exception:
                # One orphan never stops the start of recording.
                log.exception("workspace.orphan_move_failed", stream=stream, filename=wav.name)

    log.info(
        "workspace.ensured",
        base=str(base),
        dirs=len(_WORKSPACE_DIRS),
        orphans_promoted=orphans_promoted,
        orphans_empty=orphans_empty,
    )
