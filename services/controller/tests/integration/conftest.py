"""Shared fixtures for Controller integration tests.

Provides an autouse cleanup fixture that resets DB state around each
test, ensuring parallel-safe execution with ``pytest-xdist``.

With ``-n 4`` each xdist worker gets its **own** session-scoped
``station_db``.  Tests on the same worker share that DB and
run sequentially.  The autouse fixture guarantees a clean slate
between tests so that leftover rows never cause false positives:
after each test for the next one, and before it for what a test of
another directory on the same worker left behind.

Three more autouse fixtures keep every test off the machine's own
directories.  ``_own_workspace`` points the workspace at the test's
``tmp_path``: unset, a spec takes it from ``.env`` (pytest-dotenv fills what
the shell leaves unset) or from ``/mnt/data/workspace``.  ``runtime_dir`` does
the same for the runtime directory.  ``mount_dir_guard`` refuses to make a
mount directory outside the pytest base temporary directory and fails the
test that asked for one.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.core.database.session import create_station_engine
from silvasonic.test_utils.helpers import clean_database

#: The Controller's own view of the workspace, set only in its container;
#: unset, a spec derives it from ``SILVASONIC_WORKSPACE_PATH``.
CONTAINER_ONLY = ("SILVASONIC_WORKER_WORKSPACE_LOCAL",)


@pytest.fixture(scope="session")
def _clean_config_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Provide a clean config directory with tracked defaults/profiles only.

    Excludes any git-ignored developer ``config/defaults.override.yml`` in the
    real checkout so integration tests never read local developer overrides.
    """
    from silvasonic.controller.seeder import _resolve_default_config_dir

    source_dir = _resolve_default_config_dir()
    clean_dir = tmp_path_factory.mktemp("controller-config")
    defaults = source_dir / "defaults.yml"
    if defaults.exists():
        (clean_dir / "defaults.yml").symlink_to(defaults)
    profiles = source_dir / "profiles"
    if profiles.is_dir():
        (clean_dir / "profiles").symlink_to(profiles, target_is_directory=True)
    return clean_dir


@pytest.fixture(autouse=True)
def _isolated_config_dir(_clean_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``SILVASONIC_CONFIG_DIR`` at the clean temp config directory."""
    monkeypatch.setenv("SILVASONIC_CONFIG_DIR", str(_clean_config_dir))
    return _clean_config_dir


@pytest.fixture(autouse=True)
def _own_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the workspace at this test's ``tmp_path``; returns that directory."""
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    monkeypatch.setenv("SILVASONIC_WORKSPACE_PATH", str(workspace))
    monkeypatch.setenv("SILVASONIC_RECORDER_CONFIG_DIR", str(workspace / "config" / "recorder"))
    for variable in CONTAINER_ONLY:
        monkeypatch.delenv(variable, raising=False)
    return workspace


@dataclass
class MountDirGuard:
    """The writable mount directories a test asked for outside ``root``."""

    root: Path
    outside: list[str] = field(default_factory=list)

    def admits(self, spec: Tier2ServiceSpec) -> bool:
        """Whether every directory ``spec``'s writable mounts would make lies under ``root``.

        Both paths of a mount count: the one the Controller makes and the
        one Podman would bind.  The refused ones are recorded.
        """
        refused = [
            path
            for mount in spec.mounts
            if not mount.read_only
            for path in {mount.source, mount.controller_source or mount.source}
            if not Path(path).resolve().is_relative_to(self.root)
        ]
        self.outside.extend(f"{spec.name}: {path}" for path in refused)
        return not refused

    def verdict(self) -> str | None:
        """Why the test fails, or ``None`` when it stayed inside ``root``."""
        if not self.outside:
            return None
        listed = "\n  ".join(self.outside)
        return (
            f"mount directories outside the pytest temporary directory {self.root}:\n"
            f"  {listed}\nSet the paths under tmp_path (conftest.py: _own_workspace, runtime_dir)."
        )


@pytest.fixture(autouse=True)
def mount_dir_guard(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[MountDirGuard]:
    """Make no mount directory outside the pytest base temporary directory.

    A refused spec is passed on unchanged, without its directories made, and
    the test fails at teardown: ``ContainerManager.start`` turns an exception
    into a failed start, so raising here would not fail it.
    """
    guard = MountDirGuard(tmp_path_factory.getbasetemp().resolve())
    make = ContainerManager._ensure_mount_dirs

    def guarded(spec: Tier2ServiceSpec) -> Tier2ServiceSpec:
        return make(spec) if guard.admits(spec) else spec

    monkeypatch.setattr(ContainerManager, "_ensure_mount_dirs", staticmethod(guarded))
    yield guard
    verdict = guard.verdict()
    if verdict is not None:
        pytest.fail(verdict, pytrace=False)


@pytest.fixture(autouse=True)
def runtime_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The station's runtime directory, under this test's ``tmp_path``.

    The Controller makes each Tier 2 container's status subdirectory there
    and mounts it (ADR-0041 §5), so the directory the environment names, as
    the gate sets it, is never written.  The Controller runs on the host
    here: one path for its view and Podman's.
    """
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(runtime))
    monkeypatch.setenv("SILVASONIC_RUNTIME_HOST_PATH", str(runtime))
    return runtime


@pytest.fixture(autouse=True)
async def _clean_db_tables(station_db: Path) -> AsyncIterator[None]:
    """Reset application tables around each test for parallel safety.

    Runs **before and after** every integration test in this directory.
    Truncates all user application tables dynamically so that tests running
    on the same xdist worker with a shared session-scoped database cannot
    interfere with each other.
    """
    from silvasonic.core.database.session import override_engine, reset_engine

    # Point code that builds its own engine at the test database
    os.environ["SILVASONIC_DB_PATH"] = str(station_db)

    # Override engine globally for all code running in this test worker
    engine = create_station_engine(station_db)
    override_engine(engine)

    try:
        await clean_database(station_db)
        yield
    finally:
        reset_engine()
        await engine.dispose()
        await clean_database(station_db)
