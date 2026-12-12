"""The reconciler holds back a worker that keeps ending soon after its start.

``StartBackoff`` itself is ``test_start_backoff.py``; these tests cover how
``_reconcile_once`` applies it: a held spec does not reach ``sync_state``, a
running container is never stopped for it, a Recorder is never held, a
container removed for a lapsed watchdog counts as a short run, switching a
module off and on clears its hold, and a fault of the backoff step starts
everything instead of nothing (fail open).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.reconciler import MicrophoneStateEvaluator, ReconciliationLoop
from silvasonic.controller.start_backoff import StartBackoff
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.core.health import HealthMonitor
from structlog.testing import capture_logs


def _spec(name: str, service: str) -> Tier2ServiceSpec:
    return Tier2ServiceSpec(
        image=f"localhost/silvasonic_{service}:latest",
        name=name,
        network="silvasonic-net",
        labels={
            "io.silvasonic.owner": "controller",
            "io.silvasonic.service": service,
            "io.silvasonic.device_id": name,
        },
        memory_limit="512m",
        cpu_limit=1.0,
        oom_score_adj=-999 if service == "recorder" else 500,
    )


WORKER = _spec("silvasonic-bats", "bats")
UNHELD_SERVICE = _spec("silvasonic-auxiliary", "auxiliary")


def _running(spec: Tier2ServiceSpec) -> dict[str, object]:
    labels = {**spec.labels, "io.silvasonic.config_hash": spec.config_hash}
    return {"name": spec.name, "status": "running", "labels": labels}


class _Evaluator(MicrophoneStateEvaluator, SystemWorkerEvaluator):
    """Desired specs without a database."""

    def __init__(self, specs: list[Tier2ServiceSpec]) -> None:
        """Hold the specs ``evaluate`` returns."""
        self.specs = specs
        self.failed_hardware_ids = frozenset()
        self.awaiting_workspace_ids = frozenset()

    async def evaluate(self, session: Any) -> list[Any]:
        return list(self.specs)


@contextmanager
def _no_database() -> Generator[None]:
    with patch("silvasonic.controller.reconciler.get_session") as session:
        session.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
        session.return_value.__aexit__ = AsyncMock()
        yield


def _loop(specs: list[Tier2ServiceSpec], mgr: Any, **kwargs: Any) -> ReconciliationLoop:
    return ReconciliationLoop(
        mgr,
        hardware_evaluator=_Evaluator([]),
        sys_evaluator=_Evaluator(specs),
        interval=1.0,
        **kwargs,
    )


def _desired(mgr: MagicMock) -> list[str]:
    """Names of the specs the last ``sync_state`` call received."""
    return [spec.name for spec in mgr.sync_state.call_args[0][0]]


@pytest.mark.unit
@pytest.mark.asyncio
class TestReconcilerBackoff:
    async def test_a_worker_gone_at_once_is_held_and_shown(self) -> None:
        """Started, gone in the next cycle: not started again, logged, in health."""
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        loop = _loop([WORKER], mgr)
        health = HealthMonitor()
        loop.set_health(health)

        with _no_database(), capture_logs() as logs:
            await loop._reconcile_once()
            assert _desired(mgr) == [WORKER.name]
            await loop._reconcile_once()
            assert _desired(mgr) == []
            await loop._reconcile_once()
            assert _desired(mgr) == []

        held = [entry for entry in logs if entry["event"] == "reconciler.start_held"]
        assert len(held) == 1, "logged once per step, not once per cycle"
        assert held[0]["container"] == WORKER.name
        assert held[0]["short_runs"] == 1
        assert held[0]["retry_in_s"] == 10.0
        component = health.get_status()["components"]["start_backoff"]
        assert component["healthy"] is False
        assert component["required"] is False
        assert "silvasonic-bats: 1 short runs, next start in 10 s" in component["details"]

    async def test_a_running_container_is_not_stopped_while_held(self) -> None:
        """An operator brings a held worker back: it stays, nothing is stopped."""
        mgr = ContainerManager(MagicMock())
        loop = _loop([WORKER], mgr)
        listings = [[], [], [_running(WORKER)]]

        with (
            _no_database(),
            patch.object(mgr, "list_managed", side_effect=listings),
            patch.object(mgr, "start") as start,
            patch.object(mgr, "stop_and_remove") as stop,
        ):
            await loop._reconcile_once()  # started
            await loop._reconcile_once()  # gone at once: held
            await loop._reconcile_once()  # running again

        assert start.call_count == 1
        stop.assert_not_called()

    async def test_a_non_worker_service_is_never_held(self) -> None:
        """A service outside HELD_SERVICES starts every cycle; its short runs are logged."""
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        loop = _loop([UNHELD_SERVICE, WORKER], mgr)

        with _no_database(), capture_logs() as logs:
            for _ in range(9):
                await loop._reconcile_once()
                assert UNHELD_SERVICE.name in _desired(mgr)

        short = [e["short_runs"] for e in logs if e["event"] == "reconciler.short_run"]
        assert short == [1, 2, 4, 8]
        assert not [
            e
            for e in logs
            if e["event"] == "reconciler.start_held" and e["container"] == UNHELD_SERVICE.name
        ]

    async def test_a_lapsed_watchdog_soon_after_the_start_is_a_short_run(self) -> None:
        """A worker removed for its heartbeat within two minutes of its start waits too.

        It is removed after the sync of the cycle that finds it, and held in
        the next one, where it is gone.
        """
        mgr = MagicMock()
        mgr.list_managed.side_effect = [[], [_running(WORKER)], []]
        # stale_timeout_s=0: a heartbeat that is not live removes it at once
        loop = _loop([WORKER], mgr, redis_url="redis://unused", stale_timeout_s=0.0)
        heartbeat = json.dumps({"timestamp": 1.0, "health": {"status": "error", "live": False}})
        redis = AsyncMock()
        redis.get = AsyncMock(return_value=heartbeat.encode())
        redis.aclose = AsyncMock()

        with (
            _no_database(),
            patch(
                "silvasonic.core.redis.get_redis_connection",
                new_callable=AsyncMock,
                return_value=redis,
            ),
            capture_logs() as logs,
        ):
            await loop._reconcile_once()
            assert _desired(mgr) == [WORKER.name]
            await loop._reconcile_once()
            names = [c[0] for c in mgr.mock_calls if c[0] in ("sync_state", "stop_and_remove")]
            assert names == ["sync_state", "sync_state", "stop_and_remove"], "after the sync"
            await loop._reconcile_once()

        mgr.stop_and_remove.assert_called_once_with(WORKER.name)
        assert _desired(mgr) == []
        assert [e["container"] for e in logs if e["event"] == "reconciler.start_held"] == [
            WORKER.name
        ]

    async def test_deadlocked_worker_missing_heartbeat_is_removed_held_then_recreated(
        self,
    ) -> None:
        """Missing Redis heartbeat removes worker in step 6, holds one cycle, then recreates it."""
        containers: dict[str, dict[str, object]] = {}
        next_id = 0

        class _FakeManager:
            def list_managed(self) -> list[dict[str, object]]:
                return list(containers.values())

            def get(self, name: str) -> dict[str, object] | None:
                return next((c for c in containers.values() if c["name"] == name), None)

            def sync_state(
                self, desired: list[Tier2ServiceSpec], actual: list[dict[str, object]]
            ) -> list[str]:
                nonlocal next_id
                actual_names = {str(c["name"]) for c in actual}
                for spec in desired:
                    if spec.name not in actual_names:
                        next_id += 1
                        cid = f"cid-{next_id}"
                        containers[cid] = {**_running(spec), "id": cid}
                return []

            def stop_and_remove(self, name_or_id: str, timeout: int = 10) -> bool:
                for key, c in list(containers.items()):
                    if name_or_id in (key, c["name"]):
                        del containers[key]
                        return True
                return False

        mgr = _FakeManager()
        loop = _loop(
            [WORKER],
            mgr,
            redis_url="redis://unused",
            stale_timeout_s=0.05,
            start_backoff=StartBackoff(first_delay_s=0.05),
        )
        redis_store: dict[str, bytes] = {}
        redis = AsyncMock()
        redis.get = AsyncMock(side_effect=lambda k: redis_store.get(k))
        redis.aclose = AsyncMock()

        with (
            _no_database(),
            patch(
                "silvasonic.core.redis.get_redis_connection",
                new_callable=AsyncMock,
                return_value=redis,
            ),
            capture_logs() as logs,
        ):
            # 1. Start worker
            await loop._reconcile_once()
            first = mgr.get(WORKER.name)
            assert first is not None
            first_id = first["id"]

            # 2. Live heartbeat keeps it running
            key = f"silvasonic:status:{WORKER.labels['io.silvasonic.device_id']}"
            redis_store[key] = json.dumps(
                {"timestamp": time.time(), "health": {"status": "ok", "live": True}}
            ).encode()
            await loop._reconcile_once()
            assert (mgr.get(WORKER.name) or {}).get("id") == first_id

            # 3. Missing heartbeat starts grace period only
            redis_store.clear()
            await loop._reconcile_once()
            assert (mgr.get(WORKER.name) or {}).get("id") == first_id

            # 4. Past stale_timeout_s: step 6 removes deadlocked worker
            await asyncio.sleep(0.08)
            await loop._reconcile_once()
            assert mgr.get(WORKER.name) is None

            # 5. Next cycle observes the short run and starts the hold
            await loop._reconcile_once()
            assert mgr.get(WORKER.name) is None

            # 6. Past first_delay_s: replacement container starts
            await asyncio.sleep(0.08)
            await loop._reconcile_once()
            replacement = mgr.get(WORKER.name)
            assert replacement is not None
            assert replacement["id"] != first_id

        events = [e["event"] for e in logs]
        assert "reconciler.worker_removed" in events
        assert "reconciler.start_held" in events

    async def test_a_hung_worker_whose_config_drifted_leaves_its_successor_running(
        self,
    ) -> None:
        """The sync replaces it by name; step 6 removes only the container seen hung."""
        old = {**_running(WORKER), "id": "id-hung"}
        old["labels"] = {**WORKER.labels, "io.silvasonic.config_hash": "an-old-config"}
        containers = {"id-hung": old}
        podman = MagicMock()
        podman.is_connected = True
        for listing in (podman.list_containers_or_raise, podman.list_managed_containers):
            listing.side_effect = lambda *_a, **_k: list(containers.values())
        mgr = ContainerManager(podman)
        removed: list[str] = []

        def start(spec: Tier2ServiceSpec) -> dict[str, object]:
            containers["id-new"] = {**_running(spec), "id": "id-new"}
            return containers["id-new"]

        def stop_and_remove(name_or_id: str, timeout: int = 10) -> bool:
            removed.append(name_or_id)
            for key, c in list(containers.items()):
                if name_or_id in (key, c["name"]):
                    del containers[key]
            return True

        loop = _loop([WORKER], mgr, redis_url="redis://unused", stale_timeout_s=0.0)
        heartbeat = json.dumps({"timestamp": 1.0, "health": {"status": "error", "live": False}})
        redis = AsyncMock()
        redis.get = AsyncMock(return_value=heartbeat.encode())
        redis.aclose = AsyncMock()

        with (
            _no_database(),
            patch(
                "silvasonic.core.redis.get_redis_connection",
                new_callable=AsyncMock,
                return_value=redis,
            ),
            patch.object(mgr, "start", side_effect=start),
            patch.object(mgr, "stop_and_remove", side_effect=stop_and_remove),
        ):
            await loop._reconcile_once()

        assert removed == [WORKER.name, "id-hung"], "drift by name, then step 6 by id"
        assert list(containers) == ["id-new"], "the successor runs"

    async def test_switching_a_module_off_and_on_clears_its_hold(self) -> None:
        """Off for one cycle, then on: the worker starts at once, from a count of zero."""
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        loop = _loop([WORKER], mgr)
        workers = loop._sys_evaluator
        assert isinstance(workers, _Evaluator)

        with _no_database():
            await loop._reconcile_once()  # started
            await loop._reconcile_once()  # gone at once: held
            assert _desired(mgr) == []
            workers.specs = []  # module switched off
            await loop._reconcile_once()
            workers.specs = [WORKER]  # and on again
            await loop._reconcile_once()

        assert _desired(mgr) == [WORKER.name]
        assert loop._backoff.short_runs() == {}


class _BrokenBackoff(StartBackoff):
    def admit(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("bug in the backoff")


@pytest.mark.unit
@pytest.mark.asyncio
class TestBackoffFailsOpen:
    async def test_a_backoff_that_raises_starts_everything(self) -> None:
        """All desired specs reach ``sync_state`` as without the backoff."""
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        loop = _loop([UNHELD_SERVICE, WORKER], mgr, start_backoff=_BrokenBackoff())
        health = HealthMonitor()
        loop.set_health(health)

        with _no_database(), capture_logs() as logs:
            await loop._reconcile_once()

        assert _desired(mgr) == [UNHELD_SERVICE.name, WORKER.name]
        failed = [e for e in logs if e["event"] == "reconciler.start_backoff_failed"]
        assert len(failed) == 1
        assert failed[0]["log_level"] == "error"
        component = health.get_status()["components"]["start_backoff"]
        assert component["healthy"] is False
        assert "RuntimeError: bug in the backoff" in component["details"]

    async def test_a_report_that_raises_starts_everything(self) -> None:
        """The logging and the health report of the step are covered too."""
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        loop = _loop([UNHELD_SERVICE, WORKER], mgr)
        loop.set_health(HealthMonitor())

        with (
            _no_database(),
            patch.object(loop, "_report_backoff", side_effect=ValueError("bad field")),
        ):
            await loop._reconcile_once()
            assert _desired(mgr) == [UNHELD_SERVICE.name, WORKER.name]
            await loop._reconcile_once()  # the worker is gone at once: held, but raises
            assert _desired(mgr) == [UNHELD_SERVICE.name, WORKER.name]

    async def test_a_backoff_that_keeps_raising_fails_no_cycle(self) -> None:
        """Not ``reconciler.cycle_failed``, and logged at 1, 2, 4 … faults in a row."""
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        loop = _loop([UNHELD_SERVICE, WORKER], mgr, start_backoff=_BrokenBackoff())
        health = HealthMonitor()
        loop.set_health(health)

        with _no_database(), capture_logs() as logs:
            for _ in range(5):
                await loop._run_cycle_once()

        assert not [e for e in logs if e["event"] == "reconciler.cycle_failed"]
        assert loop._failed_cycles == 0
        assert health.get_status()["components"]["reconciler"]["healthy"] is True
        failed = [e["failures"] for e in logs if e["event"] == "reconciler.start_backoff_failed"]
        assert failed == [1, 2, 4]
        assert mgr.sync_state.call_count == 5


@pytest.mark.unit
@pytest.mark.asyncio
class TestDeferredStarts:
    async def test_a_start_that_could_not_be_tried_is_no_short_run(self) -> None:
        """L1: Podman stalls every cycle; the worker is let through every time."""
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        mgr.sync_state.return_value = {WORKER.name}
        loop = _loop([WORKER], mgr)

        with _no_database(), capture_logs() as logs:
            for _ in range(4):
                await loop._reconcile_once()
                assert _desired(mgr) == [WORKER.name]

        assert [
            e for e in logs if e["event"] in ("reconciler.start_held", "reconciler.short_run")
        ] == []
        assert loop._backoff.short_runs() == {}

    async def test_the_count_goes_on_once_the_start_works(self) -> None:
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        mgr.sync_state.side_effect = [{WORKER.name}, set(), set()]
        loop = _loop([WORKER], mgr)

        with _no_database():
            await loop._reconcile_once()  # deferred
            await loop._reconcile_once()  # let through again, started
            await loop._reconcile_once()  # gone at once: a short run, held

        assert loop._backoff.short_runs() == {WORKER.name: 1}
        assert _desired(mgr) == []
