"""A refused or unreadable database leaves Recorder configs and worker markers untouched.

During an update or after disk/schema trouble the Controller may refuse the
station database (``PRAGMA user_version`` ahead of this release, wrong
``application_id``) or be unable to open it.  Desired state is then unknown:
``NativeReconciliationLoop._reconcile_once()`` aborts with ``CycleAbortedError``
before touching any existing ``<data_root>/config/recorder/<instance_id>.json``
file or ``<data_root>/config/modules/<worker>.enabled`` marker, so every
running native Recorder keeps recording uninterrupted (ADR-0039, ADR-0042, K-01).
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from silvasonic.controller.native_reconciler import CycleAbortedError, NativeReconciliationLoop
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.worker_markers import WorkerMarkerStore
from silvasonic.core.database.schema import SCHEMA_VERSION
from silvasonic.core.database.session import (
    SCHEMA_HEALTH_COMPONENT,
    create_station_engine,
    override_engine,
)
from silvasonic.core.health import report_condition
from silvasonic.core.schemas.recorder import (
    AlsaDeviceSelector,
    RecorderAudioConfig,
    RecorderConfig,
)

pytestmark = pytest.mark.integration

INSTANCE_ID = "0869-0389-00000000DB01"


def _seed_existing_recorder_config(config_dir: Path) -> Path:
    store = RecorderConfigStore(config_dir)
    cfg = RecorderConfig(
        contract_version=1,
        revision=1,
        instance_id=INSTANCE_ID,
        profile_slug="ultramic_384_evo",
        workspace_name="ultramic-384-evo-db01",
        device=AlsaDeviceSelector(kind="alsa", alsa_device="hw:2,0"),
        audio=RecorderAudioConfig(sample_rate_hz=384_000, channels=1, sample_format="S16LE"),
        output_format="flac",
    )
    store.write_if_changed(cfg)
    return config_dir / f"{INSTANCE_ID}.json"


@pytest.fixture
async def refused_database(tmp_path: Path, request: pytest.FixtureRequest) -> AsyncIterator[None]:
    """A station database the Controller refuses or cannot read."""
    path = tmp_path / "silvasonic.db"
    engine = create_station_engine(path)
    async with engine.begin() as conn:  # built at this code's version
        await conn.exec_driver_sql("SELECT count(*) FROM modules")
    await engine.dispose()

    mode: str = request.param
    chmod_applied = False
    if mode == "chmod-000":
        path.chmod(0o000)
        chmod_applied = True
    else:
        raw = sqlite3.connect(path, isolation_level=None)
        try:
            raw.execute(mode)
        finally:
            raw.close()

    engine = create_station_engine(path)
    override_engine(engine)  # the conftest's reset_engine() undoes it
    try:
        yield
    finally:
        await engine.dispose()
        if chmod_applied:
            path.chmod(0o644)
        report_condition(SCHEMA_HEALTH_COMPONENT, None)


@pytest.mark.parametrize(
    "refused_database",
    [
        pytest.param(f"PRAGMA user_version = {SCHEMA_VERSION + 1}", id="migrated-under-it"),
        pytest.param("PRAGMA application_id = 0", id="not-the-baseline"),
        pytest.param("chmod-000", id="unreadable-database"),
    ],
    indirect=True,
)
async def test_running_recorders_and_workers_are_left_alone(
    refused_database: None,
    tmp_path: Path,
    runtime_dir: Path,
) -> None:
    """The cycle aborts before touching Recorder config files or worker markers."""
    if os.geteuid() == 0:  # pragma: no cover — sandbox is non-root
        pytest.skip("root bypasses chmod 0o000")

    data_root = tmp_path / "station-data"
    config_dir = data_root / "config" / "recorder"
    markers_dir = data_root / "config" / "modules"

    cfg_path = _seed_existing_recorder_config(config_dir)
    marker_store = WorkerMarkerStore(markers_dir)
    marker_store.sync(["birdnet"])
    marker_path = markers_dir / "birdnet.enabled"

    cfg_bytes = cfg_path.read_bytes()
    cfg_stat = cfg_path.stat()
    marker_bytes = marker_path.read_bytes()
    marker_stat = marker_path.stat()

    loop = NativeReconciliationLoop(
        recorder_config_dir=config_dir,
        recorder_dir=data_root / "recorder",
        worker_markers_dir=markers_dir,
        runtime_path=runtime_dir,
        interval=1.0,
    )

    with pytest.raises(CycleAbortedError):
        await loop._reconcile_once()

    assert cfg_path.is_file()
    assert cfg_path.read_bytes() == cfg_bytes
    assert cfg_path.stat().st_ino == cfg_stat.st_ino
    assert cfg_path.stat().st_mtime_ns == cfg_stat.st_mtime_ns

    assert marker_path.is_file()
    assert marker_path.read_bytes() == marker_bytes
    assert marker_path.stat().st_ino == marker_stat.st_ino
    assert marker_path.stat().st_mtime_ns == marker_stat.st_mtime_ns
