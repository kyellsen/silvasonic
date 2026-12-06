"""System tests: status files in a real runtime directory (ADR-0041 §5, stage 1a).

A real Recorder container gets its runtime subdirectory as the Controller
mounts it.  Its heartbeat appears as ``status.json`` there, the Station API's
own reader takes it as the Recorder's status, and deleting the whole runtime
directory under the running container never stops it: the watchdog still
judges it by Redis.  A mount Podman refuses starts the Recorder without it.
The Controller's own reconcile starts a worker module with its runtime
mount, labelled with the directory it comes from, and the API's reader
reports the worker from its file.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import shutil
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from silvasonic.api.heartbeats import FileStatusSource
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import (
    RUNTIME_MOUNT_LABEL,
    RUNTIME_PATH_VARIABLE,
    RUNTIME_SOURCE_LABEL,
    MountSpec,
    RestartPolicy,
    Tier2ServiceSpec,
)
from silvasonic.controller.podman_client import SilvasonicPodmanClient
from silvasonic.controller.reconciler import MicrophoneStateEvaluator, ReconciliationLoop
from silvasonic.controller.seeder import ConfigSeeder
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.controller.worker_registry import SYSTEM_WORKERS
from silvasonic.core.runtime_status import CONTAINER_RUNTIME_PATH, STATUS_FILE
from silvasonic.core.schemas.status import HeartbeatPayload
from silvasonic.test_utils.built_images import require_image
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .conftest import (
    PODMAN_SOCKET,
    RECORDER_IMAGE,
    SOCKET_AVAILABLE,
    TEST_RUN_ID,
    require_recorder_image,
    seed_test_defaults,
)

pytestmark = [
    pytest.mark.system,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not SOCKET_AVAILABLE,
        reason=f"Podman socket not found at {PODMAN_SOCKET}",
    ),
]

STALE_TIMEOUT_S = 6.0


def _recorder_spec(
    name: str, instance: str, network: str, redis_url: str, mount: MountSpec
) -> Tier2ServiceSpec:
    """A mock-source Recorder with its runtime mount, as ``build_recorder_spec()`` makes it."""
    spec = Tier2ServiceSpec(
        image=RECORDER_IMAGE,
        name=name,
        network=network,
        environment={
            "SILVASONIC_RECORDER_DEVICE": "hw:0,0",
            "SILVASONIC_RECORDER_MOCK_SOURCE": "true",
            "SILVASONIC_REDIS_URL": redis_url,
            "SILVASONIC_INSTANCE_ID": instance,
            "SILVASONIC_HEARTBEAT_INTERVAL_S": "1",
            RUNTIME_PATH_VARIABLE: str(CONTAINER_RUNTIME_PATH),
        },
        labels={
            "io.silvasonic.tier": "2",
            "io.silvasonic.owner": f"controller-test-{TEST_RUN_ID}",
            "io.silvasonic.service": "recorder",
            "io.silvasonic.device_id": instance,
        },
        mounts=[mount],
        devices=[],
        privileged=False,
        restart_policy=RestartPolicy(name="no", max_retry_count=0),
        memory_limit="128m",
        cpu_limit=1.0,
        oom_score_adj=-999,
    )
    spec.labels["io.silvasonic.config_hash"] = spec.config_hash
    return spec


def _reconciler(
    mgr: ContainerManager, spec: Tier2ServiceSpec, redis_url: str
) -> ReconciliationLoop:
    """A reconciler that desires ``spec`` alone, with a short stale timeout."""
    reconciler = ReconciliationLoop(
        mgr, interval=1.0, redis_url=redis_url, stale_timeout_s=STALE_TIMEOUT_S
    )
    hardware = Mock()
    hardware.evaluate = AsyncMock(return_value=[spec])
    hardware.failed_hardware_ids = frozenset()
    reconciler._evaluator = hardware
    workers = Mock()
    workers.evaluate = AsyncMock(return_value=[])
    reconciler._sys_evaluator = workers
    return reconciler


def _labels(info: dict[str, object]) -> dict[str, str]:
    """The labels of a container as ``ContainerManager`` reports it."""
    labels = info["labels"]
    assert isinstance(labels, dict)
    return labels


async def _redis_timestamp(redis_url: str, instance: str) -> float | None:
    """The timestamp of ``instance``'s heartbeat in Redis, if any."""
    from silvasonic.core.redis import get_redis_connection

    redis = await get_redis_connection(redis_url)
    assert redis is not None
    try:
        raw = await redis.get(f"silvasonic:status:{instance}")
    finally:
        await redis.aclose()
    return None if raw is None else float(json.loads(raw)["timestamp"])


