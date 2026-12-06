"""System test: a container left in ``created`` gets the start it never got.

A create whose answer times out can leave a container that exists and never
ran.  ``list_managed`` lists running containers only, so the sync takes it
for missing and calls ``start``; what happens then hangs on what Podman says
about a container nobody started: its state, its labels and its age.  No
mock says that.

Here the container is left behind the way the Controller would leave it: the
create request of ``create_and_start`` with the manager's own arguments, and
no start after it.

Skip conditions:
- Podman socket not available
- Recorder image not built
"""

from __future__ import annotations

import contextlib
import subprocess
import time
from collections.abc import Iterator, Mapping, Sequence

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import RestartPolicy, Tier2ServiceSpec
from silvasonic.controller.podman_client import SilvasonicPodmanClient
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

OWNER = f"controller-test-created-{TEST_RUN_ID}"
RECORDER_NAME = f"silvasonic-recorder-created-{TEST_RUN_ID}"
#: Podman's states of a container that was created and never started.
NEVER_STARTED = ("created", "configured")
#: Stands in for ``container_manager.IN_PROGRESS_S`` where the test has to
#: wait it out.  It is the one production constant these tests patch: the
#: manager takes no parameter for it, and its value on a station is 120 s.
IN_PROGRESS_TEST_S = 3.0


def _recorder_spec(network: str, generation: int) -> Tier2ServiceSpec:
    """A Recorder on its mock source; another ``generation`` is another config hash."""
    spec = Tier2ServiceSpec(
        image=RECORDER_IMAGE,
        name=RECORDER_NAME,
        network=network,
        environment={
            "SILVASONIC_RECORDER_DEVICE": "hw:0,0",
            "SILVASONIC_RECORDER_MOCK_SOURCE": "true",
            "SILVASONIC_INSTANCE_ID": f"created-{TEST_RUN_ID}",
            "SILVASONIC_TEST_GENERATION": str(generation),
        },
        labels={
            "io.silvasonic.tier": "2",
            "io.silvasonic.owner": OWNER,
            "io.silvasonic.service": "recorder",
            "io.silvasonic.device_id": f"created-{TEST_RUN_ID}",
        },
        mounts=[],
        devices=[],
        privileged=False,
        restart_policy=RestartPolicy(name="no", max_retry_count=0),
        memory_limit="128m",
        cpu_limit=1.0,
        oom_score_adj=-999,
    )
    spec.labels["io.silvasonic.config_hash"] = spec.config_hash
    return spec


def _leave_created(client: SilvasonicPodmanClient, spec: Tier2ServiceSpec) -> str:
    """Create the container as the Controller does, and send no start."""
    kwargs = ContainerManager._build_run_kwargs(spec)
    kwargs.pop("detach", None)
    container = client.containers.create(**kwargs)
    return str(container.id)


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


@pytest.fixture
def podman() -> Iterator[SilvasonicPodmanClient]:
    """A connected client; every container of this test's owner is removed after."""
    client = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
    client.connect()
    try:
        yield client
    finally:
        for container_id in _containers_of_this_test():
            with contextlib.suppress(Exception):
                client.containers.get(container_id).remove(force=True)
        client.close()


@pytest.mark.timeout(90)
class TestCreatedContainer:
    """``sync_state`` on a container that exists and never ran."""

    def test_a_created_container_of_the_current_config_is_started(
        self, system_network: str, podman: SilvasonicPodmanClient
    ) -> None:
        """Started as it is: the same container, not a new one in its place."""
        require_recorder_image()
        spec = _recorder_spec(system_network, generation=1)
        mgr = ContainerManager(podman, owner_profile=OWNER)

        created_id = _leave_created(podman, spec)
        left = mgr.get(RECORDER_NAME)
        assert left is not None
        assert left["status"] in NEVER_STARTED
        # The premise: the listing does not know it, so the sync calls start
        assert mgr.list_managed() == []

        with capture_logs() as logs:
            deferred = mgr.sync_state([spec], mgr.list_managed())

        assert deferred == set()
        assert "container_manager.start.starting_created" in _events(logs)
        assert "container_manager.start.replacing_exited" not in _events(logs)
        started = [e for e in logs if e["event"] == "container_manager.started"]
        assert [(e["name"], e.get("created")) for e in started] == [(RECORDER_NAME, True)]
        running = mgr.get(RECORDER_NAME)
        assert running is not None
        assert running["status"] == "running"
        assert running["id"] == created_id, "the created container was replaced, not started"
        assert _containers_of_this_test() == [created_id]

        # From here on it is a running container like any other
        with capture_logs() as logs:
            mgr.sync_state([spec], mgr.list_managed())
        assert "container_manager.already_running" in _events(logs)
        assert "container_manager.starting_missing" not in _events(logs)

    def test_a_created_container_of_another_config_is_replaced_once_old(
        self,
        system_network: str,
        podman: SilvasonicPodmanClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Never started with a config that is no longer wanted.

        While it is young, a create may still be at work on it: left alone,
        and the start reported as deferred, so that the backoff counts no
        short run.  Once older than ``IN_PROGRESS_S`` by Podman's own
        ``Created``, it is replaced by a container of the wanted config.

        ``IN_PROGRESS_S`` is patched from 120 s to ``IN_PROGRESS_TEST_S``,
        the one production constant patched here: there is no parameter for
        it.
        """
        require_recorder_image()
        monkeypatch.setattr(
            "silvasonic.controller.container_manager.IN_PROGRESS_S", IN_PROGRESS_TEST_S
        )
        wanted = _recorder_spec(system_network, generation=2)
        outdated = _recorder_spec(system_network, generation=1)
        assert wanted.config_hash != outdated.config_hash
        mgr = ContainerManager(podman, owner_profile=OWNER)

        outdated_id = _leave_created(podman, outdated)

        # Young: not touched
        with capture_logs() as logs:
            deferred = mgr.sync_state([wanted], mgr.list_managed())
        assert deferred == {RECORDER_NAME}
        assert "container_manager.start.in_progress" in _events(logs)
        left = mgr.get(RECORDER_NAME)
        assert left is not None
        assert (left["id"], left["status"] in NEVER_STARTED) == (outdated_id, True)

        # Old: replaced
        time.sleep(IN_PROGRESS_TEST_S + 0.5)
        with capture_logs() as logs:
            deferred = mgr.sync_state([wanted], mgr.list_managed())
        assert deferred == set()
        replaced = [e for e in logs if e["event"] == "container_manager.start.replacing_exited"]
        assert [(e["name"], e["status"] in NEVER_STARTED) for e in replaced] == [
            (RECORDER_NAME, True)
        ]
        assert "container_manager.start.starting_created" not in _events(logs)
        running = mgr.get(RECORDER_NAME)
        assert running is not None
        assert running["status"] == "running"
        assert running["id"] != outdated_id
        labels = running["labels"]
        assert isinstance(labels, dict)
        assert labels["io.silvasonic.config_hash"] == wanted.config_hash
        assert _containers_of_this_test() == [running["id"]]
