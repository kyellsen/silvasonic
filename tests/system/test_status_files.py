"""System tests: status files in a real runtime directory (ADR-0041, ADR-0042, ADR-0051).

Covers both halves of status-file reporting:
1. Native Rust Recorder (no Podman required): writes ``<runtime>/<id>/status.json``
   with a typed ``recorder`` block; both the Station API's ``FileStatusSource``
   and the Controller's ``RecorderHealthMonitor`` read it; deleting the entire
   runtime directory under the running binary never interrupts recording or
   removes its config file.
2. Containerized Tier 2 workers (Podman required): optional runtime mount
   fallback when a host mount source is refused, and ``SystemWorkerEvaluator``
   + ``ContainerManager`` mounting and labelling a worker's runtime directory.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import shutil
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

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
from silvasonic.controller.recorder_health import RecorderHealthMonitor
from silvasonic.controller.seeder import ConfigSeeder
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.controller.worker_registry import SYSTEM_WORKERS
from silvasonic.core.runtime_status import CONTAINER_RUNTIME_PATH, STATUS_FILE
from silvasonic.core.schemas.recorder import RecorderConfig
from silvasonic.core.schemas.status import HeartbeatPayload
from silvasonic.test_utils.built_images import require_image
from silvasonic.test_utils.recorder_binary import NativeRecorderProcess
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._system_helpers import REDIS_IMAGE, count_audio_segments, wait_for_segments
from .conftest import (
    PODMAN_SOCKET,
    SOCKET_AVAILABLE,
    TEST_RUN_ID,
    seed_test_defaults,
)

pytestmark = [
    pytest.mark.system,
    pytest.mark.asyncio,
]


def _labels(info: dict[str, object]) -> dict[str, str]:
    """The labels of a container as ``ContainerManager`` reports it."""
    labels = info["labels"]
    assert isinstance(labels, dict)
    return labels


@pytest.mark.timeout(120)
class TestNativeRecorderStatusFiles:
    """Native Rust Recorder writes typed status.json; losing runtime dir never stops capture."""

    async def test_file_appears_is_read_by_api_and_controller_and_loss_stops_nothing(
        self,
        tmp_path: Path,
        native_recorder: Callable[..., NativeRecorderProcess],
    ) -> None:
        """Status file is read by API and Controller; deleting runtime dir stops no capture."""
        instance = f"0869-0389-STAT{TEST_RUN_ID.upper()}"
        runtime = tmp_path / "runtime"
        data_root = tmp_path / "data"

        recorder = native_recorder(
            instance_id=instance,
            workspace_name=f"status-ws-{TEST_RUN_ID}",
            data_root=data_root,
            runtime_root=runtime,
            serial=f"STAT{TEST_RUN_ID.upper()}",
            sample_rate_hz=48_000,
            channels=1,
            processed_enabled=True,
            segment_duration_s=1,
            output_format="flac",
            fast_mock=False,
        )

        beat = recorder.wait_for_state("recording", timeout=15.0)
        assert beat.service == "recorder"
        assert beat.instance_id == instance
        assert beat.recorder is not None
        assert beat.recorder.state == "recording"

        # 1. File validates directly as HeartbeatPayload with typed recorder block.
        status_file = runtime / instance / STATUS_FILE
        assert status_file.is_file()
        parsed = HeartbeatPayload.model_validate_json(status_file.read_bytes())
        assert (parsed.service, parsed.instance_id) == ("recorder", instance)
        assert parsed.recorder is not None

        # 2. Station API's FileStatusSource reports the native Recorder.
        reader = FileStatusSource(runtime)
        heartbeats = await reader.read()
        assert heartbeats.available
        assert [b.instance_id for b in heartbeats.of_service("recorder")] == [instance]

        # 3. Controller's RecorderHealthMonitor observes it as healthy.
        monitor = RecorderHealthMonitor(runtime)
        obs = monitor.check([instance])[instance]
        assert obs.healthy is True
        assert obs.status == "recording"

        # Wait for baseline promoted segment before deleting runtime dir.
        wait_for_segments(recorder.raw_dir, min_count=1, timeout=15.0, poll_interval=0.2)
        before_segments = count_audio_segments(recorder.raw_dir)

        # 4. Delete the entire runtime directory under the running native Recorder.
        shutil.rmtree(runtime)

        # 5. API reader and Controller health monitor report the outage cleanly without
        #    raising, while the native Recorder keeps running and promoting segments!
        assert not (await reader.read()).available
        obs_missing = monitor.check([instance])[instance]
        assert obs_missing.healthy is False
        assert obs_missing.status == "missing"
        assert recorder.config_path.is_file(), "Config file must stay untouched"

        wait_for_segments(
            recorder.raw_dir, min_count=before_segments + 1, timeout=15.0, poll_interval=0.2
        )
        assert recorder.is_running, "Losing runtime directory must never stop the native Recorder"
        assert recorder.stop(timeout=15.0) == 0


class _NoMicrophones(MicrophoneStateEvaluator):
    """No Recorder configs: this Podman test exercises worker mounts alone."""

    async def evaluate(self, session: AsyncSession) -> list[RecorderConfig]:
        return []


@pytest.mark.skipif(
    not SOCKET_AVAILABLE,
    reason=f"Podman socket not found at {PODMAN_SOCKET}",
)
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

    async def test_refused_mount_starts_the_worker_without_it(
        self,
        tmp_path: Path,
        system_network: str,
    ) -> None:
        """A mount source Podman cannot find: the worker starts without it, labelled."""
        instance = f"refused-{TEST_RUN_ID}"
        name = f"silvasonic-birdnet-refused-{TEST_RUN_ID}"
        controller_side = tmp_path / "controller-view" / instance
        controller_side.parent.mkdir()
        mount = MountSpec(
            source=str(tmp_path / "missing-on-host" / instance),
            target=str(CONTAINER_RUNTIME_PATH / instance),
            controller_source=str(controller_side),
            optional=True,
        )
        spec = Tier2ServiceSpec(
            image=REDIS_IMAGE,
            name=name,
            network=system_network,
            environment={
                "SILVASONIC_INSTANCE_ID": instance,
                RUNTIME_PATH_VARIABLE: str(CONTAINER_RUNTIME_PATH),
            },
            labels={
                "io.silvasonic.tier": "2",
                "io.silvasonic.owner": f"controller-test-{TEST_RUN_ID}",
                "io.silvasonic.service": "birdnet",
                "io.silvasonic.device_id": instance,
            },
            mounts=[mount],
            devices=[],
            privileged=False,
            restart_policy=RestartPolicy(name="no", max_retry_count=0),
            memory_limit="128m",
            cpu_limit=0.5,
            oom_score_adj=500,
        )
        spec.labels["io.silvasonic.config_hash"] = spec.config_hash

        client = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
        client.connect()
        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")
            started = mgr.start(spec)
            assert started is not None, "a refused runtime mount kept the worker from starting"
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
