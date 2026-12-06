"""Unit tests for the runtime directory in Tier 2 specs (ADR-0041 §5, stage 1a).

A Recorder or worker gets its own runtime subdirectory, for its status file,
only where the station has a runtime directory, and the mount can never keep
a container from starting.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from podman.errors import APIError, NotFound
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import (
    RUNTIME_MOUNT_LABEL,
    RUNTIME_SOURCE_LABEL,
    MountSpec,
    Tier2ServiceSpec,
    build_recorder_spec,
    build_worker_spec,
    runtime_status_mount,
)
from silvasonic.controller.worker_registry import BackgroundWorker

_BASE_ENV = {
    "SILVASONIC_NETWORK": "test-net",
    "SILVASONIC_WORKSPACE_PATH": "/mnt/workspace",
    "SILVASONIC_REDIS_URL": "redis://test:6379/0",
}
_HARDWARE_ID = "0869-0389-00000000034F"
# ``config_hash`` of a spec with one required mount, as dev computed it
# before ``MountSpec.optional`` (0365318a).
PRE_FLAG_HASH = "2f621b73f449"


def _microphone() -> MagicMock:
    microphone = MagicMock()
    microphone.hardware_id = _HARDWARE_ID
    microphone.hardware = {"alsa_device": "hw:2,0", "usb_serial": "00000000034F"}
    microphone.workspace_name = None
    return microphone


def _profile() -> MagicMock:
    profile = MagicMock()
    profile.slug = "ultramic_384_evo"
    profile.config = {"audio": {"sample_rate_hz": 384000, "channels": 1}}
    return profile


def _worker() -> BackgroundWorker:
    return BackgroundWorker(
        name="birdnet",
        image="localhost/silvasonic_birdnet:latest",
        memory_limit="512m",
        cpu_limit=1.0,
        oom_score_adj=500,
        needs_recorder_read_access=False,
        needs_own_workspace=False,
    )


def _without_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SILVASONIC_RUNTIME_PATH", "SILVASONIC_RUNTIME_HOST_PATH"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.unit
class TestRuntimeStatusMount:
    """Which mount a Tier 2 instance gets."""

    def test_none_without_a_runtime_directory(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Unset, the stage is off: no mount, status stays in Redis."""
        _without_runtime(monkeypatch)
        assert runtime_status_mount("birdnet") is None

    def test_host_and_controller_paths(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Podman gets the host path, the Controller makes the directory in its own view."""
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", "/run/silvasonic")
        monkeypatch.setenv("SILVASONIC_RUNTIME_HOST_PATH", "/run/user/1000/silvasonic")
        mount = runtime_status_mount(_HARDWARE_ID)
        assert mount == MountSpec(
            source=f"/run/user/1000/silvasonic/{_HARDWARE_ID}",
            target=f"/run/silvasonic/{_HARDWARE_ID}",
            read_only=False,
            controller_source=f"/run/silvasonic/{_HARDWARE_ID}",
            optional=True,
        )

    def test_controller_on_the_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without a host path, the Controller's path is the host's."""
        _without_runtime(monkeypatch)
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", "/tmp/rt")
        mount = runtime_status_mount("birdnet")
        assert mount is not None
        assert mount.source == mount.controller_source == "/tmp/rt/birdnet"

    def test_unsafe_instance_id_gets_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An id that cannot name a directory gets no mount (and no file)."""
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", "/run/silvasonic")
        assert runtime_status_mount("../etc") is None


@pytest.mark.unit
class TestSpecsCarryTheRuntimeDirectory:
    """The Recorder and worker specs, with and without the runtime directory."""

    def test_recorder_gets_its_subdirectory(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The Recorder writes its status under its hardware id, the watchdog's key."""
        for key, value in _BASE_ENV.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", "/run/silvasonic")
        monkeypatch.setenv("SILVASONIC_RUNTIME_HOST_PATH", "/run/user/1000/silvasonic")
        spec = build_recorder_spec(_microphone(), _profile())

        assert spec.environment["SILVASONIC_RUNTIME_PATH"] == "/run/silvasonic"
        assert spec.environment["SILVASONIC_INSTANCE_ID"] == _HARDWARE_ID
        targets = {m.target: m for m in spec.mounts}
        assert targets[f"/run/silvasonic/{_HARDWARE_ID}"].optional is True

    def test_worker_gets_its_subdirectory(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A worker writes under its name."""
        for key, value in _BASE_ENV.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", "/run/silvasonic")
        spec = build_worker_spec(_worker())

        assert spec.environment["SILVASONIC_RUNTIME_PATH"] == "/run/silvasonic"
        assert "/run/silvasonic/birdnet" in {m.target for m in spec.mounts}

    def test_without_runtime_directory_the_spec_is_unchanged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Turned off, neither mount nor variable appears."""
        for key, value in _BASE_ENV.items():
            monkeypatch.setenv(key, value)
        _without_runtime(monkeypatch)
        spec = build_recorder_spec(_microphone(), _profile())

        assert "SILVASONIC_RUNTIME_PATH" not in spec.environment
        assert all(not m.target.startswith("/run/silvasonic") for m in spec.mounts)

    @pytest.mark.parametrize("build", ["recorder", "worker"])
    def test_runtime_host_path_is_not_in_the_hash(
        self, build: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fallback runtime directory, or the return from one, recreates nothing.

        ``scripts/compose.py`` may choose another runtime directory on any
        start; a running container keeps its old mount and at most loses
        its status file's visibility, never its recording.
        """
        for key, value in _BASE_ENV.items():
            monkeypatch.setenv(key, value)
        hashes = set()
        for host, local in (
            ("/run/user/1000/silvasonic", "/run/silvasonic"),
            ("/tmp/silvasonic-runtime-1000", "/mnt/elsewhere"),
            ("/srv/checkout/.tmp/runtime", "/run/silvasonic"),
        ):
            monkeypatch.setenv("SILVASONIC_RUNTIME_HOST_PATH", host)
            monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", local)
            spec = (
                build_recorder_spec(_microphone(), _profile())
                if build == "recorder"
                else build_worker_spec(_worker())
            )
            assert any(m.optional for m in spec.mounts)
            hashes.add(spec.config_hash)
        assert len(hashes) == 1

    def test_a_required_mount_hashes_as_before_the_flag(self) -> None:
        """The flag was added after containers carrying the hash were running.

        The literal is this spec's hash before ``MountSpec.optional`` existed:
        a container started then is not recreated by the upgrade.
        """
        base: dict[str, Any] = {
            "image": "img",
            "name": "n",
            "network": "net",
            "memory_limit": "1m",
            "cpu_limit": 1.0,
            "oom_score_adj": 0,
        }
        plain = Tier2ServiceSpec(**base, mounts=[MountSpec(source="/a", target="/b")])
        assert plain.config_hash == PRE_FLAG_HASH

    def test_optional_mount_counts_by_its_target(self) -> None:
        """An optional mount counts by where it appears in the container, not its source."""
        base: dict[str, Any] = {
            "image": "img",
            "name": "n",
            "network": "net",
            "memory_limit": "1m",
            "cpu_limit": 1.0,
            "oom_score_adj": 0,
        }
        plain = Tier2ServiceSpec(**base, mounts=[MountSpec(source="/a", target="/b")])
        flagged = Tier2ServiceSpec(
            **base, mounts=[MountSpec(source="/a", target="/b", optional=True)]
        )
        moved = Tier2ServiceSpec(
            **base, mounts=[MountSpec(source="/a", target="/elsewhere", optional=True)]
        )
        assert plain.config_hash != flagged.config_hash != moved.config_hash


def _manager() -> tuple[ContainerManager, MagicMock]:
    client = MagicMock()
    client.is_connected = True
    client.containers.get.side_effect = NotFound("not found")
    container = MagicMock()
    container.id = "abc"
    container.name = "silvasonic-recorder-x"
    container.status = "running"
    container.labels = {}
    client.create_and_start.return_value = container
    return ContainerManager(client), client


def _spec_with(mounts: list[MountSpec]) -> Tier2ServiceSpec:
    spec = Tier2ServiceSpec(
        image="localhost/silvasonic_recorder:latest",
        name="silvasonic-recorder-x",
        network="silvasonic-net",
        environment={"SILVASONIC_RUNTIME_PATH": "/run/silvasonic"},
        memory_limit="512m",
        cpu_limit=1.0,
        oom_score_adj=-999,
        mounts=mounts,
    )
    spec.labels["io.silvasonic.config_hash"] = spec.config_hash
    return spec


@pytest.mark.unit
class TestOptionalMountNeverBlocksAStart:
    """A runtime subdirectory that cannot be made: the Recorder starts without it."""

    def test_missing_runtime_directory_starts_without_the_mount(self, tmp_path: Path) -> None:
        """The Controller does not share the directory: no private copy, no mount, a start."""
        workspace = tmp_path / "workspace"
        mgr, client = _manager()
        spec = _spec_with(
            [
                MountSpec(source=str(workspace), target="/app/workspace"),
                MountSpec(
                    source="/host/rt/mic",
                    target="/run/silvasonic/mic",
                    controller_source=str(tmp_path / "not-mounted" / "mic"),
                    optional=True,
                ),
            ]
        )

        assert mgr.start(spec) is not None

        volumes = client.create_and_start.call_args.kwargs["volumes"]
        assert set(volumes) == {str(workspace)}
        assert not (tmp_path / "not-mounted").exists()
        # The container still carries the spec's hash: no recreate loop.
        labels = client.create_and_start.call_args.kwargs["labels"]
        assert labels.get("io.silvasonic.config_hash") == spec.labels.get(
            "io.silvasonic.config_hash"
        )

    def test_unwritable_runtime_directory_starts_without_the_mount(self, tmp_path: Path) -> None:
        """A mkdir that fails for any OS reason drops the optional mount only."""
        mgr, client = _manager()
        runtime = tmp_path / "rt"
        runtime.mkdir()
        spec = _spec_with(
            [
                MountSpec(
                    source="/host/rt/mic",
                    target="/run/silvasonic/mic",
                    controller_source=str(runtime / "mic"),
                    optional=True,
                )
            ]
        )
        with patch("pathlib.Path.mkdir", side_effect=PermissionError("denied")):
            assert mgr.start(spec) is not None
        assert client.create_and_start.call_args.kwargs["volumes"] == {}

    def test_existing_runtime_directory_is_mounted(self, tmp_path: Path) -> None:
        """Where the directory can be made, the mount is passed with relabelling."""
        mgr, client = _manager()
        runtime = tmp_path / "rt"
        runtime.mkdir()
        spec = _spec_with(
            [
                MountSpec(
                    source="/host/rt/mic",
                    target="/run/silvasonic/mic",
                    controller_source=str(runtime / "mic"),
                    optional=True,
                )
            ]
        )
        assert mgr.start(spec) is not None
        assert (runtime / "mic").is_dir()
        volumes = client.create_and_start.call_args.kwargs["volumes"]
        assert volumes == {"/host/rt/mic": {"bind": "/run/silvasonic/mic", "mode": "z"}}

    def test_required_mount_still_fails_the_start(self, tmp_path: Path) -> None:
        """Only an optional mount is dropped; a workspace that cannot be made stops the start."""
        mgr, client = _manager()
        spec = _spec_with([MountSpec(source=str(tmp_path / "ws"), target="/app/workspace")])
        with patch("pathlib.Path.mkdir", side_effect=PermissionError("denied")):
            assert mgr.start(spec) is None
        client.create_and_start.assert_not_called()


def _runtime_spec(tmp_path: Path) -> Tier2ServiceSpec:
    runtime = tmp_path / "rt"
    runtime.mkdir()
    return _spec_with(
        [
            MountSpec(source=str(tmp_path / "ws"), target="/app/workspace"),
            MountSpec(
                source="/host/rt/mic",
                target="/run/silvasonic/mic",
                controller_source=str(runtime / "mic"),
                optional=True,
            ),
        ]
    )


@pytest.mark.unit
class TestRefusedStartIsRetriedWithoutTheRuntimeMount:
    """Podman refuses a mount whose host source is gone: the Recorder starts anyway."""

    def test_refused_start_is_repeated_without_the_optional_mount(self, tmp_path: Path) -> None:
        """The second start has the workspace only, and says so in a label."""
        mgr, client = _manager()
        container = client.create_and_start.return_value
        client.create_and_start.side_effect = [
            APIError("statfs /host/rt/mic: no such file or directory"),
            container,
        ]
        spec = _runtime_spec(tmp_path)

        assert mgr.start(spec) is not None

        first, second = client.create_and_start.call_args_list
        assert "/host/rt/mic" in first.kwargs["volumes"]
        assert set(second.kwargs["volumes"]) == {str(tmp_path / "ws")}
        labels = second.kwargs["labels"]
        assert labels[RUNTIME_MOUNT_LABEL] == "absent"
        assert "SILVASONIC_RUNTIME_PATH" in first.kwargs["environment"]
        assert "SILVASONIC_RUNTIME_PATH" not in second.kwargs["environment"]
        assert labels["io.silvasonic.config_hash"] == spec.labels["io.silvasonic.config_hash"]
        assert RUNTIME_MOUNT_LABEL not in spec.labels  # the desired spec is untouched
        assert first.kwargs["labels"][RUNTIME_SOURCE_LABEL] == "/host/rt"
        assert RUNTIME_SOURCE_LABEL not in labels

    def test_a_mounted_container_names_its_runtime_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M-2: the hash no longer says where the mount points, so a label does.

        The label is the runtime directory on the host, as the Controller's
        ``SILVASONIC_RUNTIME_HOST_PATH`` names it; labels are not hashed, so
        it costs no recreation.
        """
        for key, value in _BASE_ENV.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(tmp_path / "rt"))
        monkeypatch.setenv("SILVASONIC_RUNTIME_HOST_PATH", "/run/user/1000/silvasonic")
        (tmp_path / "rt").mkdir()
        mgr, client = _manager()
        spec = build_worker_spec(_worker())
        unlabelled_hash = spec.config_hash

        assert mgr.start(spec) is not None

        labels = client.create_and_start.call_args.kwargs["labels"]
        assert labels[RUNTIME_SOURCE_LABEL] == "/run/user/1000/silvasonic"
        assert RUNTIME_MOUNT_LABEL not in labels
        assert spec.config_hash == unlabelled_hash
        assert labels["io.silvasonic.config_hash"] == unlabelled_hash

    def test_dropped_mount_is_labelled_too(self, tmp_path: Path) -> None:
        """A mount left out before the start carries the same label."""
        mgr, client = _manager()
        spec = _spec_with(
            [
                MountSpec(
                    source="/host/rt/mic",
                    target="/run/silvasonic/mic",
                    controller_source=str(tmp_path / "not-mounted" / "mic"),
                    optional=True,
                )
            ]
        )
        assert mgr.start(spec) is not None
        labels = client.create_and_start.call_args.kwargs["labels"]
        assert labels[RUNTIME_MOUNT_LABEL] == "absent"
        assert RUNTIME_SOURCE_LABEL not in labels

    def test_a_timed_out_start_is_not_repeated(self, tmp_path: Path) -> None:
        """Podman may still be starting it: no second container under the name."""
        mgr, client = _manager()
        client.create_and_start.side_effect = TimeoutError("read timed out")
        assert mgr.start(_runtime_spec(tmp_path)) is None
        assert client.create_and_start.call_count == 1

    def test_without_optional_mounts_a_refusal_is_final(self, tmp_path: Path) -> None:
        """Only the runtime mount is given up; anything else fails as before."""
        mgr, client = _manager()
        client.create_and_start.side_effect = APIError("image not known")
        spec = _spec_with([MountSpec(source=str(tmp_path / "ws"), target="/app/workspace")])
        assert mgr.start(spec) is None
        assert client.create_and_start.call_count == 1

    def test_a_second_refusal_fails_the_start(self, tmp_path: Path) -> None:
        """Refused also without the mount: the start fails, as it would have before."""
        mgr, client = _manager()
        client.create_and_start.side_effect = APIError("image not known")
        assert mgr.start(_runtime_spec(tmp_path)) is None
        assert client.create_and_start.call_count == 2


def _configured(spec: Tier2ServiceSpec) -> MagicMock:
    """A container a reboot left ``configured``: created, never started, current hash."""
    container = MagicMock()
    container.id = "old"
    container.name = spec.name
    container.labels = dict(spec.labels)
    container.attrs = {"State": {"Status": "configured"}}
    return container


def _manager_with(existing: MagicMock) -> tuple[ContainerManager, MagicMock]:
    mgr, client = _manager()
    client.containers.get.side_effect = None
    client.containers.get.return_value = existing
    client.is_starting.return_value = False
    return mgr, client


@pytest.mark.unit
class TestLeftBehindAfterAReboot:
    """M2: a container never started, whose runtime subdirectory went with the tmpfs."""

    def test_its_subdirectory_is_made_before_the_start(self, tmp_path: Path) -> None:
        """The tmpfs is empty after a reboot: the start finds its directory again."""
        spec = _runtime_spec(tmp_path)
        mgr, client = _manager_with(_configured(spec))
        with patch.object(mgr, "stop_and_remove") as stop:
            assert mgr.start(spec) is not None
        assert (tmp_path / "rt" / "mic").is_dir()
        client.start_existing.assert_called_once_with(spec.name)
        stop.assert_not_called()

    def test_without_its_runtime_directory_it_is_created_afresh_without_the_mount(
        self, tmp_path: Path
    ) -> None:
        """The runtime directory itself is gone: replaced by a container without the mount."""
        spec = _spec_with(
            [
                MountSpec(source=str(tmp_path / "ws"), target="/app/workspace"),
                MountSpec(
                    source="/host/rt/mic",
                    target="/run/silvasonic/mic",
                    controller_source=str(tmp_path / "gone" / "mic"),
                    optional=True,
                ),
            ]
        )
        mgr, client = _manager_with(_configured(spec))
        with patch.object(mgr, "stop_and_remove") as stop:
            assert mgr.start(spec) is not None
        client.start_existing.assert_not_called()
        stop.assert_called_once_with(spec.name)
        kwargs = client.create_and_start.call_args.kwargs
        assert set(kwargs["volumes"]) == {str(tmp_path / "ws")}
        assert kwargs["labels"][RUNTIME_MOUNT_LABEL] == "absent"
        assert "SILVASONIC_RUNTIME_PATH" not in kwargs["environment"]

    def test_a_refused_start_replaces_it_instead_of_repeating(self, tmp_path: Path) -> None:
        """Podman refuses the old container's mount: not the same start every cycle."""
        spec = _runtime_spec(tmp_path)
        mgr, client = _manager_with(_configured(spec))
        client.start_existing.side_effect = APIError("statfs /host/rt/mic: no such file")
        with patch.object(mgr, "stop_and_remove") as stop:
            assert mgr.start(spec) is not None
        stop.assert_called_once_with(spec.name)
        client.create_and_start.assert_called_once()

    def test_a_timed_out_start_is_still_waited_for(self, tmp_path: Path) -> None:
        """Podman may still be starting it: not replaced in this cycle."""
        spec = _runtime_spec(tmp_path)
        mgr, client = _manager_with(_configured(spec))
        client.start_existing.side_effect = TimeoutError("read timed out")
        with patch.object(mgr, "stop_and_remove") as stop:
            assert mgr.start(spec) is None
        stop.assert_not_called()
        client.create_and_start.assert_not_called()
