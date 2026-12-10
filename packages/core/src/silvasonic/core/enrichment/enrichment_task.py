"""Species enrichment as a background task.

An analyzer's loop hands over the labels it detected and moves on; this task
looks them up on Wikipedia (:mod:`silvasonic.core.enrichment.wiki_enricher`),
one at a time.  The two share nothing but an in-memory queue, so a station
without internet analyses at full speed: only this task waits.  Each analyzer
runs a task of its own, for its own species and into its own workspace.

*   **Queue.**  Labels whose species still lacks a description or a picture.
    It is filled once at start from the analyzer's rows in the ``species``
    table, so what an earlier run could not look up is tried again, and
    afterwards by the analysis loop with the labels of each analysed
    recording.  Handing over is a set insert: no I/O, nothing to await.
*   **No needless reads.**  A species that is complete is never queued again,
    and one whose lookup stayed incomplete (no article, no usable picture)
    not before the enricher's retry interval has passed.  So a label detected
    in every recording costs the station database nothing.
*   **Polite.**  While more labels are queued, the task pauses
    ``LOOKUP_PAUSE_S`` between two lookups, so a full queue after an upgrade
    does not reach Wikimedia as one burst.
*   **Offline.**  When Wikimedia gives no usable answer (no connection, a
    server error, a rate limit) the label stays queued and the task sleeps,
    one minute doubling up to one hour, until a lookup gets through again.
    The label moves to the end of the queue, so one title that keeps failing
    does not hold up the others.
*   **Failures stay here.**  Any other error is logged and costs the label
    its place in the queue; the next detection of the species or the next
    start queues it again.  In periodic DB-polling mode the label is also put
    on the enricher's retry cooldown (``RETRY_INTERVAL_S``) so polling does
    not hammer Wikimedia with the same failing species every minute.  Nothing
    raised here reaches the analysis loop.
*   **Shutdown.**  The task ends with the task that started it; ``stop()``
    cancels it and waits until it is gone.  An HTTP request in flight is
    cancelled with it; a picture half written is removed.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import overload

import structlog
from silvasonic.core.enrichment.wiki_enricher import (
    RETRY_INTERVAL_S,
    SpeciesIdOf,
    WikiUnreachableError,
    enrich_if_needed,
    labels_to_enrich,
)

log = structlog.get_logger()

# Pause after an unreachable Wikipedia: starts here, doubles up to the maximum
BACKOFF_START_S = 60.0
BACKOFF_MAX_S = 3600.0

# Upper bound for one species: both summaries, the attribution and the picture
LOOKUP_TIMEOUT_S = 300.0

# Pause after an unexpected failure, so a broken database is not hammered
FAILURE_PAUSE_S = 30.0

# Pause between two lookups while more are queued.  A lookup is four or five
# requests; after an upgrade some sixty species may be queued at once, and
# Wikimedia throttles bursts of thumbnail renderings.  Only this task waits.
LOOKUP_PAUSE_S = 1.5

# Default interval between periodic database polls in multi-analyzer mode
# (used by silvasonic-processor so workers need no internet access, ADR-0042).
POLL_INTERVAL_S = 60.0

QueueKey = str | tuple[str, str]


def _log_unexpected_end(task: asyncio.Task[None]) -> None:
    """Say so when the task ended by anything but cancellation.

    The loop catches every ``Exception``, so this is a defect, not an outage.
    Analysis goes on without enrichment until the service restarts.
    """
    if task.cancelled():
        return
    error = task.exception()
    log.error("wiki_enrichment_task_ended", error=repr(error) if error else None)


class EnrichmentTask:
    """Looks up queued species on Wikipedia, apart from the analysis loop.

    Supports two operating modes:

    1. **Legacy single-analyzer mode** (``EnrichmentTask(workspace_dir, analyzer, species_id_of)``):
       seeded once at start and fed via :meth:`enqueue` by the analyzer loop.
    2. **Multi-analyzer DB-polling mode** (``EnrichmentTask.for_analyzers(analyzers)`` or
       ``EnrichmentTask(analyzers=...)``): periodically polls :func:`labels_to_enrich`
       for each configured ``(analyzer, workspace_dir)`` pair and looks up ``Species``
       rows directly from SQLite without importing any analyzer service package.
    """

    @overload
    def __init__(
        self,
        workspace_dir: Path,
        analyzer: str,
        species_id_of: SpeciesIdOf | None = None,
        *,
        poll_interval_s: float | None = None,
    ) -> None: ...

    @overload
    def __init__(
        self,
        *,
        analyzers: Sequence[tuple[str, Path]] | Mapping[str, Path],
        poll_interval_s: float = POLL_INTERVAL_S,
    ) -> None: ...

    def __init__(
        self,
        workspace_dir: Path | None = None,
        analyzer: str | None = None,
        species_id_of: SpeciesIdOf | None = None,
        *,
        analyzers: Sequence[tuple[str, Path]] | Mapping[str, Path] | None = None,
        poll_interval_s: float | None = None,
    ) -> None:
        """Create the queue; nothing runs before :meth:`start`."""
        if analyzers is not None:
            if workspace_dir is not None or analyzer is not None or species_id_of is not None:
                msg = "Pass either (workspace_dir, analyzer) or analyzers=..., not both"
                raise ValueError(msg)
            pairs = (
                tuple((name, Path(path)) for name, path in analyzers.items())
                if isinstance(analyzers, Mapping)
                else tuple((name, Path(path)) for name, path in analyzers)
            )
            if not pairs:
                msg = "At least one (analyzer, workspace_dir) pair is required"
                raise ValueError(msg)
            effective_poll = POLL_INTERVAL_S if poll_interval_s is None else poll_interval_s
            if effective_poll <= 0:
                msg = "poll_interval_s must be positive"
                raise ValueError(msg)
            self._multi = True
            self._analyzers: tuple[tuple[str, Path], ...] = pairs
            self._workspaces: dict[str, Path] = dict(pairs)
            self._workspace_dir: Path | None = None
            self._analyzer: str | None = None
            self._species_id_of: SpeciesIdOf | None = None
            self._poll_interval_s: float | None = effective_poll
        else:
            if workspace_dir is None or analyzer is None:
                msg = "workspace_dir and analyzer are required when analyzers is not provided"
                raise ValueError(msg)
            if poll_interval_s is not None and poll_interval_s <= 0:
                msg = "poll_interval_s must be positive"
                raise ValueError(msg)
            self._multi = False
            self._analyzers = ((analyzer, workspace_dir),)
            self._workspaces = {analyzer: workspace_dir}
            self._workspace_dir = workspace_dir
            self._analyzer = analyzer
            self._species_id_of = species_id_of
            self._poll_interval_s = poll_interval_s

        # Insertion-ordered set of items waiting for a lookup
        self._pending: dict[QueueKey, None] = {}
        # Items with nothing left to look up, for this process
        self._settled: set[QueueKey] = set()
        # Key -> monotonic time before which an incomplete lookup is not repeated
        self._not_before: dict[QueueKey, float] = {}
        self._wakeup = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._backoff_s = 0.0

    @classmethod
    def for_analyzers(
        cls,
        analyzers: Sequence[tuple[str, Path]] | Mapping[str, Path],
        *,
        poll_interval_s: float = POLL_INTERVAL_S,
    ) -> EnrichmentTask:
        """Create a DB-polling task covering multiple ``(analyzer, workspace_dir)`` pairs."""
        return cls(analyzers=analyzers, poll_interval_s=poll_interval_s)

    @property
    def pending(self) -> tuple[str, ...]:
        """The queued labels, in order."""
        return tuple(key[1] if isinstance(key, tuple) else key for key in self._pending)

    @property
    def pending_items(self) -> tuple[tuple[str, str], ...]:
        """The queued ``(analyzer, label)`` pairs, in order."""
        return tuple(
            key if isinstance(key, tuple) else (self._analyzer or "", key) for key in self._pending
        )

    @property
    def running(self) -> bool:
        """Whether the background task is alive."""
        return self._task is not None and not self._task.done()

    def enqueue(self, labels: Iterable[str], *, analyzer: str | None = None) -> None:
        """Queue labels for a lookup.  Returns at once: no I/O, no await."""
        if self._multi:
            if analyzer is None or analyzer not in self._workspaces:
                msg = f"Unknown analyzer {analyzer!r} for multi-analyzer EnrichmentTask"
                raise ValueError(msg)
            target_analyzer = analyzer
        else:
            target_analyzer = None

        added = False
        now = time.monotonic()
        for label in sorted(set(labels)):
            key: QueueKey = (target_analyzer, label) if target_analyzer is not None else label
            if key in self._settled or key in self._pending:
                continue
            if now < self._not_before.get(key, 0.0):
                continue
            self._pending[key] = None
            added = True
        if added:
            self._wakeup.set()

    def start(self) -> None:
        """Start the background task, tied to the life of the calling task.

        When the caller's task ends, however it ends (return, cancellation,
        crash), the enrichment task is cancelled with it.
        """
        if self.running:
            return
        task_name = "species-enrichment" if self._multi else f"{self._analyzer}-species-enrichment"
        task = asyncio.create_task(self._run(), name=task_name)
        task.add_done_callback(_log_unexpected_end)
        self._task = task
        owner = asyncio.current_task()
        if owner is not None:
            owner.add_done_callback(lambda _owner: task.cancel())

    async def stop(self) -> None:
        """Cancel the background task and wait until it is gone."""
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        await asyncio.wait({task})

    async def _seed(self) -> None:
        """Queue what the ``species`` table shows as not yet described."""
        for analyzer, _workspace in self._analyzers:
            try:
                labels = await labels_to_enrich(analyzer)
            except Exception:
                # Without the seed the queue still fills from new detections or the next poll
                log.warning("wiki_enrichment_seed_failed", analyzer=analyzer, exc_info=True)
                continue
            self.enqueue(labels, analyzer=analyzer if self._multi else None)

    def _unpack(self, key: QueueKey) -> tuple[str, Path, str]:
        """Return ``(analyzer, workspace_dir, label)`` for a queued key."""
        if isinstance(key, tuple):
            analyzer, label = key
            return analyzer, self._workspaces[analyzer], label
        assert self._analyzer is not None and self._workspace_dir is not None
        return self._analyzer, self._workspace_dir, key

    async def _run(self) -> None:
        await self._seed()
        next_poll_at: float | None = (
            time.monotonic() + self._poll_interval_s if self._poll_interval_s is not None else None
        )
        while True:
            if (
                self._poll_interval_s is not None
                and next_poll_at is not None
                and time.monotonic() >= next_poll_at
            ):
                await self._seed()
                next_poll_at = time.monotonic() + self._poll_interval_s

            if not self._pending:
                self._wakeup.clear()
                if next_poll_at is None:
                    await self._wakeup.wait()
                else:
                    wait_s = max(0.0, next_poll_at - time.monotonic())
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._wakeup.wait(), timeout=wait_s)
                continue

            key = next(iter(self._pending))
            analyzer, workspace_dir, label = self._unpack(key)
            try:
                async with asyncio.timeout(LOOKUP_TIMEOUT_S):
                    if self._species_id_of is not None:
                        result = await enrich_if_needed(
                            label,
                            workspace_dir,
                            analyzer=analyzer,
                            species_id_of=self._species_id_of,
                        )
                    else:
                        result = await enrich_if_needed(
                            label,
                            workspace_dir,
                            analyzer=analyzer,
                        )
            except (WikiUnreachableError, TimeoutError) as exc:
                # Not now: keep the item, at the end of the queue, and try again later
                self._pending.pop(key, None)
                self._pending[key] = None
                self._backoff_s = min(max(self._backoff_s * 2, BACKOFF_START_S), BACKOFF_MAX_S)
                log.info(
                    "wiki_unreachable",
                    analyzer=analyzer,
                    label=label,
                    error=str(exc),
                    retry_in_s=self._backoff_s,
                    pending=len(self._pending),
                )
                await asyncio.sleep(self._backoff_s)
                continue
            except Exception:
                log.warning("wiki_enrichment_failed", analyzer=analyzer, label=label, exc_info=True)
                self._pending.pop(key, None)
                if self._poll_interval_s is not None:
                    self._not_before[key] = time.monotonic() + RETRY_INTERVAL_S
                await asyncio.sleep(FAILURE_PAUSE_S)
                continue

            self._backoff_s = 0.0
            self._pending.pop(key, None)
            if result.settled:
                self._settled.add(key)
                self._not_before.pop(key, None)
            else:
                self._not_before[key] = time.monotonic() + RETRY_INTERVAL_S
            if self._pending:
                await asyncio.sleep(LOOKUP_PAUSE_S)
