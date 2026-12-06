"""System test: a hung worker is removed by the container id that was seen hung.

A worker whose heartbeat stands still is noted in step 3.5 of a reconcile
cycle and removed in step 6, after the sync, so that its stop never delays a
Recorder's start.  Between the two the sync may already have put a successor
in its place, under the same name, when the worker's config has drifted in
the same cycle.  Step 6 has to remove the container it saw, not whatever
answers to the name by then.  Only a real Podman tells the two apart.

The worker is a stand-in: the Recorder image with its mock source, labelled
``io.silvasonic.service=birdnet``, which is what makes the reconciler treat
it as a worker.  The real worker images load their models at start, and what
a worker does inside is of no interest here.  The heartbeat is written to
Redis by the test: an unchanged timestamp is a hung worker, a new one a
worker that lives.  The stand-in's own heartbeats go to another key.

Skip conditions:
- Podman socket not available
- Recorder image not built
"""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
from collections.abc import AsyncGenerator, Mapping, Sequence

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import RestartPolicy, Tier2ServiceSpec
from silvasonic.controller.podman_client import SilvasonicPodmanClient
from silvasonic.controller.reconciler import MicrophoneStateEvaluator, ReconciliationLoop
from silvasonic.controller.start_backoff import StartBackoff
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.core.heartbeat import HeartbeatPayload
from silvasonic.core.redis import get_redis_connection
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from ._system_helpers import PODMAN_CLI_TIMEOUT_S
from .conftest import (
    PODMAN_SOCKET,
    RECORDER_IMAGE,
    SOCKET_AVAILABLE,
    TEST_RUN_ID,
    require_recorder_image,
)

pytestmark = [
    pytest.mark.system,
    pytest.mark.skipif(
        not SOCKET_AVAILABLE,
        reason=f"Podman socket not found at {PODMAN_SOCKET}",
    ),
]

#: An owner of this test's own: the loop stops every container of its owner
#: that it does not want.
OWNER = f"controller-test-hung-{TEST_RUN_ID}"
#: A name of the worker registry: the reconciler removes such a container
#: after the sync, and the start backoff may hold its next start.
WORKER_SERVICE = "birdnet"
WORKER_NAME = f"silvasonic-birdnet-hung-{TEST_RUN_ID}"
#: The ``io.silvasonic.device_id`` label, and so the heartbeat's key.
HEARTBEAT_ID = f"birdnet-hung-{TEST_RUN_ID}"
#: A heartbeat unchanged for this long is stale (45 s on a station).
STALE_S = 2.0
#: The wait before the start after the first short run (10 s on a station).
HOLD_S = 3.0


def _worker_spec(network: str, redis_url: str, generation: int) -> Tier2ServiceSpec:
    """The stand-in worker; another ``generation`` is another config hash."""
    spec = Tier2ServiceSpec(
        image=RECORDER_IMAGE,
        name=WORKER_NAME,
        network=network,
        environment={
            "SILVASONIC_RECORDER_DEVICE": "hw:0,0",
            "SILVASONIC_RECORDER_MOCK_SOURCE": "true",
            "SILVASONIC_REDIS_URL": redis_url,
            # Not HEARTBEAT_ID: the stand-in's own heartbeats go to another key
            "SILVASONIC_INSTANCE_ID": f"standin-{TEST_RUN_ID}",
            "SILVASONIC_TEST_GENERATION": str(generation),
        },
        labels={
            "io.silvasonic.tier": "2",
            "io.silvasonic.owner": OWNER,
            "io.silvasonic.service": WORKER_SERVICE,
            "io.silvasonic.device_id": HEARTBEAT_ID,
        },
        mounts=[],
        devices=[],
        privileged=False,
        # As a worker: only the reconciler starts it again
        restart_policy=RestartPolicy(name="no", max_retry_count=0),
        memory_limit="128m",
        cpu_limit=1.0,
        oom_score_adj=500,
    )
    spec.labels["io.silvasonic.config_hash"] = spec.config_hash
    return spec


class _NoRecorders(MicrophoneStateEvaluator):
    """No microphone: the cycle is about the worker alone."""

    async def evaluate(self, session: AsyncSession) -> list[Tier2ServiceSpec]:
        return []


class _OneWorker(SystemWorkerEvaluator):
    """The worker the test wants running, as the modules table would say."""

    def __init__(self, spec: Tier2ServiceSpec) -> None:
        self.spec = spec

    async def evaluate(self, session: AsyncSession) -> list[Tier2ServiceSpec]:
        return [self.spec]


@contextlib.asynccontextmanager
async def _no_session() -> AsyncGenerator[None]:
    """Stands in for ``get_session``: neither evaluator here reads the database."""
    yield None


async def _publish_heartbeat(redis_url: str, timestamp: float) -> None:
    """Write the worker's heartbeat as its service would."""
    payload = HeartbeatPayload(
        service=WORKER_SERVICE,
        instance_id=HEARTBEAT_ID,
        timestamp=timestamp,
        health={"status": "ok", "live": True},
        activity="idle",
        meta={},
    )
    redis = await get_redis_connection(redis_url)
    assert redis is not None, "the test's Redis does not answer"
    try:
        await redis.set(f"silvasonic:status:{HEARTBEAT_ID}", payload.model_dump_json())
    finally:
        await redis.aclose()


