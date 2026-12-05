"""System lifecycle tests for Singleton Tier-2 Workers (BirdNET, bats).

Tests the Controller's ability to start and stop background worker containers
like BirdNET based on the `enabled` state in the `modules` database table,
using a real Podman socket and testcontainers PostgreSQL.

Skip conditions:
- Podman socket not available → all tests skipped
- A worker's image not built → its test skipped
"""

from __future__ import annotations

import contextlib
import subprocess
from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import patch

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.podman_client import SilvasonicPodmanClient
from silvasonic.controller.reconciler import MicrophoneStateEvaluator, ReconciliationLoop
from silvasonic.controller.seeder import ConfigSeeder
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.controller.worker_registry import SYSTEM_WORKERS
from silvasonic.core.database.models.system import Module
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .conftest import (
    PODMAN_SOCKET,
    SOCKET_AVAILABLE,
    TEST_RUN_ID,
    seed_test_defaults,
)

pytestmark = [
    pytest.mark.system,
]


def require_image(image: str) -> None:
    """Skip the test if the worker's image is not built."""
    result = subprocess.run(
        ["podman", "image", "exists", image],
        capture_output=True,
    )
    if result.returncode != 0:
        pytest.skip(f"{image} not built (run 'just build' first)")


class MockMicrophoneStateEvaluator(MicrophoneStateEvaluator):
    """Mock Hardware evaluator to isolate testing to the SystemWorkerEvaluator."""

    async def evaluate(self, session: AsyncSession) -> list[Tier2ServiceSpec]:
        return []


@pytest.mark.skipif(
    not SOCKET_AVAILABLE,
    reason=f"Podman socket not found at {PODMAN_SOCKET}",
)
class TestSingletonWorkerLifecycle:
    """Verify Controller can start/stop background worker containers via DB state."""

    @pytest.mark.parametrize("worker_name", ["birdnet", "bats"])
    async def test_reconcile_starts_and_stops_worker(
        self,
        worker_name: str,
        tmp_path: Path,
        system_network: str,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Integration from DB to Podman for Tier 2 Background Worker."""
        worker = next(w for w in SYSTEM_WORKERS if w.name == worker_name)
        require_image(worker.image)

        # Isolate singleton worker name for parallel execution
        isolated_worker_name = f"{worker_name}-{TEST_RUN_ID}"
        container_name = f"silvasonic-{isolated_worker_name}"

        # BackgroundWorker is a frozen dataclass, so we must replace the instance in the list.
        import dataclasses

        monkeypatch.setattr(
            "silvasonic.controller.worker_evaluator.SYSTEM_WORKERS",
            [dataclasses.replace(worker, name=isolated_worker_name)],
        )

        # Phase 1: Setup test environment
        monkeypatch.setenv("SILVASONIC_NETWORK", system_network)

        # The worker mounts <workspace>/database and <workspace>/recorder. On a
        # station the Controller sees the same database directory at its own
        # SILVASONIC_DB_PATH; here the Controller runs on the host, so both
        # name one directory (ADR-0037).
        workspace = tmp_path / "workspace"
        for sub in ("database", "recorder"):
            (workspace / sub).mkdir(parents=True)
            (workspace / sub).chmod(0o777)
        monkeypatch.setenv("SILVASONIC_WORKSPACE_PATH", str(workspace))
        monkeypatch.setenv("SILVASONIC_DB_PATH", str(workspace / "database" / "silvasonic.db"))

        # Seed defaults to prepare required configs
        defaults_path = seed_test_defaults(tmp_path)
        async with session_factory() as session:
            await ConfigSeeder(defaults_path=defaults_path).seed(session)
            await session.commit()

        # Connect Podman Client
        client = SilvasonicPodmanClient(
            socket_path=PODMAN_SOCKET,
            max_retries=2,
            retry_delay=0.5,
        )
        client.connect()

        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")

            # Instantiate ReconciliationLoop with real SystemWorkerEvaluator, mock HW evaluator
            sys_evaluator = SystemWorkerEvaluator()
            hw_evaluator = MockMicrophoneStateEvaluator()

            loop = ReconciliationLoop(
                mgr,
                hardware_evaluator=hw_evaluator,
                sys_evaluator=sys_evaluator,
                interval=1.0,
            )

            # Phase 2: Start the worker via DB state
            # Insert its module row with enabled=True
            async with session_factory() as session:
                session.add(Module(id=isolated_worker_name, enabled=True))
                await session.commit()

            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def mock_get_session() -> AsyncGenerator[AsyncSession]:
                async with session_factory() as s:
                    yield s

            with patch(
                "silvasonic.controller.reconciler.get_session", side_effect=mock_get_session
            ):
                # Run loop
                await loop._reconcile_once()

            # Assert: the worker container should now be running
            running_info = mgr.get(container_name)

            assert running_info is not None, (
                f"Container '{container_name}' should be started by sync_state"
            )
            assert running_info.get("status") == "running", (
                f"Container '{container_name}' must be running"
            )

            # Check that it has the correct network and labels
            labels = running_info.get("labels", {})
            assert isinstance(labels, dict)
            assert labels.get("io.silvasonic.tier") == "2"
            assert labels.get("io.silvasonic.service") == isolated_worker_name

            # Phase 3: Stop the worker via DB state
            # Switch the module row to enabled=False
            async with session_factory() as session:
                module = await session.get(Module, isolated_worker_name)
                assert module is not None
                module.enabled = False
                await session.commit()

            # Execute another reconciliation cycle
            with patch(
                "silvasonic.controller.reconciler.get_session", side_effect=mock_get_session
            ):
                await loop._reconcile_once()

            # Assert: the worker container should be stopped and removed
            # Podman can be slow to update the API state after a force remove
            import time

            stopped_info = None
            for _ in range(10):
                stopped_info = mgr.get(container_name)
                if stopped_info is None:
                    break
                time.sleep(0.5)

            assert stopped_info is None, (
                f"Container '{container_name}' should have been removed by sync_state"
            )

        finally:
            # Cleanup safeguard if test fails midway
            with contextlib.suppress(Exception):
                client.containers.get(container_name).remove(force=True)
            client.close()
