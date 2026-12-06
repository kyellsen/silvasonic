"""Durable promotion of a closed segment, bounded so a slow disk cannot stall it.

A segment is moved from ``.buffer/`` to ``data/`` in three steps:

1. ``fsync`` of the file: its audio is on the disk, not only in the page cache;
2. ``os.replace`` into ``data/``, atomic as before;
3. ``fsync`` of the target directory: the new name is on the disk too.

Without them a power loss took the segments of the last ~30 s (the kernel's
writeback delay) while the database already listed them (finding of
2026-12-06 on the measurement device).

Bounds:

- **One worker per mover.**  Every ``fsync`` of a mover runs in its one helper
  thread, so a mover never has more than one sync outstanding, whatever the
  number of callers.
- **One wait per move.**  A caller waits for both syncs of its file together
  at most ``timeout_s``, and less when it passes ``wait_s``: a promotion pass
  gives all its files one budget, and the orphan rescue and the final pass at
  a stop wait for nothing.  A file whose syncs did not finish in time is moved
  anyway, not durable.
- **Catch-up.**  Each file moved without its syncs goes on the mover's debt,
  at most ``debt_max`` paths.  The worker syncs the debt, files first and then
  their directories, as soon as the disk answers again, and logs that it
  did.  While the worker is busy, every further move skips the wait and adds
  to the debt, so a disk that hangs costs durability, never promotion.

FFmpeg is a separate process writing other files and never waits for the
promoter.  On ext4 an ``fsync`` forces a journal commit, which can briefly
hold up FFmpeg's writes as well; the Recorder README says how that is
measured.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import structlog

log = structlog.get_logger()

SYNC_TIMEOUT_S = 5.0
"""Longest wait of one move, or of one promotion pass, for its syncs."""

SYNC_SLOW_S = 0.5
"""A durable promotion whose syncs took longer than this is logged."""

DEBT_MAX = 256
"""Most files a mover keeps to sync later: 42 min of one stream at 10 s."""

TARGET_XATTR = "user.silvasonic.target"
"""Extended attribute holding the name a file is moved to in ``data/``.

