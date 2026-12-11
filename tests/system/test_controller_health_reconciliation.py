"""System tests for Controller Health Reconciliation (Issue 006).

Validates that the Controller's ReconciliationLoop actively monitors Tier 2
worker container heartbeat freshness via Redis and intervenes when a worker
deadlocks (remains ``running`` but stops publishing heartbeats). Native
Recorders are monitored via status files and restarted by systemd, never by
the Controller (ADR-0042 / ADR-0051).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from unittest.mock import AsyncMock, Mock, patch

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import RestartPolicy, Tier2ServiceSpec
from silvasonic.controller.podman_client import SilvasonicPodmanClient
from silvasonic.controller.reconciler import ReconciliationLoop
from silvasonic.controller.start_backoff import StartBackoff
from silvasonic.core.heartbeat import HeartbeatPayload
from silvasonic.core.redis import get_redis_connection

from ._system_helpers import REDIS_IMAGE
from .conftest import (
    PODMAN_SOCKET,
    SOCKET_AVAILABLE,
    TEST_RUN_ID,
)

pytestmark = [
    pytest.mark.system,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not SOCKET_AVAILABLE,
        reason=f"Podman socket not found at {PODMAN_SOCKET}",
    ),
]


@pytest.mark.timeout(90)
class TestControllerHealthReconciliation:
    """Verify Controller gracefully neutralizes zombie/deadlocked Tier 2 worker containers."""

    @patch("silvasonic.controller.reconciler.get_session")
    async def test_heartbeat_timeout_triggers_adoption(
        self,
        mock_get_session: Mock,
        system_network: str,
        system_redis: tuple[str, int, str],
        system_db: tuple[str, str],
    ) -> None:
        """Controller explicitly stops worker containers with stale/missing heartbeats.

        1. Start a Tier 2 worker container and seed its initial heartbeat in Redis.
        2. Clear its heartbeat in Redis (simulating a deadlocked worker).
        3. Trigger reconciliation: the worker is kept during the grace window.
        4. Once missing longer than ``stale_timeout_s``, the Reconciler removes
           the deadlocked container and a follow-up cycle starts a replacement.
        """
        instance_id = f"zombie-worker-{TEST_RUN_ID}"
        container_name = f"silvasonic-birdnet-zombie-{TEST_RUN_ID}"

        mock_get_session.return_value.__aenter__ = AsyncMock(return_value=Mock())
        mock_get_session.return_value.__aexit__ = AsyncMock(return_value=None)

        redis_host_url = f"redis://{system_redis[0]}:{system_redis[1]}/0"
        redis_container_url = f"redis://{system_redis[2]}:6379/0"

        spec = Tier2ServiceSpec(
            image=REDIS_IMAGE,
            name=container_name,
            network=system_network,
            environment={
                "SILVASONIC_REDIS_URL": redis_container_url,
                "SILVASONIC_INSTANCE_ID": instance_id,
            },
            labels={
                "io.silvasonic.tier": "2",
                "io.silvasonic.owner": f"controller-test-{TEST_RUN_ID}",
                "io.silvasonic.service": "birdnet",
                "io.silvasonic.device_id": instance_id,
            },
            mounts=[],
            devices=[],
            privileged=False,
            restart_policy=RestartPolicy(name="no", max_retry_count=0),
            memory_limit="128m",
            cpu_limit=0.5,
            oom_score_adj=500,
        )
        spec.labels["io.silvasonic.config_hash"] = spec.config_hash

        client = SilvasonicPodmanClient(
            socket_path=PODMAN_SOCKET,
            max_retries=2,
            retry_delay=0.5,
        )
        client.connect()

        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")
            reconciler = ReconciliationLoop(
                mgr,
                interval=1.0,
                redis_url=redis_host_url,
                stale_timeout_s=3.0,
                start_backoff=StartBackoff(first_delay_s=0.1),
            )

            mock_hw_evaluator = Mock()
            mock_hw_evaluator.evaluate = AsyncMock(return_value=[])
            mock_hw_evaluator.failed_hardware_ids = frozenset()
            mock_hw_evaluator.awaiting_workspace_ids = frozenset()
            reconciler._evaluator = mock_hw_evaluator

            mock_sys_evaluator = Mock()
            mock_sys_evaluator.evaluate = AsyncMock(return_value=[spec])
            reconciler._sys_evaluator = mock_sys_evaluator

            # Initial sync: starts the worker container
            await reconciler._reconcile_once()
            running = mgr.get(container_name)
            assert running is not None, "Reconciler failed to start the worker container"
            original_cid = running["id"]

            # Seed one live heartbeat so the reconciler sees the worker healthy first
            redis = await get_redis_connection(redis_host_url)
            assert redis is not None
            key = f"silvasonic:status:{instance_id}"
            payload = HeartbeatPayload(
                service="birdnet",
                instance_id=instance_id,
                timestamp=time.time(),
                health={"status": "ok", "live": True},
                activity="idle",
                meta={},
            )
            await redis.set(key, payload.model_dump_json())
            await reconciler._reconcile_once()
            assert (mgr.get(container_name) or {}).get("id") == original_cid

            # Delete the heartbeat key to simulate a deadlocked worker
            await redis.delete(key)
            await redis.aclose()

            # Missing heartbeat starts the grace period only
            await reconciler._reconcile_once()
            kept = mgr.get(container_name)
            assert kept is not None and kept["id"] == original_cid, (
                "Reconciler killed the worker on the first missing heartbeat"
            )

            # Past stale_timeout_s: reconciler removes the deadlocked worker in step 6
            await asyncio.sleep(3.5)
            await reconciler._reconcile_once()
            assert mgr.get(container_name) is None, "Reconciler did not remove deadlocked worker"

            # First cycle after removal observes the short run and starts the 0.1 s hold
            await reconciler._reconcile_once()
            assert mgr.get(container_name) is None, (
                "Reconciler started replacement before short-run backoff hold elapsed"
            )

            # Once the short-run hold expires, the next cycle starts a fresh replacement
            await asyncio.sleep(0.2)
            await reconciler._reconcile_once()
            new_running = mgr.get(container_name)
            assert new_running is not None, "Reconciler did not recreate the worker container"
            assert new_running["id"] != original_cid

            mgr.stop(container_name)
            mgr.remove(container_name)
        finally:
            with contextlib.suppress(Exception):
                client.containers.get(container_name).remove(force=True)
            client.close()
