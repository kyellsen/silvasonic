"""Bytes the analyzers' clips take on the recordings' filesystem (``Storage.breakdown``).

No size of a clip is booked anywhere: an analyzer writes each clip under
``{workspaces}/{analyzer}/clips/`` and the Janitor deletes it.  So the API
sums those directories itself, and keeps the sum for ``CLIPS_TTL_S``:

- **Who and when:** the API, on a ``GET /storage`` that finds the sum older
  than ``CLIPS_TTL_S``, at most one walk at a time per process; the others
  wait for it and share its result.
- **What it costs:** the walk runs in a worker thread, so the API keeps
  answering.  It reads directory entries and their sizes (``os.scandir``,
  ``lstat``); it opens no file, follows no link and writes nothing, and the
  Recorder's workspace is not among the directories.  A clip deleted while
  the walk runs is skipped.
- **What counts:** only a clips directory on the same filesystem as the
  recordings, since the breakdown is of that filesystem.  ``None`` when the
  workspaces are not mounted there at all, as on a development machine.
"""

import asyncio
import os
import time
from collections.abc import Callable
from pathlib import Path

from silvasonic.core.schemas.analysis import ANALYZER_MODULES

#: How long a sum is served before the next ``GET /storage`` walks again.
CLIPS_TTL_S = 300.0


def _directory_bytes(root: Path) -> int:
    """Bytes of the regular files below ``root``; links and vanished entries skipped."""
    total = 0
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return total


def clip_bytes_now(workspaces: Path, storage: Path) -> int | None:
    """Sum the clips of every analyzer on the filesystem holding ``storage``."""
    try:
        device = os.stat(storage).st_dev
        if os.stat(workspaces).st_dev != device:
            return None
    except OSError:
        return None
    total = 0
    for analyzer in ANALYZER_MODULES:
        root = workspaces / analyzer / "clips"
        try:
            if os.stat(root).st_dev != device:
                continue
        except OSError:
            continue
        total += _directory_bytes(root)
    return total


class ClipSizes:
    """The clip sum of one process, walked again once it is ``ttl`` seconds old."""

    def __init__(
        self, ttl: float = CLIPS_TTL_S, clock: Callable[[], float] = time.monotonic
    ) -> None:
        """Keep a sum for ``ttl`` seconds by ``clock``."""
        self._ttl = ttl
        self._clock = clock
        self._lock = asyncio.Lock()
        self._key: tuple[Path, Path] | None = None
        self._value: int | None = None
        self._at = 0.0

    async def get(self, workspaces: Path, storage: Path) -> int | None:
        """The current sum, walking only if the kept one is too old or of other paths."""
        async with self._lock:
            key = (workspaces, storage)
            if self._key == key and self._clock() - self._at < self._ttl:
                return self._value
            self._value = await asyncio.to_thread(clip_bytes_now, workspaces, storage)
            self._key, self._at = key, self._clock()
            return self._value


#: The API's one clip sum.
CLIP_SIZES = ClipSizes()
