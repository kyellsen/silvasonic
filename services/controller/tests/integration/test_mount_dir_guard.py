"""Integration test: the Controller's integration tests stay in their own directories.

``conftest.py`` points the workspace at each test's ``tmp_path`` and guards
``ContainerManager._ensure_mount_dirs``.  These tests pin both: a spec built
here mounts its workspace directories under ``tmp_path`` (the session's
database under the base temporary directory), and a writable mount outside
the pytest temporary directory is neither made nor let pass.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol, cast

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import (
    MountSpec,
    Tier2ServiceSpec,
    build_recorder_spec,
    build_worker_spec,
)
from silvasonic.controller.worker_registry import BackgroundWorker
from silvasonic.core.runtime_status import CONTAINER_RUNTIME_PATH
from silvasonic.core.settings import DEFAULT_DB_PATH


class _Guard(Protocol):
    """What these tests use of ``conftest.MountDirGuard`` (a conftest is not imported)."""

    outside: list[str]

    def verdict(self) -> str | None: ...


def _spec(*mounts: MountSpec) -> Tier2ServiceSpec:
    return Tier2ServiceSpec(
        image="localhost/silvasonic_recorder:latest",
        name="silvasonic-guard-probe",
        network="silvasonic-net",
        labels={"io.silvasonic.service": "recorder"},
        mounts=list(mounts),
        memory_limit="64m",
        cpu_limit=0.5,
        oom_score_adj=500,
    )


def _paths(mount: MountSpec) -> set[Path]:
    """Both views of a mount: the host's and the Controller's."""
    return {Path(mount.source), Path(mount.controller_source or mount.source)}


def _workspace_mounts(spec: Tier2ServiceSpec) -> list[MountSpec]:
    """``spec``'s mounts but its runtime directory, whose path is not this file's to pin."""
    return [m for m in spec.mounts if Path(m.target).parent != CONTAINER_RUNTIME_PATH]


def _probe_outside() -> Path:
    """A directory outside the pytest temporary directory that does not exist."""
    return Path("/var/tmp") / f"silvasonic-guard-probe-{secrets.token_hex(4)}"


@pytest.mark.integration
class TestOwnWorkspace:
    """Every path a spec takes from the environment lies under the test's ``tmp_path``."""

    def test_the_workspace_is_under_tmp_path(self, tmp_path: Path) -> None:
        assert Path(os.environ["SILVASONIC_WORKSPACE_PATH"]).is_relative_to(tmp_path)
        assert "SILVASONIC_RECORDER_WORKSPACE_LOCAL" not in os.environ
        assert "SILVASONIC_WORKER_WORKSPACE_LOCAL" not in os.environ

    def test_a_recorder_spec_mounts_only_tmp_path(self, tmp_path: Path) -> None:
        microphone = SimpleNamespace(
            hardware_id="usb-guard-probe",
            hardware={"usb_serial": "GUARD-0001", "alsa_device": "hw:1,0"},
            workspace_name=None,
        )
        profile = SimpleNamespace(
            slug="guard_probe",
            config={"audio": {"sample_rate_hz": 48000, "channels": 1, "sample_format": "S16LE"}},
        )
        spec = build_recorder_spec(cast(Any, microphone), cast(Any, profile))

        (workspace,) = _workspace_mounts(spec)
        assert workspace.target == "/app/workspace"
        for path in _paths(workspace):
            assert path.is_relative_to(tmp_path), path

    def test_a_worker_spec_mounts_only_tmp_path(
        self, tmp_path: Path, station_db: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        worker = BackgroundWorker(
            name="guardprobe",
            image="localhost/silvasonic_guardprobe:latest",
            memory_limit="64m",
            cpu_limit=0.5,
            oom_score_adj=500,
            needs_recorder_read_access=True,
            needs_own_workspace=True,
        )
        spec = build_worker_spec(worker)

        mounts = _workspace_mounts(spec)
        # Database, recordings, its own workspace
        assert len(mounts) == 3
        for mount in mounts:
            if mount.target == str(DEFAULT_DB_PATH.parent):
                # The Controller's view is the session's database directory
                assert Path(mount.source).is_relative_to(tmp_path)
                assert mount.controller_source == str(station_db.parent)
                assert station_db.is_relative_to(tmp_path_factory.getbasetemp())
                continue
            for path in _paths(mount):
                assert path.is_relative_to(tmp_path), path


@pytest.mark.integration
class TestMountDirGuard:
    """A writable mount outside the pytest temporary directory is refused."""

    def test_a_directory_outside_is_not_made_and_fails_the_test(
        self, mount_dir_guard: _Guard
    ) -> None:
        outside = _probe_outside()
        spec = _spec(MountSpec(source=str(outside), target="/app/workspace"))

        assert ContainerManager._ensure_mount_dirs(spec) is spec
        assert not outside.exists()
        verdict = mount_dir_guard.verdict()
        assert verdict is not None
        assert str(outside) in verdict

        # Taken back, or this test would fail at teardown, as the guard means to
        mount_dir_guard.outside.clear()

    def test_the_controller_path_counts_too(self, tmp_path: Path, mount_dir_guard: _Guard) -> None:
        outside = _probe_outside()
        spec = _spec(
            MountSpec(
                source=str(tmp_path / "host"),
                target="/app/workspace",
                controller_source=str(outside),
            )
        )

        ContainerManager._ensure_mount_dirs(spec)

        assert not outside.exists()
        assert not (tmp_path / "host").exists()
        assert mount_dir_guard.outside == [f"silvasonic-guard-probe: {outside}"]
        mount_dir_guard.outside.clear()

    def test_a_directory_inside_is_made(self, tmp_path: Path, mount_dir_guard: _Guard) -> None:
        inside = tmp_path / "workspace" / "recorder" / "probe"
        spec = _spec(MountSpec(source=str(inside), target="/app/workspace"))

        assert ContainerManager._ensure_mount_dirs(spec) is spec
        assert inside.is_dir()
        assert mount_dir_guard.verdict() is None

    def test_a_read_only_mount_outside_is_left_alone(self, mount_dir_guard: _Guard) -> None:
        """Nothing is made for a read-only mount, so it may name any directory."""
        spec = _spec(MountSpec(source="/usr/share", target="/data/share", read_only=True))

        assert ContainerManager._ensure_mount_dirs(spec) is spec
        assert mount_dir_guard.verdict() is None
