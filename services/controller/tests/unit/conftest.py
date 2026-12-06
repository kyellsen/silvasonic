"""Fixtures for every unit test of the Controller."""

import threading
import time
from collections.abc import Iterator

import pytest

# How long a log reader may take to end after its test.  A cancelled follow
# wakes its reader at once (the socket is shut down), so the thread ends within
# milliseconds; the budget is a net for ten xdist workers on a loaded machine.
READER_EXIT_BUDGET_S = 5.0


def _live_readers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("logfwd-") and t.is_alive()]


@pytest.fixture(autouse=True)
def no_log_reader_outlives_its_test() -> Iterator[None]:
    """Wait for every log reader a test started; fail that test if one lives on.

    A test that cancels a follow and returns at once leaves its reader thread
    ending in the background.  Without this wait, the next test in the same
    xdist worker counted it among its own readers.  A reader that does not end
    within the budget is a leak of the test that started it, and is reported
    there, in its teardown.
    """
    yield
    deadline = time.monotonic() + READER_EXIT_BUDGET_S
    for thread in _live_readers():
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    left = sorted(t.name for t in _live_readers())
    assert not left, f"log reader threads still alive after the test: {left}"