@pytest.mark.timeout(120)
class TestStatusFiles:
    """A real Recorder writes its status file; losing the directory never stops it."""

    @patch("silvasonic.controller.reconciler.get_session")
    async def test_file_appears_is_read_and_its_loss_stops_nothing(
        self,
        mock_get_session: Mock,
        tmp_path: Path,
        system_network: str,
        system_redis: tuple[str, int, str],
    ) -> None:
        """Status file appears, the API's reader reports it, a deleted directory stops nothing.

        1. Start a Recorder with its runtime subdirectory mounted.
        2. Its ``status.json`` appears and validates as a heartbeat.
        3. ``FileStatusSource``, the Station API's reader, reports it.
        4. Delete the whole runtime directory under the running container.
        5. Reconcile for longer than the stale timeout: the same container
           keeps running, its Redis heartbeat keeps advancing, and the
           reader reports the directory unavailable instead of failing.
        """
        require_recorder_image()
        mock_get_session.return_value.__aenter__ = AsyncMock(return_value=Mock())
        mock_get_session.return_value.__aexit__ = AsyncMock(return_value=None)

        instance = f"status-{TEST_RUN_ID}"
        name = f"silvasonic-recorder-status-{TEST_RUN_ID}"
        runtime = tmp_path / "runtime"
        runtime.mkdir()
        mount = MountSpec(
            source=str(runtime / instance),
            target=str(CONTAINER_RUNTIME_PATH / instance),
            controller_source=str(runtime / instance),
            optional=True,
        )
        redis_host_url = f"redis://{system_redis[0]}:{system_redis[1]}/0"
        spec = _recorder_spec(
            name, instance, system_network, f"redis://{system_redis[2]}:6379/0", mount
        )

        client = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
        client.connect()
        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")
            reconciler = _reconciler(mgr, spec, redis_host_url)

            await reconciler._reconcile_once()
            started = mgr.get(name)
            assert started is not None, "the reconciler did not start the Recorder"
            assert RUNTIME_MOUNT_LABEL not in _labels(started)

            status_file = runtime / instance / STATUS_FILE
            deadline = time.monotonic() + 30
            while not status_file.is_file() and time.monotonic() < deadline:
                await asyncio.sleep(0.5)
            assert status_file.is_file(), "the Recorder wrote no status file"
            beat = HeartbeatPayload.model_validate_json(status_file.read_bytes())
            assert (beat.service, beat.instance_id) == ("recorder", instance)

            reader = FileStatusSource(runtime)
            heartbeats = await reader.read()
            assert heartbeats.available
            assert [b.instance_id for b in heartbeats.of_service("recorder")] == [instance]

            shutil.rmtree(runtime)
            before = await _redis_timestamp(redis_host_url, instance)
            assert before is not None, "the Recorder never published to Redis"

            for _ in range(8):
                await asyncio.sleep(1.0)
                await reconciler._reconcile_once()
                kept = mgr.get(name)
                assert kept is not None and kept["id"] == started["id"], (
                    "losing the runtime directory replaced the Recorder"
                )
                assert kept["status"] == "running", kept

            after = await _redis_timestamp(redis_host_url, instance)
            assert after is not None and after > before, (
                "the Recorder stopped publishing its heartbeat once the file could not be written"
            )
            assert not (await reader.read()).available
        finally:
            with contextlib.suppress(Exception):
                client.containers.get(name).remove(force=True)
            client.close()

    async def test_refused_mount_starts_the_recorder_without_it(
        self,
        tmp_path: Path,
        system_network: str,
        system_redis: tuple[str, int, str],
    ) -> None:
        """A mount source Podman cannot find: the Recorder starts without it, labelled.

        The Controller makes its side of the directory; the host side, where
        Podman looks, is missing, as after the runtime directory was made
        anew while the Controller ran.
        """
        require_recorder_image()

        instance = f"refused-{TEST_RUN_ID}"
        name = f"silvasonic-recorder-refused-{TEST_RUN_ID}"
        # The runtime directory as the Controller sees it; its own
        # subdirectory is made by the Controller, never the runtime directory.
        controller_side = tmp_path / "controller-view" / instance
        controller_side.parent.mkdir()
        mount = MountSpec(
            source=str(tmp_path / "missing-on-host" / instance),
            target=str(CONTAINER_RUNTIME_PATH / instance),
            controller_source=str(controller_side),
            optional=True,
        )
        spec = _recorder_spec(
            name, instance, system_network, f"redis://{system_redis[2]}:6379/0", mount
        )

        client = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
        client.connect()
        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")
            started = mgr.start(spec)
            assert started is not None, "a refused runtime mount kept the Recorder from starting"
            assert controller_side.is_dir()
            assert _labels(started).get(RUNTIME_MOUNT_LABEL) == "absent"

            inspected = client.containers.get(name)
            inspected.reload()
            env = inspected.attrs["Config"]["Env"] or []
            assert not any(item.startswith(f"{RUNTIME_PATH_VARIABLE}=") for item in env)
            assert inspected.attrs["State"]["Status"] == "running"
        finally:
            with contextlib.suppress(Exception):
                client.containers.get(name).remove(force=True)
            client.close()