def _containers_of_this_test() -> list[str]:
    """Ids of every container of this test's owner, running or not."""
    listed = subprocess.run(
        [
            "podman",
            "ps",
            "--all",
            "--no-trunc",
            "--filter",
            f"label=io.silvasonic.owner={OWNER}",
            "--format",
            "{{.ID}}",
        ],
        capture_output=True,
        text=True,
        timeout=PODMAN_CLI_TIMEOUT_S,
    )
    assert listed.returncode == 0, listed.stderr
    return listed.stdout.split()


def _events(logs: Sequence[Mapping[str, object]]) -> list[object]:
    return [entry["event"] for entry in logs]


@pytest.mark.timeout(120)
class TestHungWorkerRemovedById:
    """Steps 3.5, 5 and 6 of a reconcile cycle on a worker whose heartbeat stands still."""

    async def test_the_successor_of_a_hung_worker_stays(
        self,
        system_network: str,
        system_redis: tuple[str, int, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A hung worker with a drifted config, then one without.

        With a drifted config:

        1. The worker runs and its heartbeat is read once.
        2. The heartbeat stands still past the stale timeout while the
           desired config changes.  One cycle: the sync replaces the worker
           by name for the drift, then step 6 removes the id that was seen
           hung, which is gone already.  The successor runs, alone under the
           name.
        3. The successor publishes; the next cycle leaves it alone.  The
           replacement was no short run and no start is held: a new config
           hash starts the count afresh.

        Without a drift, the counter-test:

        4. The successor's heartbeat stands still.  One cycle removes it by
           its id, after the sync: the worker is gone.
        5. That run was short, so the next start is held; no cycle starts
           the worker before the hold is over.
        6. After the hold it runs again as a new container.

        Removing by name instead of by id would take the healthy successor
        in step 2: a restart and a short run that nothing in the worker
        caused.
        """
        require_recorder_image()

        redis_host_url = f"redis://{system_redis[0]}:{system_redis[1]}/0"
        redis_container_url = f"redis://{system_redis[2]}:6379/0"
        first_config = _worker_spec(system_network, redis_container_url, generation=1)
        drifted_config = _worker_spec(system_network, redis_container_url, generation=2)
        assert first_config.config_hash != drifted_config.config_hash

        monkeypatch.setattr("silvasonic.controller.reconciler.get_session", _no_session)

        client = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
        client.connect()
        try:
            mgr = ContainerManager(client, owner_profile=OWNER)
            workers = _OneWorker(first_config)
            loop = ReconciliationLoop(
                mgr,
                hardware_evaluator=_NoRecorders(),
                sys_evaluator=workers,
                interval=1.0,
                redis_url=redis_host_url,
                stale_timeout_s=STALE_S,
                start_backoff=StartBackoff(first_delay_s=HOLD_S),
            )

            def worker_id() -> object:
                info = mgr.get(WORKER_NAME)
                assert info is not None, "the worker is gone"
                assert info.get("status") == "running", f"the worker is {info.get('status')}"
                return info["id"]

            # 1. The worker runs, and its heartbeat is read once
            await loop._reconcile_once()
            first_id = worker_id()
            await _publish_heartbeat(redis_host_url, timestamp=1.0)
            await loop._reconcile_once()
            assert worker_id() == first_id

            # 2. Hung, and its config drifts: replaced by name, removed by id
            workers.spec = drifted_config
            await asyncio.sleep(STALE_S + 0.5)
            with capture_logs() as logs:
                await loop._reconcile_once()
            second_id = worker_id()
            assert second_id != first_id, "the drifted worker was not replaced"
            assert _containers_of_this_test() == [second_id]
            assert "container_manager.restarting_config_drift" in _events(logs)
            removed = [e for e in logs if e["event"] == "reconciler.worker_removed"]
            assert [(e["container"], e["container_id"]) for e in removed] == [
                (WORKER_NAME, first_id)
            ]

            # 3. The successor lives: left alone, no short run, nothing held
            await _publish_heartbeat(redis_host_url, timestamp=2.0)
            with capture_logs() as logs:
                await loop._reconcile_once()
            assert worker_id() == second_id
            assert not {
                "reconciler.start_held",
                "reconciler.short_run",
                "reconciler.worker_removed",
                "container_manager.starting_missing",
            } & set(_events(logs))

            # 4. Hung without a drift: removed by its id, after the sync
            await asyncio.sleep(STALE_S + 0.5)
            with capture_logs() as logs:
                await loop._reconcile_once()
            removed = [e for e in logs if e["event"] == "reconciler.worker_removed"]
            assert [(e["container"], e["container_id"]) for e in removed] == [
                (WORKER_NAME, second_id)
            ]
            assert "container_manager.restarting_config_drift" not in _events(logs)
            assert _containers_of_this_test() == []

            # 5. A short run: its next start is held
            with capture_logs() as logs:
                await loop._reconcile_once()
            held = [e for e in logs if e["event"] == "reconciler.start_held"]
            assert [(e["container"], e["short_runs"], e["retry_in_s"]) for e in held] == [
                (WORKER_NAME, 1, HOLD_S)
            ]
            await loop._reconcile_once()
            assert _containers_of_this_test() == [], "the worker was started while held"

            # 6. After the hold: a new container
            await asyncio.sleep(HOLD_S + 0.2)
            await loop._reconcile_once()
            third_id = worker_id()
            assert third_id not in (first_id, second_id)
            assert _containers_of_this_test() == [third_id]
        finally:
            for container_id in _containers_of_this_test():
                with contextlib.suppress(Exception):
                    client.containers.get(container_id).remove(force=True)
            client.close()
