"""Fail the integration test that leaves an aiosqlite connection open.

An aiosqlite connection belongs to the event loop that opened it. A test that
drops one without closing it (an engine never disposed, or disposed with the
synchronous ``sync_engine.dispose()``) passes, and the garbage collector
closes the connection later, during some other test: its worker thread then
reports to a loop that is long closed, and pytest pins a
``PytestUnhandledThreadExceptionWarning`` on that other, innocent test (run
34, 2026-12-06).

This plugin remembers which test, file and line created each connection.
After every integration test's teardown it collects the young generations,
and a connection collected while still open fails that teardown, naming the
test that created it. One that survived into the old generation is found by a
full collection after the process's last test, whose teardown then fails with
the same origin. The root ``conftest.py`` loads it with ``pytest_plugins``.

The cost is one collection of the young generations per integration test and
one full collection at the end; the terminal summary says how long they took.
"""

from __future__ import annotations

import gc
import os
import time
import traceback
from collections.abc import Generator
from typing import Any

import aiosqlite.core
import pytest

#: Where a connection was created: the test, and the deepest test-file frame.
_ORIGIN = "_silvasonic_origin"

#: The test running now, as ``path:line (node id)``; None outside a test.
_current: list[str | None] = [None]

#: Connections collected while open since the last check, by origin.
_leaked: list[str] = []

#: Seconds the checks took, and how many ran.
_cost: list[float] = [0.0, 0.0]

#: The oldest generation a per-test check collects (``gc.collect(YOUNG)``).
YOUNG = 1


def _test_frame() -> str | None:
    """The innermost frame of a test file on the stack, as ``path:line``.

    SQLAlchemy opens aiosqlite connections inside a greenlet, whose stack ends
    above the test; then the test's own location is all there is.
    """
    for frame in reversed(traceback.extract_stack()):
        name = os.path.basename(frame.filename)
        if name.startswith("test_") or name == "conftest.py":
            return f"{frame.filename}:{frame.lineno}"
    return None


def install() -> None:
    """Record every aiosqlite connection's origin, and each one collected open.

    Idempotent: the class is patched once per process.
    """
    connection = aiosqlite.core.Connection
    if getattr(connection, "_silvasonic_leak_guard", False):
        return
    original_init = connection.__init__
    original_del = connection.__del__

    def patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        frame = _test_frame()
        origin = _current[0] or "outside any test"
        setattr(self, _ORIGIN, f"{origin}, opened at {frame}" if frame else origin)

    def patched_del(self: Any) -> None:
        if self._connection is not None:
            _leaked.append(getattr(self, _ORIGIN, "an unknown test"))
        original_del(self)

    setattr(connection, "__init__", patched_init)  # noqa: B010 - patching the class
    setattr(connection, "__del__", patched_del)  # noqa: B010
    setattr(connection, "_silvasonic_leak_guard", True)  # noqa: B010


def collect_leaks(*, full: bool = False) -> list[str]:
    """Collect garbage; return the origins of connections found open, and forget them.

    The young generations hold what the test just dropped and cost little; a
    full collection costs about a quarter of a second on the integration
    suite's heap, so it runs once, after a process's last test.
    """
    started = time.perf_counter()
    gc.collect(2 if full else YOUNG)
    _cost[0] += time.perf_counter() - started
    _cost[1] += 1
    found = list(_leaked)
    _leaked.clear()
    return found


def leak_message(found: list[str]) -> str:
    """Why the teardown fails, one line per leaked connection."""
    lines = "\n".join(f"  - created in {origin}" for origin in found)
    return (
        f"{len(found)} aiosqlite connection(s) were left open and collected as garbage:\n"
        f"{lines}\n"
        "Close what the test opened before its event loop closes: "
        "`await engine.dispose()` (not `engine.sync_engine.dispose()`), "
        "or `await dispose_default_engine()` for the engine behind `get_session`."
    )


def pytest_configure(config: pytest.Config) -> None:
    """Patch aiosqlite before the first test opens a connection."""
    install()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None]:
    """Name the running test as the origin of what it opens, fixtures included."""
    path, line, _ = item.location
    _current[0] = f"{path}:{(line or 0) + 1} ({item.nodeid})"
    try:
        return (yield)
    finally:
        _current[0] = None


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None]:
    """After an integration test's fixtures are gone, fail it for an open connection.

    A connection that survived into the old generation is found by the full
    collection after the process's last test; its origin still names the
    test that opened it.
    """
    result = yield
    last = nextitem is None and _cost[1] > 0
    if item.get_closest_marker("integration") is not None or last:
        found = collect_leaks(full=last)
        if found:
            pytest.fail(leak_message(found), pytrace=False)
    return result


def pytest_terminal_summary(terminalreporter: Any) -> None:
    """How long the checks took (a pytest-xdist worker prints nothing here)."""
    seconds, checks = _cost
    if checks:
        terminalreporter.write_line(
            f"aiosqlite leak guard: {int(checks)} checks, {seconds:.2f} s in gc.collect()"
        )
