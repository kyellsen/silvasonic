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
    start queues it again.  Nothing raised here reaches the analysis loop.
*   **Shutdown.**  The task ends with the task that started it; ``stop()``
    cancels it and waits until it is gone.  An HTTP request in flight is
    cancelled with it; a picture half written is removed.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable
from pathlib import Path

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

    Args:
        workspace_dir: The analyzer's workspace; pictures go to its ``wiki/img/``.
        analyzer: Whose species rows are looked up (``species.analyzer``).
        species_id_of: The analyzer's mapping of a label to its ``species.id``.
    """

    def __init__(self, workspace_dir: Path, analyzer: str, species_id_of: SpeciesIdOf) -> None:
        """Create the queue; nothing runs before :meth:`start`."""
        self._workspace_dir = workspace_dir
        self._analyzer = analyzer
        self._species_id_of = species_id_of
        # Insertion-ordered set of labels waiting for a lookup
        self._pending: dict[str, None] = {}
        # Labels with nothing left to look up, for this process
        self._settled: set[str] = set()
        # Label -> monotonic time before which an incomplete lookup is not repeated
        self._not_before: dict[str, float] = {}
        self._wakeup = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._backoff_s = 0.0

    @property
    def pending(self) -> tuple[str, ...]:
        """The queued labels, next lookup first."""
        return tuple(self._pending)

    @property
    def running(self) -> bool:
        """Whether the background task is alive."""
        return self._task is not None and not self._task.done()

    def enqueue(self, labels: Iterable[str]) -> None:
        """Queue labels for a lookup.  Returns at once: no I/O, no await."""
        added = False
        now = time.monotonic()
        for label in sorted(set(labels)):
            if label in self._settled or label in self._pending:
                continue
            if now < self._not_before.get(label, 0.0):
                continue
            self._pending[label] = None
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
        task = asyncio.create_task(self._run(), name=f"{self._analyzer}-species-enrichment")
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
        try:
            self.enqueue(await labels_to_enrich(self._analyzer))
        except Exception:
            # Without the seed the queue still fills from new detections
            log.warning("wiki_enrichment_seed_failed", exc_info=True)

    async def _run(self) -> None:
        await self._seed()
        while True:
            if not self._pending:
                self._wakeup.clear()
                await self._wakeup.wait()
                continue

            label = next(iter(self._pending))
            try:
                async with asyncio.timeout(LOOKUP_TIMEOUT_S):
                    result = await enrich_if_needed(
                        label,
                        self._workspace_dir,
                        analyzer=self._analyzer,
                        species_id_of=self._species_id_of,
                    )
            except (WikiUnreachableError, TimeoutError) as exc:
                # Not now: keep the label, at the end of the queue, and try again later
                self._pending.pop(label, None)
                self._pending[label] = None
                self._backoff_s = min(max(self._backoff_s * 2, BACKOFF_START_S), BACKOFF_MAX_S)
                log.info(
                    "wiki_unreachable",
                    label=label,
                    error=str(exc),
                    retry_in_s=self._backoff_s,
                    pending=len(self._pending),
                )
                await asyncio.sleep(self._backoff_s)
                continue
            except Exception:
                log.warning("wiki_enrichment_failed", label=label, exc_info=True)
                self._pending.pop(label, None)
                await asyncio.sleep(FAILURE_PAUSE_S)
                continue

            self._backoff_s = 0.0
            self._pending.pop(label, None)
            if result.settled:
                self._settled.add(label)
                self._not_before.pop(label, None)
            else:
                self._not_before[label] = time.monotonic() + RETRY_INTERVAL_S
            if self._pending:
                await asyncio.sleep(LOOKUP_PAUSE_S)
