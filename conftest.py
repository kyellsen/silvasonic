"""Root conftest.py — re-exports shared test-utils fixtures for all test paths.

pytest automatically discovers this file at the project root, making the
session-scoped fixtures available to every test in ``testpaths``
(packages/*, services/*, tests/*) without explicit imports.
"""

import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

# Fails the integration test that leaves an aiosqlite connection open.
pytest_plugins = ["silvasonic.test_utils.connection_leaks"]


def _probe_ansible_playbook_header(config: pytest.Config) -> str:
    """Return a single-line summary of the ``ansible-playbook`` engine on ``PATH``."""
    binary = shutil.which("ansible-playbook")
    if binary is None:
        return "ansible-playbook: not on PATH"

    tmp_factory = getattr(config, "_tmp_path_factory", None)
    if tmp_factory is None:
        return f"ansible-playbook: {binary} (no tmp_path_factory for version probe)"

    work = Path(tmp_factory.mktemp("ansible-ver"))
    home = work / "h"
    local_tmp = work / "l"
    remote_tmp = work / "r"
    for directory in (home, local_tmp, remote_tmp):
        directory.mkdir(parents=True, exist_ok=True)
    cfg = work / "ansible.cfg"
    cfg.write_text("[defaults]\n", encoding="utf-8")

    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "LC_ALL": os.environ.get("LC_ALL") or os.environ.get("LANG") or "C.UTF-8",
        "ANSIBLE_CONFIG": str(cfg),
        "ANSIBLE_HOME": str(home),
        "ANSIBLE_LOCAL_TEMP": str(local_tmp),
        "ANSIBLE_REMOTE_TEMP": str(remote_tmp),
    }
    try:
        proc = subprocess.run(
            [binary, "--version"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"ansible-playbook: version probe failed ({exc})"

    stdout_lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    stderr_lines = [line.strip() for line in proc.stderr.splitlines() if line.strip()]
    if proc.returncode != 0 or not stdout_lines:
        detail = (
            stderr_lines[-1]
            if stderr_lines
            else (stdout_lines[-1] if stdout_lines else "no output")
        )
        return f"ansible-playbook: version probe failed (exit {proc.returncode}: {detail})"

    header = stdout_lines[0]
    py_ver = next(
        (
            line.split("=", 1)[1].strip().split()[0]
            for line in stdout_lines[1:]
            if line.lower().startswith("python version") and "=" in line
        ),
        None,
    )
    if py_ver:
        return f"ansible-playbook: {header} (Python {py_ver})"
    return f"ansible-playbook: {header}"


def pytest_report_header(config: pytest.Config) -> list[str]:
    """Print the ``ansible-playbook`` engine version once in the test session header."""
    if hasattr(config, "workerinput"):
        return []
    return [_probe_ansible_playbook_header(config)]


def _delegate_container_fixture(name: str, *args: Any, **kwargs: Any) -> Iterator[Any]:
    """Lazily import and delegate to ``silvasonic.test_utils.containers.<name>``.

    Keeps ``silvasonic.test_utils.containers`` as the single source of truth
    without pulling ``testcontainers`` / ``docker`` / ``redis`` into unit-test
    workers at ``conftest.py`` load time.
    """
    import importlib
    import inspect

    containers = importlib.import_module("silvasonic.test_utils.containers")
    fixture_fn = inspect.unwrap(getattr(containers, name))
    yield from fixture_fn(*args, **kwargs)


@pytest.fixture(scope="session")
def shared_network() -> Iterator[Any]:
    """Provide a shared Docker/Podman network for inter-container communication."""
    yield from _delegate_container_fixture("shared_network")


@pytest.fixture(scope="session")
def station_db(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Provide a session-scoped station database file (SQLite, ADR-0037)."""
    yield from _delegate_container_fixture("station_db", tmp_path_factory)


@pytest.fixture(scope="session")
def redis_container(shared_network: Any) -> Iterator[Any]:
    """Provide a session-scoped Redis container on the shared network."""
    yield from _delegate_container_fixture("redis_container", shared_network)


@pytest.fixture
async def _dispose_default_database_engine_async() -> AsyncIterator[None]:
    """Close the cached default engine after an integration test.

    Code under test opens it from ``SILVASONIC_DB_PATH``; its aiosqlite
    connections must close before the test's event loop does.
    """
    yield
    from silvasonic.core.database.session import dispose_default_engine

    await dispose_default_engine()


@pytest.fixture(autouse=True)
def _close_default_database_engine(request: pytest.FixtureRequest) -> None:
    """Attach async default-engine teardown only to integration tests.

    Kept synchronous so unit tests do not trigger pytest-asyncio's
    ``_function_scoped_runner`` event loop on every synchronous test.
    """
    if request.node.get_closest_marker("integration") is not None:
        request.getfixturevalue("_dispose_default_database_engine_async")


@dataclass
class _DefaultDatabaseGuard:
    """The database path no unit test may connect to, and how often one did."""

    path: Path | None = None
    connects: int = 0


@pytest.fixture(scope="session", autouse=True)
def _default_database_guard() -> Iterator[_DefaultDatabaseGuard]:
    """Refuse every SQLAlchemy connection to the guarded path, and count it."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    guard = _DefaultDatabaseGuard()

    def refuse(
        _dialect: object, _record: object, cargs: list[object], cparams: dict[str, object]
    ) -> None:
        targets = [*cargs, cparams.get("database")]
        if guard.path is not None and any(
            isinstance(target, str) and Path(target) == guard.path for target in targets
        ):
            guard.connects += 1
            msg = "a unit test must not connect to the station database of the environment"
            raise RuntimeError(msg)

    event.listen(Engine, "do_connect", refuse)
    yield guard
    event.remove(Engine, "do_connect", refuse)


@pytest.fixture(autouse=True)
def _no_runtime_directory_from_the_environment(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clear the runtime directory variables for unit and integration tests.

    ``SILVASONIC_RUNTIME_PATH`` and ``SILVASONIC_RUNTIME_HOST_PATH`` name the
    station's status-file directory (ADR-0041).  Where the shell or the gate
    exports them, a Controller spec gains a runtime mount the test did not
    ask for, and a service under test writes its ``status.json`` into the
    real directory.  A test that needs them sets them itself; system, smoke
    and end-to-end tests run against the environment on purpose.
    """
    if not any(request.node.get_closest_marker(tier) for tier in ("unit", "integration")):
        return
    monkeypatch.delenv("SILVASONIC_RUNTIME_PATH", raising=False)
    monkeypatch.delenv("SILVASONIC_RUNTIME_HOST_PATH", raising=False)


@pytest.fixture(autouse=True)
def _no_station_database_in_unit_tests(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    _default_database_guard: _DefaultDatabaseGuard,
) -> Iterator[None]:
    """Fail a unit test that connects to the database the environment names.

    Code under test opens the default engine on ``SILVASONIC_DB_PATH``, or
    on ``/data/database/silvasonic.db`` without it.  Where that file exists
    (a station, a ``.env`` that names one) a unit test would read and write
    a real database; where it does not, the code under test usually catches
    the failed connection and the test stays green.  So every unit test gets
    a path that cannot exist, and a connection to it fails the test at
    teardown, whatever caught the error.  An engine a test builds on a file
    of its own, or injects with ``override_engine``, is not affected.
    """
    if request.node.get_closest_marker("unit") is None:
        yield
        return

    from silvasonic.core.database import session

    guard = _default_database_guard
    missing = tmp_path_factory.getbasetemp() / "no-database-in-unit-tests" / "silvasonic.db"
    monkeypatch.setenv("SILVASONIC_DB_PATH", str(missing))
    # The default engine is cached: one from an earlier test names another path.
    session._get_engine.cache_clear()
    session._get_session_factory.cache_clear()
    guard.path, guard.connects = missing, 0
    yield
    guard.path = None
    session._get_engine.cache_clear()
    session._get_session_factory.cache_clear()
    if guard.connects:
        pytest.fail(
            f"The test connected to the default database engine {guard.connects} time(s). "
            "A unit test has no database: fake the call that opens the session, "
            "or make it an integration test with a database of its own."
        )