Set before the file's sync, so it reaches the disk with the audio.  If a power
cut undoes the move, the rescue at the next start reads it and gives the file
back the name the Indexer may already have listed.
"""

#: Reasons a promotion was not durable.
SYNC_PENDING = "sync_pending"
SYNC_TIMEOUT = "sync_timeout"
SYNC_FAILED = "sync_failed"
SYNC_DEFERRED = "sync_deferred"
SYNC_UNAVAILABLE = "sync_unavailable"  # the helper thread could not be started

# The name the SegmentPromoter gives a segment (ADR-0011), and nothing else.
_TARGET_NAME = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z_\d+s_[0-9a-f]{8}_\d{8}(?:_unsynced)?\.wav"
)


def fsync_path(path: Path, *, directory: bool) -> None:
    """``fsync`` a file or a directory by path."""
    fd = os.open(path, os.O_RDONLY | (os.O_DIRECTORY if directory else 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def record_target(path: Path, name: str) -> OSError | None:
    """Note on ``path`` the name it is moved to; the error if the filesystem refuses."""
    try:
        os.setxattr(path, TARGET_XATTR, name.encode())
    except OSError as exc:
        return exc
    return None


def recorded_target(path: Path) -> str | None:
    """The segment name :func:`record_target` noted on ``path``, if it is one.

    Only a name of the promoter's own form counts: ASCII, no NUL, no path,
    ``{timestamp}_{duration}s_{run_id}_{seq:08d}[_unsynced].wav``.
    """
    try:
        raw = os.getxattr(path, TARGET_XATTR)
    except OSError:
        return None
    try:
        name = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    return name if _TARGET_NAME.fullmatch(name) else None


@dataclass(frozen=True)
class MoveResult:
    """How a move went.

    Attributes:
        durable: File and directory were synced before the move returned.
        sync_s: Time the move waited for its syncs; for ``sync_pending`` the
            age of the sync still running, so a hang shows in ``sync_max_s``.
        reason: Why the move was not durable, else ``None``.
    """

    durable: bool
    sync_s: float
    reason: str | None = None


class _Job:
    """The syncs of one waited-for move: done by the worker, awaited by the caller."""

    def __init__(self, src: Path, dst: Path) -> None:
        self.src = src
        self.dst = dst
        self.started = time.monotonic()
        self.file_done = threading.Event()
        self.renamed = threading.Event()
        self.done = threading.Event()
        self.rename_failed = False
        self.failed = False
        self.abandoned = False  # the caller stopped waiting; set under the mover's lock


class DurableMover:
    """Move files durably: one helper thread, one bounded wait per move.

    One mover serves one stream.  It is shared by every promoter of that
    stream across pipeline restarts, so a sync left running before a restart
    still makes the next promoter skip, and its debt is synced all the same.

    Args:
        name: Stream or purpose, for logs and the helper thread's name.
        timeout_s: Longest wait of one move for its syncs.
        fsync: The sync function; tests replace it.
        debt_max: Most files kept to sync later; the oldest beyond it are
            dropped, logged, and left to the kernel's writeback.
    """

    def __init__(
        self,
        name: str,
        *,
        timeout_s: float = SYNC_TIMEOUT_S,
        fsync: Callable[..., None] = fsync_path,
        debt_max: int = DEBT_MAX,
    ) -> None:
        """Initialise the mover with no sync outstanding."""
        self._name = name
        self._timeout_s = timeout_s
        self._fsync = fsync
        self._debt_max = debt_max
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._worker: threading.Thread | None = None
        self._sync_started = 0.0
        # Path -> whether its move was told not to wait (stop, rescue)
        self._debt: dict[Path, bool] = {}
        self._dropped = 0
        self._not_durable_streak = 0
        self._failed_streak = {False: 0, True: 0}  # per kind: file, directory
        self._late_streak = 0
        self._late_files = 0
        self._start_failures = 0
        self._xattr_errors: set[int | None] = set()

    @property
    def timeout_s(self) -> float:
        """Longest wait of one move for its syncs."""
        return self._timeout_s

    @property
    def sync_pending(self) -> bool:
        """Whether the helper thread is still syncing."""
        with self._lock:
            return self._worker is not None

    def wait_idle(self, timeout: float) -> bool:
        """Wait until every sync and the debt are done; ``False`` on timeout.

        A debt whose helper thread could not be started is not done either.
        For tests: the service's stop moves its last files without waiting
        and never waits for the debt.
        """
        with self._idle:
            return self._idle.wait_for(lambda: self._worker is None and not self._debt, timeout)

    def move(
        self, src: Path, dst: Path, *, wait_s: float | None = None, defer: bool = False
    ) -> MoveResult:
        """Sync ``src``, move it to ``dst``, sync ``dst``'s directory.

        Args:
            src: Closed file in ``.buffer/``.
            dst: Its path in ``data/``.
            wait_s: Longest wait for the syncs, capped at ``timeout_s``;
                ``0`` moves at once and syncs in the background: a pass
                whose budget is spent, reported like a wait that ran out.
            defer: The caller never waits (the final pass of a stop, the
                rescue): moves at once, ``sync_deferred``, and its catch-up
                is no news of a slow disk.

        No failure of the syncs or of their helper thread leaves this method:
        it costs durability, never the promotion.

        Raises:
            OSError: The move itself failed; ``src`` stays where it was.
        """
        cap = self._timeout_s if wait_s is None else min(wait_s, self._timeout_s)
        wait = 0.0 if defer else cap
        self._note_target(src, dst.name)
        with self._lock:
            busy = self._worker is not None
            job = None
            started = busy
            if not busy and wait > 0:
                job = _Job(src, dst)
                started = self._start_worker(job)
                if not started:
                    job = None
            age = time.monotonic() - self._sync_started if busy else 0.0

        if job is None:
            os.replace(src, dst)
            with self._lock:
                self._add_debt(dst, deferred=defer)
                if self._worker is None:
                    started = self._start_worker(None)
            # Without a wait of its own: told not to wait, or its pass's budget is spent
            unwaited = SYNC_DEFERRED if defer else SYNC_TIMEOUT
            reason = SYNC_PENDING if busy else unwaited
            return self._report(
                dst,
                MoveResult(
                    durable=False, sync_s=age, reason=reason if started else SYNC_UNAVAILABLE
                ),
            )

        deadline = job.started + wait
        job.file_done.wait(max(0.0, deadline - time.monotonic()))
        try:
            os.replace(src, dst)
        except OSError:
            job.rename_failed = True
            raise
        finally:
            job.renamed.set()
        job.done.wait(max(0.0, deadline - time.monotonic()))
        waited = time.monotonic() - job.started
        with self._lock:
            finished = job.done.is_set()
            if not finished:
                job.abandoned = True
        if not finished:
            return self._report(dst, MoveResult(durable=False, sync_s=waited, reason=SYNC_TIMEOUT))
        if job.failed:
            return self._report(dst, MoveResult(durable=False, sync_s=waited, reason=SYNC_FAILED))
        return self._report(dst, MoveResult(durable=True, sync_s=waited))

    # -- helper thread -------------------------------------------------------

    def _start_worker(self, job: _Job | None) -> bool:
        """Start the helper thread; the caller holds the lock.

        Returns:
            ``False`` if no thread could be started (``RuntimeError`` at a pids
            limit or under memory pressure).  The mover stays idle then, and
            its debt waits for the next move that can start one.
        """
        self._sync_started = time.monotonic()
        worker = threading.Thread(
            target=self._work, args=(job,), name=f"fsync-{self._name}", daemon=True
        )
        try:
            worker.start()
        except Exception as exc:
            self._start_failures += 1
            failures = self._start_failures
            if failures & (failures - 1) == 0:
                log.error(
                    "segment.sync_thread_failed",
                    stream=self._name,
                    error=repr(exc),
                    in_a_row=failures,
                )
            return False
        # Set while the lock is held: the thread checks it only under the lock.
        self._worker = worker
        self._start_failures = 0
        return True

    def _exit_if_idle(self) -> bool:
        """End the helper if no debt is left; the caller holds the lock.

        Deciding "nothing left" and clearing ``_worker`` in one critical
        section means a move that adds debt either sees no worker and starts
        one, or sees this one and is drained by it.
        """
        if self._debt:
            return False
        if self._worker is threading.current_thread():
            self._worker = None
            self._idle.notify_all()
        return True

    def _work(self, job: _Job | None) -> None:
        """Run one move's syncs, then the debt, until nothing is left."""
        try:
            if job is not None and self._run_job(job):
                return
            self._drain()
        finally:
            # Only after an unexpected error: the normal exits cleared it.
            with self._idle:
                if self._worker is threading.current_thread():
                    self._worker = None
                    self._idle.notify_all()

    def _sync(self, path: Path, *, directory: bool, moved_to: Path | None = None) -> bool:
        """One ``fsync``; a failure is logged and returns ``False``.

        ``moved_to`` is where ``path`` is when its caller moved it before
        this thread opened it.
        """
        self._sync_started = time.monotonic()
        try:
            try:
                self._fsync(path, directory=directory)
            except FileNotFoundError:
                if moved_to is None:
                    raise
                self._fsync(moved_to, directory=directory)
        except OSError as exc:
            self._log_failure(path, directory, exc)
            return False
        with self._lock:
            self._failed_streak[directory] = 0
        return True

    def _run_job(self, job: _Job) -> bool:
        """Sync the file, wait for its move, sync the new directory.

        Returns:
            Whether the helper ended, because no debt was left.
        """
        try:
            file_ok = self._sync(job.src, directory=False, moved_to=job.dst)
        finally:
            job.file_done.set()
        job.renamed.wait()
        # After a failed file sync the directory is not synced: the audio may
        # be lost, and a durable name for it would only hide that.
        dir_ok = file_ok and not job.rename_failed and self._sync(job.dst.parent, directory=True)
        with self._idle:
            job.failed = not (file_ok and dir_ok) and not job.rename_failed
            job.done.set()
            abandoned = job.abandoned
            ended = self._exit_if_idle()
        if abandoned and not job.failed:
            self._log_late(files=1, deferred=0, sync_s=time.monotonic() - job.started)
        return ended

    def _drain(self) -> None:
        """Sync every file moved without its syncs, then their directories."""
        while True:
            with self._idle:
                if self._exit_if_idle():
                    return
                paths = dict(self._debt)
                self._debt.clear()
            started = time.monotonic()
            synced: list[Path] = []
            for path in paths:
                if not path.exists():  # deleted meanwhile: nothing left to sync
                    continue
                if self._sync(path, directory=False):
                    synced.append(path)
            directories = {path.parent for path in synced}
            ok = {d for d in directories if self._sync(d, directory=True)}
            done = [path for path in synced if path.parent in ok]
            if done:
                self._log_late(
                    files=len(done),
                    deferred=sum(1 for path in done if paths[path]),
                    sync_s=time.monotonic() - started,
                )

    def _add_debt(self, path: Path, *, deferred: bool) -> None:
        """Keep ``path`` to sync later; the caller holds the lock.

        ``deferred``: its move was told not to wait (``defer``), at a stop or
        a rescue, rather than outlasting its wait or a pass's spent budget.
        """
        self._debt[path] = deferred
        if len(self._debt) > self._debt_max:
            del self._debt[next(iter(self._debt))]
            self._dropped += 1
            if self._dropped & (self._dropped - 1) == 0:
                log.warning(
                    "segment.sync_debt_full",
                    stream=self._name,
                    dropped=self._dropped,
                    debt_max=self._debt_max,
                )

    # -- reporting -----------------------------------------------------------

    def _note_target(self, src: Path, name: str) -> None:
        """Record the target name on ``src``; a refusal is logged once per errno."""
        exc = record_target(src, name)
        if exc is None:
            return
        with self._lock:
            first = exc.errno not in self._xattr_errors
            self._xattr_errors.add(exc.errno)
        if first:
            log.warning(
                "segment.target_xattr_failed",
                stream=self._name,
                errno=exc.errno,
                error=repr(exc),
            )

    def _log_failure(self, path: Path, directory: bool, exc: OSError) -> None:
        """A write error the disk reported, at 1, 2, 4, 8 … in a row of its kind.

        Linux reports a writeback error to one ``fsync`` only and marks the
        pages clean; a retry would succeed without writing anything, so a
        failed sync is never retried.
        """
        with self._lock:
            self._failed_streak[directory] += 1
            streak = self._failed_streak[directory]
        if streak & (streak - 1) == 0:
            log.error(
                "segment.sync_failed",
                stream=self._name,
                path=path.name,
                directory=directory,
                error=repr(exc),
                in_a_row=streak,
            )

    def _log_late(self, *, files: int, deferred: int, sync_s: float) -> None:
        """Files made durable after their move, at 1, 2, 4, 8 … catch-ups in a row.

        ``cause`` tells a slow disk from the normal catch-up of a stop or a
        rescue: ``deferred`` when every file's move was told not to wait,
        ``slow`` when at least one was not synced within its own move: it
        outlasted its wait, found the helper busy or none started, or came
        after its pass had spent the budget.  It says why the files
        were synced late, not how long it took: a stop on a slow disk reports
        ``deferred`` for its files, and ``sync_s`` shows the slowness.  A move
        in flight at the stop that outlasts its wait still reports ``slow``.
        """
        with self._lock:
            self._late_streak += 1
            self._late_files += files
            streak, total = self._late_streak, self._late_files
        if streak & (streak - 1) == 0:
            log.info(
                "segment.sync_late",
                stream=self._name,
                cause="deferred" if deferred == files else "slow",
                files=files,
                deferred=deferred,
                sync_s=round(sync_s, 3),
                files_in_a_row=total,
                in_a_row=streak,
            )

    def _report(self, dst: Path, result: MoveResult) -> MoveResult:
        """Log what the stream's promotions cost and when they stop being durable."""
        with self._lock:
            if result.durable:
                streak, self._not_durable_streak = self._not_durable_streak, 0
                self._late_streak = self._late_files = 0
            elif result.reason != SYNC_DEFERRED:
                self._not_durable_streak += 1
                streak = self._not_durable_streak
            else:
                streak = 0
        if not result.durable:
            # At 1, 2, 4, 8 … in a row: a hanging disk is visible without a
            # line per segment.  A move that was told not to wait is not news.
            if streak and streak & (streak - 1) == 0:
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
