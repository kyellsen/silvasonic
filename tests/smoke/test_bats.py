"""Smoke tests — the bat worker's image starts, gets ready and stops cleanly.

The module ``bats`` is seeded switched off, so no station starts the worker
unasked; the ``bats_container`` fixture starts the image itself, on an empty
station database. Ready means the model in the image opened, passed its
self-test and was registered (``bats.model_ready``): ``/healthy`` alone is
already ``ok`` while the model loads. No recording is offered; what the
worker makes of one is the system tier's (``tests/system/test_bats_*.py``).
"""

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from redis import Redis
from silvasonic.bats.model import MODEL_INFO
from silvasonic.test_utils.helpers import wait_for_log
from testcontainers.core.container import DockerContainer

#: Opening the model and its self-test take a few seconds on the workstation.
READY_TIMEOUT_S = 60.0

#: Seconds a stop waits for the exit before it kills; Podman's default.
STOP_GRACE_S = 10

#: Log events of a start that went wrong, or of a loop that failed.
_FAILURE_EVENTS = ("bats.init_failed", "bats.init_retry", "bats.db_cycle_failed", "Traceback")


def _logs(container: DockerContainer) -> str:
    stdout, stderr = container.get_logs()
    return (stdout or b"").decode(errors="replace") + (stderr or b"").decode(errors="replace")


def _wait_ready(container: DockerContainer) -> None:
    wait_for_log(container, "bats.model_ready", timeout=READY_TIMEOUT_S)


def _heartbeat_with_model(
    redis_container: DockerContainer, timeout: float = 30.0
) -> dict[str, Any]:
    """The first heartbeat that names the model; earlier ones are sent while it loads."""
    client = Redis(
        host=redis_container.get_container_host_ip(),
        port=int(redis_container.get_exposed_port(6379)),
        decode_responses=True,
    )
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = client.get("silvasonic:status:bats")
            if raw is not None:
                payload = json.loads(str(raw))
                if payload["meta"].get("model"):
                    return payload
            time.sleep(1)
    finally:
        client.close()
    msg = f"no bats heartbeat naming the model within {timeout}s"
    raise TimeoutError(msg)


@pytest.mark.smoke
class TestBatsWorker:
    """The image a station would start once the module is switched on."""

    def test_ready_and_healthy(self, bats_container: DockerContainer, database_dir: Path) -> None:
        """The model opens, its row is registered, and /healthy reports the worker idle."""
        _wait_ready(bats_container)

        host = bats_container.get_container_host_ip()
        port = int(bats_container.get_exposed_port(9500))
        resp = httpx.get(f"http://{host}:{port}/healthy", timeout=5.0)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        component = body["components"]["bats"]
        assert component["healthy"] is True
        assert component["details"] in {"idle", "polling"}

        con = sqlite3.connect(f"file:{database_dir / 'silvasonic.db'}?mode=ro", uri=True)
        try:
            rows = con.execute("SELECT id FROM analysis_models WHERE analyzer = 'bats'").fetchall()
        finally:
            con.close()
        assert rows == [(MODEL_INFO.id,)]

        failures = [
            line
            for line in _logs(bats_container).splitlines()
            if any(event in line for event in _FAILURE_EVENTS)
        ]
        assert not failures, "\n".join(failures)

    def test_heartbeat_names_the_model(
        self, bats_container: DockerContainer, redis_container_smoke: DockerContainer
    ) -> None:
        """The heartbeat carries the model's provenance and the analysis counters."""
        _wait_ready(bats_container)
        payload = _heartbeat_with_model(redis_container_smoke)

        assert payload["service"] == "bats"
        assert payload["instance_id"] == "bats"
        assert payload["health"]["status"] == "ok"
        assert payload["meta"]["model"]["id"] == MODEL_INFO.id
        assert payload["meta"]["model"]["weights_sha256"] == MODEL_INFO.weights_sha256
        for counter in ("backlog_pending", "total_analyzed", "total_detections", "total_errors"):
            assert counter in payload["meta"]["analysis"]

    def test_stops_cleanly_on_sigterm(self, bats_container: DockerContainer) -> None:
        """A stop ends the ready worker with exit code 0, before the grace runs out.

        The fixture's teardown removes the container by force; this test sends
        the SIGTERM a station's stop sends and reads the exit code.
        """
        _wait_ready(bats_container)
        wrapped = bats_container.get_wrapped_container()

        started = time.monotonic()
        wrapped.stop(timeout=STOP_GRACE_S)
        took = time.monotonic() - started
        wrapped.reload()
        attrs = wrapped.attrs
        assert attrs is not None
        state = attrs["State"]

        assert state["Status"] == "exited", state
        assert state["ExitCode"] == 0, f"exit code {state['ExitCode']} after {took:.1f} s"
        assert not state.get("OOMKilled"), state
