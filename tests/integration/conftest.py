"""Shared fixtures for cross-cutting integration tests.

Re-exports session-scoped container fixtures from ``silvasonic-test-utils``
and provides an autouse DB cleanup fixture, run around each test, for
parallel-safe execution with ``pytest-xdist``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
from silvasonic.test_utils.containers import redis_container as redis_container
from silvasonic.test_utils.containers import shared_network as shared_network
from silvasonic.test_utils.containers import station_db as station_db
from silvasonic.test_utils.helpers import clean_database


@pytest.fixture(autouse=True)
def _clean_db_tables(station_db: Path) -> Iterator[None]:
    """Reset application tables around each test for parallel safety.

    Runs **before and after** every integration test in this directory.
    Truncates all user application tables dynamically so that tests running
    on the same xdist worker with a shared session-scoped database cannot
    interfere with each other: after a test for the next one, before it for
    what a test of another directory left behind.
    """
    asyncio.get_event_loop().run_until_complete(clean_database(station_db))
    yield
    asyncio.get_event_loop().run_until_complete(clean_database(station_db))
