"""The species enrichment runs beside the analysis loop, never inside it.

Tests cover:
- Handing labels over returns at once, whatever the lookup does
- A lookup that hangs or fails holds up neither the queue's owner nor the
  next label
- Offline: the label stays queued, the pause doubles up to a maximum and a
  lookup that gets through resets it
- The queue is seeded from the ``species`` table; a failing seed is survived
- Shutdown: ``stop()`` and the end of the starting task both cancel the task
- The task looks up its own analyzer's species, as that analyzer names them

``enrichment_io`` fakes the task's two ways out: the seed read and
``enrich_if_needed``.  No database, no network.

Tests that record the task's pauses replace ``asyncio.sleep`` — for every
caller, the module is shared — so the helpers here keep the real one.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from silvasonic.core.enrichment import enrichment_task
from silvasonic.core.enrichment.enrichment_task import EnrichmentTask
from silvasonic.core.enrichment.wiki_enricher import WikiEnrichmentResult, WikiUnreachableError
from silvasonic.core.schemas.species import species_id

ANALYZER = "birdnet"
BLACKBIRD = "Turdus merula_Eurasian Blackbird"
ROBIN = "Erithacus rubecula_European Robin"

_real_sleep = asyncio.sleep


async def _settle(turns: int = 20) -> None:
    """Let the background task run until it waits again."""
    for _ in range(turns):
        await _real_sleep(0)


async def _until(condition: Any) -> None:
    while not condition():
        await _real_sleep(0.005)


def _species_id_of(label: str) -> str:
    """The species id of a label ``"<scientific name>_<common name>"``."""
    return species_id(label.split("_")[0])


@pytest.fixture(autouse=True)
def enrichment_io() -> Iterator[SimpleNamespace]:
    """The task reaches neither database nor network.

    ``seed`` (the read of the ``species`` table) finds nothing, ``lookup``
    (``enrich_if_needed``) settles every label at once.  A test changes
    ``side_effect`` / ``return_value`` to script them.  The pause between two
    lookups is zero here; ``TestPauseBetweenLookups`` sets its own.
    """
    with (
        patch.object(enrichment_task, "LOOKUP_PAUSE_S", 0.0),
        patch(
            "silvasonic.core.enrichment.enrichment_task.labels_to_enrich",
            new=AsyncMock(return_value=[]),
        ) as seed,
        patch(
            "silvasonic.core.enrichment.enrichment_task.enrich_if_needed",
            new=AsyncMock(return_value=WikiEnrichmentResult(settled=True)),
        ) as lookup,
    ):
        yield SimpleNamespace(seed=seed, lookup=lookup)


@pytest.fixture
async def task(tmp_path: Path) -> AsyncIterator[EnrichmentTask]:
    enrichment = EnrichmentTask(tmp_path, ANALYZER, _species_id_of)
    yield enrichment
    await enrichment.stop()


class _Pauses:
    """Stands in for ``asyncio.sleep`` in the task: records the pause, yields once."""

    def __init__(self) -> None:
        """Start with no pause recorded."""
        self.seconds: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.seconds.append(seconds)
        await _real_sleep(0)


@pytest.mark.unit
@pytest.mark.asyncio
class TestQueue:
    """Labels are handed over without waiting and looked up one at a time."""

    async def test_enqueue_needs_no_running_task_and_no_lookup(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        task.enqueue({ROBIN, BLACKBIRD})
        task.enqueue([BLACKBIRD])  # already queued

        assert task.pending == (ROBIN, BLACKBIRD)  # sorted, once each
        assert not task.running
        enrichment_io.lookup.assert_not_awaited()

    async def test_queued_labels_are_looked_up_in_the_workspace(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace, tmp_path: Path
    ) -> None:
        task.start()
        task.enqueue({BLACKBIRD, ROBIN})
        await _settle()

        assert [call.args for call in enrichment_io.lookup.await_args_list] == [
            (ROBIN, tmp_path),
            (BLACKBIRD, tmp_path),
        ]
        assert task.pending == ()

    async def test_settled_species_is_not_queued_again(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        task.start()
        task.enqueue({BLACKBIRD})
        await _settle()
        task.enqueue({BLACKBIRD})
        await _settle()

        assert enrichment_io.lookup.await_count == 1
        assert task.pending == ()

    async def test_incomplete_species_waits_for_the_retry_interval(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        """No article or no picture yet: detected again at once, asked again hours later."""
        enrichment_io.lookup.return_value = WikiEnrichmentResult(settled=False)
        task.start()
        task.enqueue({BLACKBIRD})
        await _settle()
        task.enqueue({BLACKBIRD})
        await _settle()

        assert enrichment_io.lookup.await_count == 1
        assert task.pending == ()

        task._not_before[BLACKBIRD] = 0.0  # the interval has passed
        task.enqueue({BLACKBIRD})
        await _settle()

        assert enrichment_io.lookup.await_count == 2

    async def test_queue_is_seeded_from_the_species_table(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        enrichment_io.seed.return_value = [BLACKBIRD]
        task.start()
        await _settle()

        enrichment_io.lookup.assert_awaited_once()
        assert enrichment_io.lookup.await_args.args[0] == BLACKBIRD

    async def test_seed_and_lookups_are_the_analyzers_own(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        """The task reads its analyzer's rows and hands on how that analyzer names them."""
        enrichment_io.seed.return_value = [BLACKBIRD]
        task.start()
        await _settle()

        enrichment_io.seed.assert_awaited_once_with(ANALYZER)
        assert enrichment_io.lookup.await_args.kwargs == {
            "analyzer": ANALYZER,
            "species_id_of": _species_id_of,
        }
        assert task._task is not None
        assert task._task.get_name() == "birdnet-species-enrichment"

    async def test_failing_seed_is_survived(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        enrichment_io.seed.side_effect = ConnectionError("database is locked")
        task.start()
        task.enqueue({BLACKBIRD})
        await _settle()

        assert task.running
        enrichment_io.lookup.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.asyncio
class TestHangingAndFailingLookups:
    """Whatever a lookup does, it stays inside the task."""

    async def test_hanging_lookup_does_not_hold_up_the_caller(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        never = asyncio.Event()

        async def hang(*_args: Any, **_kwargs: Any) -> WikiEnrichmentResult:
            await never.wait()
            return WikiEnrichmentResult()

        enrichment_io.lookup.side_effect = hang
        task.start()
        task.enqueue({BLACKBIRD})
        await _settle()

        # The lookup hangs; handing over the next labels still returns at once
        task.enqueue({ROBIN})
        assert task.pending == (BLACKBIRD, ROBIN)
        assert task.running

        await task.stop()
        assert not task.running

    async def test_lookup_over_its_time_limit_counts_as_unreachable(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        async def hang(*_args: Any, **_kwargs: Any) -> WikiEnrichmentResult:
            await asyncio.Event().wait()
            return WikiEnrichmentResult()

        enrichment_io.lookup.side_effect = hang
        pauses = _Pauses()
        with (
            patch.object(enrichment_task, "LOOKUP_TIMEOUT_S", 0.01),
            patch("silvasonic.core.enrichment.enrichment_task.asyncio.sleep", new=pauses),
        ):
            task.start()
            task.enqueue({BLACKBIRD})
            await asyncio.wait_for(_until(lambda: bool(pauses.seconds)), timeout=5)

        assert pauses.seconds[0] == enrichment_task.BACKOFF_START_S
        assert task.pending == (BLACKBIRD,)

    async def test_failed_lookup_is_logged_and_the_next_label_follows(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        enrichment_io.lookup.side_effect = [
            RuntimeError("unexpected"),
            WikiEnrichmentResult(settled=True),
        ]
        pauses = _Pauses()
        with patch("silvasonic.core.enrichment.enrichment_task.asyncio.sleep", new=pauses):
            task.start()
            task.enqueue({BLACKBIRD, ROBIN})
            await _settle()

        assert enrichment_io.lookup.await_count == 2
        assert pauses.seconds == [enrichment_task.FAILURE_PAUSE_S]
        assert task.pending == ()
        assert task.running

    async def test_failed_lookup_is_retried_on_next_enqueue_in_event_driven_mode(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        """Event-driven single-analyzer mode preserves E-5 immediate retry on next detection."""
        enrichment_io.lookup.side_effect = [
            RuntimeError("unexpected"),
            WikiEnrichmentResult(settled=True),
        ]
        pauses = _Pauses()
        with patch("silvasonic.core.enrichment.enrichment_task.asyncio.sleep", new=pauses):
            task.start()
            task.enqueue({BLACKBIRD})
            await _settle()
            assert enrichment_io.lookup.await_count == 1

            task.enqueue({BLACKBIRD})
            await _settle()
            assert enrichment_io.lookup.await_count == 2

    async def test_dead_task_is_reported_and_still_takes_labels(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        """Even a defect that ends the task leaves its owner undisturbed."""

        class Defect(BaseException):
            """Not an ``Exception``: passes every handler in the task."""

        enrichment_io.lookup.side_effect = Defect("bug")
        with patch.object(enrichment_task, "log") as log:
            task.start()
            task.enqueue({BLACKBIRD})
            await _settle()

        assert not task.running
        log.error.assert_called_once()
        assert log.error.call_args.args == ("wiki_enrichment_task_ended",)
        assert "Defect" in log.error.call_args.kwargs["error"]

        task.enqueue({ROBIN})  # the analysis loop keeps handing over, unharmed
        assert task.pending == (BLACKBIRD, ROBIN)
        await task.stop()


@pytest.mark.unit
@pytest.mark.asyncio
class TestOffline:
    """Without internet the task waits ever longer and keeps its queue."""

    async def test_unreachable_wikipedia_backs_off_and_keeps_the_label(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        enrichment_io.lookup.side_effect = [
            WikiUnreachableError("ConnectError: no route"),
            WikiUnreachableError("ConnectError: no route"),
            WikiUnreachableError("ConnectError: no route"),
            WikiEnrichmentResult(settled=True),  # back online
            WikiUnreachableError("ConnectError: no route"),  # and off again
            WikiEnrichmentResult(settled=True),
        ]
        pauses = _Pauses()
        with patch("silvasonic.core.enrichment.enrichment_task.asyncio.sleep", new=pauses):
            task.start()
            task.enqueue({BLACKBIRD, ROBIN})
            await _settle(60)

        # A failed label goes to the end of the queue: Robin, Blackbird and
        # Robin fail, Blackbird gets through (followed by the pause between two
        # lookups, Robin still queued), and the backoff starts over for Robin
        assert pauses.seconds == [60.0, 120.0, 240.0, enrichment_task.LOOKUP_PAUSE_S, 60.0]
        assert [call.args[0] for call in enrichment_io.lookup.await_args_list] == [
            ROBIN,
            BLACKBIRD,
            ROBIN,
            BLACKBIRD,
            ROBIN,
            ROBIN,
        ]
        assert task.pending == ()

    async def test_a_title_that_keeps_failing_does_not_hold_up_the_others(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        """A server error for one title must not stall every other label."""

        async def lookup(label: str, *_args: Any, **_kwargs: Any) -> WikiEnrichmentResult:
            if label == ROBIN:
                raise WikiUnreachableError("HTTP 503 from en.wikipedia.org")
            return WikiEnrichmentResult(settled=True)

        enrichment_io.lookup.side_effect = lookup
        pauses = _Pauses()
        with patch("silvasonic.core.enrichment.enrichment_task.asyncio.sleep", new=pauses):
            task.start()
            task.enqueue({BLACKBIRD, ROBIN})
            await _settle(20)
            await task.stop()

        looked_up = [call.args[0] for call in enrichment_io.lookup.await_args_list]
        assert looked_up[:2] == [ROBIN, BLACKBIRD]
        assert task.pending == (ROBIN,)

    async def test_pause_never_exceeds_the_maximum(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        enrichment_io.lookup.side_effect = WikiUnreachableError("offline")
        pauses = _Pauses()
        with patch("silvasonic.core.enrichment.enrichment_task.asyncio.sleep", new=pauses):
            task.start()
            task.enqueue({BLACKBIRD})
            await _settle(60)
            await task.stop()

        assert len(pauses.seconds) > 8
        assert max(pauses.seconds) == enrichment_task.BACKOFF_MAX_S
        assert task.pending == (BLACKBIRD,)


@pytest.mark.unit
@pytest.mark.asyncio
class TestShutdown:
    """The task never outlives what started it."""

    async def test_stop_cancels_a_waiting_task(self, task: EnrichmentTask) -> None:
        task.start()
        await _settle()
        background = task._task
        assert background is not None and not background.done()

        await task.stop()

        assert background.cancelled()
        await task.stop()  # a second stop is harmless

    async def test_start_twice_keeps_one_task(self, task: EnrichmentTask) -> None:
        task.start()
        first = task._task
        task.start()
        assert task._task is first

    async def test_task_ends_with_the_task_that_started_it(self, tmp_path: Path) -> None:
        """A cancelled worker loop takes its enrichment task with it."""
        enrichment = EnrichmentTask(tmp_path, ANALYZER, _species_id_of)

        async def worker_loop() -> None:
            enrichment.start()
            await asyncio.Event().wait()

        owner = asyncio.create_task(worker_loop())
        await _settle()
        background = enrichment._task
        assert background is not None and not background.done()

        owner.cancel()
        await asyncio.wait({owner})
        await asyncio.wait({background}, timeout=5)

        assert background.cancelled()


@pytest.mark.unit
@pytest.mark.asyncio
class TestPauseBetweenLookups:
    """A full queue does not reach Wikimedia as one burst."""

    async def test_task_pauses_between_two_lookups_while_more_are_queued(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        pauses = _Pauses()
        with (
            patch.object(enrichment_task, "LOOKUP_PAUSE_S", 1.5),
            patch("silvasonic.core.enrichment.enrichment_task.asyncio.sleep", new=pauses),
        ):
            task.start()
            task.enqueue({BLACKBIRD, ROBIN})
            await _settle()

        assert enrichment_io.lookup.await_count == 2
        assert pauses.seconds == [1.5]  # between the two, none after the last
        assert task.pending == ()

    async def test_single_lookup_is_not_followed_by_a_pause(
        self, task: EnrichmentTask, enrichment_io: SimpleNamespace
    ) -> None:
        pauses = _Pauses()
        with (
            patch.object(enrichment_task, "LOOKUP_PAUSE_S", 1.5),
            patch("silvasonic.core.enrichment.enrichment_task.asyncio.sleep", new=pauses),
        ):
            task.start()
            task.enqueue({BLACKBIRD})
            await _settle()

        assert enrichment_io.lookup.await_count == 1
        assert pauses.seconds == []


@pytest.mark.unit
class TestMultiAnalyzerPolling:
    """Single DB-polling task enriches multiple analyzers without cross-service imports."""

    async def test_seeds_and_enriches_multiple_analyzers_into_their_own_workspaces(
        self, tmp_path: Path, enrichment_io: SimpleNamespace
    ) -> None:
        birdnet_dir = tmp_path / "birdnet"
        bats_dir = tmp_path / "bats"
        pipistrelle = "Pipistrellus pipistrellus"

        async def seed_for(analyzer: str) -> list[str]:
            if analyzer == "birdnet":
                return [BLACKBIRD]
            if analyzer == "bats":
                return [pipistrelle]
            return []

        enrichment_io.seed.side_effect = seed_for
        multi = EnrichmentTask.for_analyzers(
            [("birdnet", birdnet_dir), ("bats", bats_dir)],
            poll_interval_s=60.0,
        )
        try:
            multi.start()
            await _settle(30)
        finally:
            await multi.stop()

        assert [(c.args, c.kwargs) for c in enrichment_io.lookup.await_args_list] == [
            ((BLACKBIRD, birdnet_dir), {"analyzer": "birdnet"}),
            ((pipistrelle, bats_dir), {"analyzer": "bats"}),
        ]
        assert multi.pending == ()
        assert multi.pending_items == ()

    def test_pending_stays_tuple_of_labels_and_pending_items_pairs_analyzers(
        self, tmp_path: Path
    ) -> None:
        """Keep ``pending`` as ``tuple[str, ...]`` and pair analyzers in ``pending_items``."""
        pipistrelle = "Pipistrellus pipistrellus"
        multi = EnrichmentTask.for_analyzers(
            [("birdnet", tmp_path / "birdnet"), ("bats", tmp_path / "bats")]
        )
        multi.enqueue({BLACKBIRD}, analyzer="birdnet")
        multi.enqueue({pipistrelle}, analyzer="bats")

        labels: tuple[str, ...] = multi.pending
        items: tuple[tuple[str, str], ...] = multi.pending_items
        assert labels == (BLACKBIRD, pipistrelle)
        assert items == (("birdnet", BLACKBIRD), ("bats", pipistrelle))

    async def test_periodic_polling_discovers_newly_detected_species(
        self, tmp_path: Path, enrichment_io: SimpleNamespace
    ) -> None:
        birdnet_dir = tmp_path / "birdnet"
        bats_dir = tmp_path / "bats"
        pipistrelle = "Pipistrellus pipistrellus"
        db_rows: dict[str, list[str]] = {"birdnet": [], "bats": []}

        async def seed_for(analyzer: str) -> list[str]:
            return list(db_rows[analyzer])

        enrichment_io.seed.side_effect = seed_for
        multi = EnrichmentTask(
            analyzers={"birdnet": birdnet_dir, "bats": bats_dir},
            poll_interval_s=0.02,
        )
        try:
            multi.start()
            await _settle(10)
            assert enrichment_io.lookup.await_count == 0

            # Workers later insert new species rows; the poller discovers both automatically.
            db_rows["birdnet"].append(BLACKBIRD)
            db_rows["bats"].append(pipistrelle)
            await asyncio.wait_for(
                _until(lambda: enrichment_io.lookup.await_count == 2),
                timeout=2.0,
            )

            # Already settled rows are not looked up again on later poll ticks.
            await _real_sleep(0.06)
            assert enrichment_io.lookup.await_count == 2
        finally:
            await multi.stop()

        assert [(c.args, c.kwargs) for c in enrichment_io.lookup.await_args_list] == [
            ((BLACKBIRD, birdnet_dir), {"analyzer": "birdnet"}),
            ((pipistrelle, bats_dir), {"analyzer": "bats"}),
        ]

    async def test_seed_failure_for_one_analyzer_does_not_block_the_other(
        self, tmp_path: Path, enrichment_io: SimpleNamespace
    ) -> None:
        birdnet_dir = tmp_path / "birdnet"
        bats_dir = tmp_path / "bats"
        pipistrelle = "Pipistrellus pipistrellus"

        async def seed_for(analyzer: str) -> list[str]:
            if analyzer == "birdnet":
                raise ConnectionError("transient read error")
            return [pipistrelle]

        enrichment_io.seed.side_effect = seed_for
        multi = EnrichmentTask.for_analyzers(
            [("birdnet", birdnet_dir), ("bats", bats_dir)],
            poll_interval_s=60.0,
        )
        try:
            multi.start()
            await _settle(30)
        finally:
            await multi.stop()

        enrichment_io.lookup.assert_awaited_once_with(pipistrelle, bats_dir, analyzer="bats")

    async def test_unexpected_failure_waits_for_retry_interval_across_polls(
        self, tmp_path: Path, enrichment_io: SimpleNamespace
    ) -> None:
        """A species whose lookup raises unexpectedly is not retried on every poll (L3)."""
        birdnet_dir = tmp_path / "birdnet"
        enrichment_io.seed.return_value = [BLACKBIRD]
        enrichment_io.lookup.side_effect = RuntimeError("unexpected failure")

        multi = EnrichmentTask.for_analyzers([("birdnet", birdnet_dir)], poll_interval_s=0.01)
        with patch.object(enrichment_task, "FAILURE_PAUSE_S", 0.0):
            try:
                multi.start()
                await asyncio.wait_for(
                    _until(lambda: enrichment_io.seed.await_count >= 5),
                    timeout=2.0,
                )
                assert enrichment_io.lookup.await_count == 1

                # Once the retry interval has elapsed, a later poll retries it.
                multi._not_before[("birdnet", BLACKBIRD)] = 0.0
                await asyncio.wait_for(
                    _until(lambda: enrichment_io.lookup.await_count >= 2),
                    timeout=2.0,
                )
            finally:
                await multi.stop()

    def test_invalid_constructor_arguments_raise_value_error(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="analyzer"):
            EnrichmentTask.for_analyzers([])
        with pytest.raises(ValueError, match="poll_interval_s"):
            EnrichmentTask.for_analyzers([("birdnet", tmp_path)], poll_interval_s=0.0)

    def test_enrichment_modules_import_zero_analyzer_service_packages(self) -> None:
        import os
        import subprocess
        import sys

        code = (
            "import sys\n"
            "import silvasonic.core.enrichment.enrichment_task\n"
            "import silvasonic.core.enrichment.wiki_enricher\n"
            "prefixes = ('silvasonic.birdnet', 'silvasonic.bats')\n"
            "bad = [m for m in sys.modules if m.startswith(prefixes)]\n"
            "print(sorted(bad))\n"
        )
        env = {**os.environ, "PYTHONPATH": str(Path.cwd() / "packages/core/src")}
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        assert proc.stdout.strip() == "[]"
