"""Integration test: the reconciler holds back a worker that ends at once, against real Podman.

A throwaway container exits with 137 right after each start, as a worker the
OOM killer stops while it loads its model.  It has the workers' production
restart policy (``WORKER_RESTART_POLICY``, ``no``).  The reconciler runs its
real cycle with real Podman listings, and ``StartBackoff`` has shortened
steps (1 s, 2 s) so the test waits about four seconds, not 30.  It checks
the growing gaps between the starts, that Podman never restarts the
container itself (``RestartCount`` stays 0), and that the exit code reaches
the log.

Skipped when no Podman socket is reachable or no small image with ``sh`` is
already in the local store.  Nothing is pulled or built, and no
``localhost/silvasonic_*`` image is used.  The container is named
``silvasonic-backoff-test-<random>``, has its own owner label, and is
removed in ``finally``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import WORKER_RESTART_POLICY, Tier2ServiceSpec
from silvasonic.controller.podman_client import SilvasonicPodmanClient
from silvasonic.controller.reconciler import MicrophoneStateEvaluator, ReconciliationLoop
from silvasonic.controller.start_backoff import StartBackoff
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from structlog.testing import capture_logs

_CANDIDATE_IMAGES = (
    "docker.io/library/redis:8-alpine",
    "docker.io/library/python:3.14-slim-trixie",
    "docker.io/library/python:3.14-slim-bookworm",
)


def _socket_path() -> Path:
    configured = os.environ.get("SILVASONIC_CONTAINER_SOCKET")
    if configured:
        return Path(configured)
    return Path(f"/run/user/{os.getuid()}/podman/podman.sock")


@pytest.fixture
def podman() -> Iterator[SilvasonicPodmanClient]:
    """The Controller's own client on the local socket, or skip."""
    path = _socket_path()
    if not path.exists():
        pytest.skip(f"no Podman socket at {path}")
    client = SilvasonicPodmanClient(socket_path=str(path), max_retries=1, retry_delay=0.0)
    try:
        client.connect()
    except Exception:
        pytest.skip("Podman service does not answer")
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def shell_image(podman: SilvasonicPodmanClient) -> str:
    """An image with ``sh`` that is already in the local store, or skip."""
    images = podman._client.images
    for image in _CANDIDATE_IMAGES:
        if images.exists(image):
            return image
    pytest.skip(f"none of {_CANDIDATE_IMAGES} is in the local store (nothing is pulled)")


class _Workers(MicrophoneStateEvaluator, SystemWorkerEvaluator):
    """Desired specs without a database."""

    def __init__(self, specs: list[Tier2ServiceSpec]) -> None:
        """Hold the specs ``evaluate`` returns."""
        self.specs = specs
        self.failed_hardware_ids = frozenset()
        self.awaiting_workspace_ids = frozenset()

    async def evaluate(self, session: Any) -> list[Any]:
        return list(self.specs)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_worker_that_exits_at_once_starts_further_and_further_apart(
    podman: SilvasonicPodmanClient, shell_image: str
) -> None:
    owner = f"backoff-test-{secrets.token_hex(4)}"
    name = f"silvasonic-backoff-test-{secrets.token_hex(4)}"
    spec = Tier2ServiceSpec(
        image=shell_image,
        name=name,
        network="podman",
        labels={"io.silvasonic.service": "bats"},
        # The workers' policy in production: only the reconciler restarts it
        restart_policy=WORKER_RESTART_POLICY,
        memory_limit="64m",
        cpu_limit=0.5,
        oom_score_adj=500,
    )
    mgr = ContainerManager(podman, owner_profile=owner)
    loop = ReconciliationLoop(
        mgr,
        hardware_evaluator=_Workers([]),
        sys_evaluator=_Workers([spec]),
        interval=0.1,
        start_backoff=StartBackoff(short_run_s=30.0, first_delay_s=1.0, max_delay_s=4.0),
    )
    starts: list[float] = []
    restart_counts: list[int] = []
    build = mgr._build_run_kwargs

    def exits_at_once(s: Tier2ServiceSpec) -> dict[str, object]:
        starts.append(time.monotonic())
        return {**build(s), "command": ["sh", "-c", "exit 137"]}

    try:
        with (
            patch.object(mgr, "_build_run_kwargs", side_effect=exits_at_once),
            capture_logs() as logs,
        ):
            # About 3.2 s of designed waits; the margin is for a loaded machine
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and len(starts) < 3:
                await loop._reconcile_once()
                await asyncio.sleep(0.1)
                with contextlib.suppress(Exception):  # gone between two cycles
                    restart_counts.append(int(podman.containers.get(name).attrs["RestartCount"]))
    finally:
        mgr.stop_and_remove(name, timeout=1)

    # Without the backoff it would have started about once per cycle
    assert len(starts) == 3, f"starts at {[round(t - starts[0], 2) for t in starts]}"
    first_gap, second_gap = starts[1] - starts[0], starts[2] - starts[1]
    assert first_gap >= 1.0
    assert second_gap >= 2.0
    assert second_gap > first_gap
    assert restart_counts, "the container was inspected"
    assert set(restart_counts) == {0}, "Podman restarted the worker itself"
    held = [e for e in logs if e["event"] == "reconciler.start_held"]
    assert [e["retry_in_s"] for e in held] == [1.0, 2.0]
    replaced = [e for e in logs if e["event"] == "container_manager.start.replacing_exited"]
    assert replaced, "the exited container was replaced"
    assert all(e.get("exit_code") == 137 for e in replaced)
