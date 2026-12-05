"""A refused database stops no running container (ADR-0039, ADR-0013).

The update procedure migrates the database while the old stack runs.  From
the commit of the migration on, the old Controller refuses the database it
reads: the desired state is then unknown, and every Recorder and worker it
started must keep running until the new stack takes over.  The same holds
when the new images find a database they refuse.
"""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from silvasonic.controller.reconciler import CycleAbortedError, ReconciliationLoop
from silvasonic.core.database.schema import SCHEMA_VERSION
from silvasonic.core.database.session import (
    SCHEMA_HEALTH_COMPONENT,
    create_station_engine,
    override_engine,
)
from silvasonic.core.health import report_condition

pytestmark = pytest.mark.integration

RUNNING = [
    {"name": "silvasonic-recorder-mic", "labels": {"io.silvasonic.device_id": "mic-01"}},
    {"name": "silvasonic-birdnet", "labels": {"io.silvasonic.owner": "controller"}},
]


@pytest.fixture
async def refused_database(tmp_path: Path, request: pytest.FixtureRequest) -> AsyncIterator[None]:
    """A station database the code refuses, as the engine every session uses."""
    path = tmp_path / "silvasonic.db"
    engine = create_station_engine(path)
    async with engine.begin() as conn:  # built at this code's version
        await conn.exec_driver_sql("SELECT count(*) FROM modules")
    await engine.dispose()

    raw = sqlite3.connect(path, isolation_level=None)
    try:
        raw.execute(request.param)
    finally:
        raw.close()

    engine = create_station_engine(path)
    override_engine(engine)  # the conftest's reset_engine() undoes it
    try:
        yield
    finally:
        await engine.dispose()
        report_condition(SCHEMA_HEALTH_COMPONENT, None)


@pytest.mark.parametrize(
    "refused_database",
    [
        pytest.param(f"PRAGMA user_version = {SCHEMA_VERSION + 1}", id="migrated-under-it"),
        pytest.param("PRAGMA application_id = 0", id="not-the-baseline"),
    ],
    indirect=True,
)
async def test_running_recorders_and_workers_are_left_alone(refused_database: None) -> None:
    """The cycle aborts before it compares: nothing stopped, nothing started."""
    manager = MagicMock()
    manager.list_managed.return_value = RUNNING
    loop = ReconciliationLoop(manager, interval=1.0)

    with pytest.raises(CycleAbortedError):
        await loop._reconcile_once()

    manager.sync_state.assert_not_called()
    manager.stop_and_remove.assert_not_called()
    manager.start.assert_not_called()
