"""Shared fixtures for Controller integration tests.

Provides an autouse cleanup fixture that resets DB state around each
test, ensuring parallel-safe execution with ``pytest-xdist``.

With ``-n 4`` each xdist worker gets its **own** session-scoped
``station_db``.  Tests on the same worker share that DB and
run sequentially.  The autouse fixture guarantees a clean slate
between tests so that leftover rows never cause false positives:
after each test for the next one, and before it for what a test of
another directory on the same worker left behind.

Autouse fixtures also keep every test off the machine's own
directories: ``_own_workspace`` points ``SILVASONIC_DATA_ROOT`` /
``SILVASONIC_RECORDER_CONFIG_DIR`` at the test's ``tmp_path``, and
``runtime_dir`` does the same for ``SILVASONIC_RUNTIME_PATH``.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from silvasonic.core.database.session import create_station_engine
from silvasonic.test_utils.helpers import clean_database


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
    monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(workspace))
    monkeypatch.setenv("SILVASONIC_RECORDER_CONFIG_DIR", str(workspace / "config" / "recorder"))
    return workspace


@pytest.fixture(autouse=True)
def runtime_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The station's runtime directory, under this test's ``tmp_path``."""
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(runtime))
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
