"""Durable promotion of a closed segment, bounded so a slow disk cannot stall it.

A segment is moved from ``.buffer/`` to ``data/`` in three steps:

1. ``fsync`` of the file: its audio is on the disk, not only in the page cache;
2. ``os.replace`` into ``data/``, atomic as before;
3. ``fsync`` of the target directory: the new name is on the disk too.

Without them a power loss took the segments of the last ~30 s (the kernel's
writeback delay) while the database already listed them (finding of
2026-12-06 on the measurement device).

Each ``fsync`` runs in a helper thread that the promoter waits for at most
``SYNC_TIMEOUT_S``.  A sync that takes longer is left running, and the file
is moved anyway, not durable.  While it runs, the stream's next segments are
moved without a sync, so a disk that hangs costs durability, never promotion:
at most one sync per stream is ever outstanding, the promoter waits at most
``SYNC_TIMEOUT_S`` per segment, and nothing queues up.  FFmpeg is a separate
process writing other files and never waits for any of this.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import structlog

log = structlog.get_logger()

SYNC_TIMEOUT_S = 5.0
"""Longest wait for one ``fsync`` before the file is moved without it."""

SYNC_SLOW_S = 0.5
"""A durable promotion whose syncs took longer than this is logged."""

#: Reasons a promotion was not durable.
SYNC_PENDING = "sync_pending"
SYNC_TIMEOUT = "sync_timeout"
SYNC_FAILED = "sync_failed"


def fsync_path(path: Path, *, directory: bool) -> None:
    """``fsync`` a file or a directory by path."""
    fd = os.open(path, os.O_RDONLY | (os.O_DIRECTORY if directory else 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class MoveResult:
    """How a move went: whether it is durable and how long its syncs took."""

    durable: bool
    sync_s: float
    reason: str | None = None


class DurableMover:
    """Move files durably, at most one outstanding ``fsync`` at a time.

    One mover serves one stream.  It is shared by every promoter of that
    stream across pipeline restarts, so a sync left running by a promoter
    before a restart still makes its successor skip.

    Args:
        name: Stream or purpose, for logs and the helper thread's name.
        timeout_s: Longest wait for one ``fsync``.
        fsync: The sync function; tests replace it.
    """

    def __init__(
        self,
        name: str,
        *,
        timeout_s: float = SYNC_TIMEOUT_S,
        fsync: Callable[..., None] = fsync_path,
    ) -> None:
        """Initialise the mover with no sync outstanding."""
        self._name = name
        self._timeout_s = timeout_s
        self._fsync = fsync
        self._lock = threading.Lock()
        self._pending: threading.Thread | None = None
        self._not_durable_streak = 0

    @property
    def sync_pending(self) -> bool:
        """Whether a sync that outlived its wait is still running."""
        with self._lock:
            return self._pending is not None and self._pending.is_alive()

    def move(self, src: Path, dst: Path) -> MoveResult:
        """Sync ``src``, move it to ``dst``, sync ``dst``'s directory.

        Raises:
            OSError: The move itself failed; ``src`` stays where it was.
        """
        if self.sync_pending:
            os.replace(src, dst)
            return self._report(dst, MoveResult(durable=False, sync_s=0.0, reason=SYNC_PENDING))

        file_reason, file_s = self._bounded_sync(src, directory=False)
        os.replace(src, dst)
        if file_reason is not None:
            return self._report(dst, MoveResult(durable=False, sync_s=file_s, reason=file_reason))

        dir_reason, dir_s = self._bounded_sync(dst.parent, directory=True)
        return self._report(
            dst,
            MoveResult(durable=dir_reason is None, sync_s=file_s + dir_s, reason=dir_reason),
        )

    def _bounded_sync(self, path: Path, *, directory: bool) -> tuple[str | None, float]:
        """Run one ``fsync`` in a helper thread and wait at most ``timeout_s``.

        Returns:
            ``None`` and the time waited when the sync succeeded; otherwise
            the reason it did not count.
        """
        errors: list[OSError] = []

        def run() -> None:
            try:
                self._fsync(path, directory=directory)
            except OSError as exc:
                errors.append(exc)

        thread = threading.Thread(target=run, name=f"fsync-{self._name}", daemon=True)
        started = time.monotonic()
        thread.start()
        thread.join(self._timeout_s)
        waited = time.monotonic() - started
        if thread.is_alive():
            with self._lock:
                self._pending = thread
            return SYNC_TIMEOUT, waited
        if errors:
            # Linux reports a writeback error to one fsync only and marks the
            # pages clean; a retry would succeed without writing anything.
            log.error(
                "segment.sync_failed",
                stream=self._name,
                path=path.name,
                directory=directory,
                error=repr(errors[0]),
            )
            return SYNC_FAILED, waited
        return None, waited

    def _report(self, dst: Path, result: MoveResult) -> MoveResult:
        """Log what the stream's promotions cost and when they stop being durable."""
        with self._lock:
            if result.durable:
                streak, self._not_durable_streak = self._not_durable_streak, 0
            else:
                self._not_durable_streak += 1
                streak = self._not_durable_streak
        if not result.durable:
            # At 1, 2, 4, 8 … in a row: a hanging disk is visible without a
            # line per segment.
            if streak & (streak - 1) == 0:
                log.warning(
                    "segment.not_durable",
                    stream=self._name,
                    filename=dst.name,
                    reason=result.reason,
                    sync_s=round(result.sync_s, 3),
                    in_a_row=streak,
                )
        elif streak:
            log.info("segment.durable_again", stream=self._name, after=streak)
        if result.durable and result.sync_s > SYNC_SLOW_S:
            log.warning(
                "segment.sync_slow",
                stream=self._name,
                filename=dst.name,
                sync_s=round(result.sync_s, 3),
            )
        return result
