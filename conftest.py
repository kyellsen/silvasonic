"""Root conftest.py — re-exports shared test-utils fixtures for all test paths.

pytest automatically discovers this file at the project root, making the
session-scoped fixtures available to every test in ``testpaths``
(packages/*, services/*, tests/*) without explicit imports.
"""

from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

# Fails the integration test that leaves an aiosqlite connection open.
pytest_plugins = ["silvasonic.test_utils.connection_leaks"]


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


def _is_unit_path(arg: str) -> bool:
    """Whether a pytest CLI path argument targets a ``tests/unit`` directory."""
    parts = Path(arg.split("::", 1)[0]).parts
    return any(parts[i : i + 2] == ("tests", "unit") for i in range(len(parts) - 1))


def _is_unit_only_run(config: pytest.Config) -> bool:
    """Whether pytest was invoked for unit tests only."""
    markexpr = (getattr(config.option, "markexpr", "") or "").strip()
    if markexpr == "unit":
        return True
    if markexpr:
        return False
    args = getattr(config, "args", ())
    return bool(args) and all(_is_unit_path(str(arg)) for arg in args)


def pytest_report_header(config: pytest.Config | None = None) -> str | None:
    """The host's FFmpeg, which tests that need some FFmpeg run with.

    It differs between a developer machine and the GitHub runner; a statement
    about FFmpeg's behaviour is tested with the image's (testing.md §4).
    Skipped on unit-only runs so no subprocess is spawned needlessly.
    """
    if config is not None and _is_unit_only_run(config):
        return None

    import shutil
    import subprocess

    binary = shutil.which("ffmpeg")
    if binary is None:
        return "ffmpeg: none on this host"
    try:
        shown = subprocess.run(
            [binary, "-version"], capture_output=True, text=True, timeout=10, check=False
        )
        version = shown.stdout.splitlines()[0]
    except OSError, subprocess.SubprocessError, IndexError:
        version = "its version could not be read"
    return f"ffmpeg: {version} ({binary})"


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
