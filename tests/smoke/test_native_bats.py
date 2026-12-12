"""Native smoke tests — the bat worker starts with its activation marker, loads BSG-BAT, and stops.

Replaces the containerised ``tests/smoke/test_bats.py`` using
:class:`~silvasonic.test_utils.process_harness.NativeStationHarness` with zero
Podman and zero Redis.  Skips cleanly when verified BSG-BAT weights are absent
while ``SILVASONIC_REQUIRE_NATIVE_TOOLS`` is unset.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest
from silvasonic.bats.model import MODEL_FILE, MODEL_INFO
from silvasonic.test_utils.process_harness import (
    ManagedProcess,
    NativeStationHarness,
    listening_tcp_ports,
    require_native_tool_or_skip,
)
from silvasonic.test_utils.process_harness import (
    native_station as native_station,
)

#: Opening BSG-BAT and running its self-test take a few seconds on a workstation.
READY_TIMEOUT_S = 60.0

#: Seconds SIGTERM waits for orderly exit before escalating.
STOP_GRACE_S = 10.0

#: Log events of a start that went wrong, or of a loop that failed.
_FAILURE_EVENTS = ("bats.init_failed", "bats.init_retry", "bats.db_cycle_failed", "Traceback")


def _resolve_bats_model_dir() -> Path | None:
    """Locate a directory containing ``bsgbat_v0.21_r1.onnx`` from ``SILVASONIC_*`` env vars."""
    explicit = os.environ.get("SILVASONIC_BATS_MODEL_DIR", "").strip()
    if explicit:
        candidate = Path(explicit)
        if (candidate / MODEL_FILE).is_file():
            return candidate

    models_root = os.environ.get("SILVASONIC_MODELS_DIR", "").strip()
    if models_root:
        root = Path(models_root)
        for candidate in (root / "bats", root):
            if (candidate / MODEL_FILE).is_file():
                return candidate
    return None


def _require_bats_model_dir() -> Path:
    """Return the verified BSG-BAT model directory, or skip/fail when absent."""
    model_dir = _resolve_bats_model_dir()
    if model_dir is None:
        require_native_tool_or_skip(
            f"BSG-BAT weights ({MODEL_FILE}) not found via SILVASONIC_MODELS_DIR or "
            "SILVASONIC_BATS_MODEL_DIR; skipping native bats smoke test"
        )
    return model_dir


def _wait_for_model_ready(proc: ManagedProcess, *, timeout: float = READY_TIMEOUT_S) -> None:
    """Poll the bats stdout/stderr logs until ``bats.model_ready`` is emitted."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        combined = proc.stdout_text() + proc.stderr_text()
        if "bats.model_ready" in combined:
            return
        if (rc := proc.returncode) is not None:
            pytest.fail(
                f"Native bats exited early (rc={rc}) before bats.model_ready:\n{proc.logs()}"
            )
        time.sleep(0.1)
    pytest.fail(f"Native bats did not log bats.model_ready within {timeout:.1f}s:\n{proc.logs()}")


@pytest.mark.smoke
class TestNativeBatsWorker:
    """Native bat worker with activation marker, status.json provenance, and clean SIGTERM."""

    def test_ready_heartbeat_and_clean_sigterm(self, native_station: NativeStationHarness) -> None:
        """BSG-BAT opens, registers its model row, reports model provenance, and stops cleanly."""
        model_dir = _require_bats_model_dir()

        native_station.migrate_database()
        native_station.enable_worker_marker("bats")
        proc = native_station.start_service(
            "bats",
            extra_env={
                "SILVASONIC_HEARTBEAT_INTERVAL_S": "1.0",
                "SILVASONIC_BATS_MODEL_DIR": str(model_dir),
            },
        )
        assert proc.has_notified("READY=1")
        assert listening_tcp_ports(proc.pid) == set()

        _wait_for_model_ready(proc, timeout=READY_TIMEOUT_S)

        beat = proc.wait_for_status(
            timeout=30.0,
            predicate=lambda b: bool(b.meta.get("model")),
        )
        assert beat.timestamp > 0
        assert abs(time.time() - beat.timestamp) <= 15.0
        assert beat.service == "bats"
        assert beat.instance_id == "bats"
        assert beat.health["status"] == "ok"
        assert beat.version == native_station.release_version
        component = beat.health["components"]["bats"]
        assert component["healthy"] is True
        assert component["details"] in {"idle", "polling"}

        model_meta = beat.meta["model"]
        assert model_meta["id"] == MODEL_INFO.id
        assert model_meta["weights_sha256"] == MODEL_INFO.weights_sha256
        for counter in ("backlog_pending", "total_analyzed", "total_detections", "total_errors"):
            assert counter in beat.meta["analysis"]

        con = sqlite3.connect(f"file:{native_station.database_path}?mode=ro", uri=True)
        try:
            rows = con.execute("SELECT id FROM analysis_models WHERE analyzer = 'bats'").fetchall()
        finally:
            con.close()
        assert rows == [(MODEL_INFO.id,)]

        combined_logs = proc.stdout_text() + proc.stderr_text()
        failures = [
            line
            for line in combined_logs.splitlines()
            if any(event in line for event in _FAILURE_EVENTS)
        ]
        assert not failures, "\n".join(failures)

        started_stop = time.monotonic()
        rc = proc.stop(timeout=STOP_GRACE_S)
        took = time.monotonic() - started_stop
        assert rc == 0, f"bats exit code {rc} after {took:.1f}s:\n{proc.logs()}"
        assert proc.has_notified("STOPPING=1")