class _NoMicrophones(MicrophoneStateEvaluator):
    """No Recorder: a Controller-started one needs a real card (system_hw)."""

    async def evaluate(self, session: AsyncSession) -> list[Tier2ServiceSpec]:
        return []


@pytest.mark.timeout(120)
class TestControllerStartsAWorkerWithItsRuntimeMount:
    """The Controller's own reconcile mounts, labels and lets the API see a worker.

    The pattern of ``test_singleton_worker_lifecycle.py``: the real
    ``SystemWorkerEvaluator`` builds the worker's spec from the module table,
    ``ContainerManager`` makes its subdirectory and starts it on real Podman.
    The Controller runs on the host here, so its view of the runtime
    directory and the host's are one; the split of a Controller in its
    container is held by ``tests/unit/test_runtime_host_path_split.py``.
    """

    async def test_worker_writes_its_file_into_the_labelled_directory(
        self,
        tmp_path: Path,
        system_network: str,
        session_factory: async_sessionmaker[AsyncSession],
        module_rows: Callable[[str], Awaitable[None]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Mount present, label is the host path, the file is written, the reader reports it."""
        worker = next(w for w in SYSTEM_WORKERS if w.name == "birdnet")
        require_image(worker.image)
        # Its own name: the singleton lifecycle test runs birdnet-<run id> in
        # the same process, on the same database and the same Podman.
        instance = f"birdnet-runtime-{TEST_RUN_ID}"
        container_name = f"silvasonic-{instance}"
        monkeypatch.setattr(
            "silvasonic.controller.worker_evaluator.SYSTEM_WORKERS",
            [dataclasses.replace(worker, name=instance)],
        )
        monkeypatch.setenv("SILVASONIC_NETWORK", system_network)
        workspace = tmp_path / "workspace"
        for sub in ("database", "recorder"):
            (workspace / sub).mkdir(parents=True)
            (workspace / sub).chmod(0o777)
        monkeypatch.setenv("SILVASONIC_WORKSPACE_PATH", str(workspace))
        monkeypatch.setenv("SILVASONIC_DB_PATH", str(workspace / "database" / "silvasonic.db"))
        runtime = tmp_path / "runtime"
        runtime.mkdir()
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(runtime))
        monkeypatch.delenv("SILVASONIC_RUNTIME_HOST_PATH", raising=False)

        async with session_factory() as session:
            await ConfigSeeder(defaults_path=seed_test_defaults(tmp_path)).seed(session)
            await session.commit()
        await module_rows(instance)

        @asynccontextmanager
        async def get_session() -> AsyncGenerator[AsyncSession]:
            async with session_factory() as s:
                yield s

        client = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
        client.connect()
        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")
            loop = ReconciliationLoop(
                mgr,
                hardware_evaluator=_NoMicrophones(),
                sys_evaluator=SystemWorkerEvaluator(),
                interval=1.0,
            )
            with patch("silvasonic.controller.reconciler.get_session", side_effect=get_session):
                await loop._reconcile_once()

            started = mgr.get(container_name)
            assert started is not None and started["status"] == "running", started
            labels = _labels(started)
            assert labels.get(RUNTIME_SOURCE_LABEL) == str(runtime)
            assert RUNTIME_MOUNT_LABEL not in labels

            inspected = client.containers.get(container_name)
            inspected.reload()
            mounts = {m["Destination"]: m["Source"] for m in inspected.attrs["Mounts"]}
            target = str(CONTAINER_RUNTIME_PATH / instance)
            assert mounts.get(target) == str(runtime / instance), mounts
            env = inspected.attrs["Config"]["Env"] or []
            assert f"{RUNTIME_PATH_VARIABLE}={CONTAINER_RUNTIME_PATH}" in env

            status_file = runtime / instance / STATUS_FILE
            deadline = time.monotonic() + 60
            while not status_file.is_file() and time.monotonic() < deadline:
                await asyncio.sleep(0.5)
            assert status_file.is_file(), "the worker wrote no status file"

            heartbeats = await FileStatusSource(runtime).read()
            assert heartbeats.available
            assert instance in heartbeats.by_instance, heartbeats.by_instance
        finally:
            with contextlib.suppress(Exception):
                client.containers.get(container_name).remove(force=True)
            client.close()
