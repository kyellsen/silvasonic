"""System test: the Recorder logs JSON and its lines reach the API structured.

The Controller starts every Tier 2 container with
``SILVASONIC_DEVELOPMENT_MODE=false`` (``TIER2_DEVELOPMENT_MODE``), so
structlog renders JSON instead of console text.  This test runs the Recorder
image that way, with the synthetic source, and follows it with the real
``LogForwarder`` through the host's Podman socket into a Redis of its own.
Each published message then goes through the API's ``parse_payload``, as the
log stream does.  What must hold:

*   The Recorder records as before: segments in both streams, an empty
    buffer and exit code 0 after SIGTERM.
*   Its output is JSON, and its lines arrive with their structlog level,
    not as ``raw`` text, with the keys it logged in ``fields``.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
import redis.asyncio as aioredis
from silvasonic.api.logs import parse_payload
from silvasonic.controller.container_spec import TIER2_DEVELOPMENT_MODE
from silvasonic.controller.log_forwarder import LOGS_CHANNEL, LogForwarder
from silvasonic.controller.podman_client import SilvasonicPodmanClient
from silvasonic.core.schemas import api as v1

from ._system_helpers import (
    PODMAN_CLI_TIMEOUT_S,
    list_audio_segments,
    make_recorder_env,
    podman_logs,
    podman_run,
    podman_stop_rm,
)
from .conftest import PODMAN_SOCKET, RECORDER_IMAGE, SOCKET_AVAILABLE, require_recorder_image

pytestmark = [
    pytest.mark.system,
    pytest.mark.skipif(
        not SOCKET_AVAILABLE,
        reason=f"Podman socket not found at {PODMAN_SOCKET}",
    ),
]

SEGMENT_S = 2
SEGMENTS_BEFORE_STOP = 2
STRUCTLOG_LEVELS = {"debug", "info", "warning", "error", "critical"}
# The keys the API sets itself; anything beside them was logged by the Recorder.
ROUTING_FIELDS = {"service", "instance_id", "container_name", "logger"}


class _OwnContainers:
    """The Podman client, listing only this test's containers as managed.

    The forwarder lists ``io.silvasonic.owner=controller``; on a machine with a
    running station that would follow its containers too.
    """

    def __init__(self, client: SilvasonicPodmanClient, owner: str) -> None:
        self._client = client
        self._owner = owner

    @property
    def is_connected(self) -> bool:
        return self._client.is_connected

    @property
    def containers(self) -> Any:
        return self._client.containers

    def list_managed_containers(self) -> list[dict[str, object]]:
        return self._client.list_managed_containers(self._owner)


async def _forward_until(
    client: _OwnContainers,
    redis_port: int,
    container: str,
    done: Any,
    timeout: float,
) -> list[bytes]:
    """Run the forwarder and collect this container's messages until ``done()``."""
    redis = aioredis.from_url(f"redis://127.0.0.1:{redis_port}/0")
    pubsub = redis.pubsub()
    await pubsub.subscribe(LOGS_CHANNEL)
    forwarder = asyncio.create_task(
        LogForwarder(client, redis_url=f"redis://127.0.0.1:{redis_port}/0", poll_interval=0.5).run()
    )
    messages: list[bytes] = []
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.5)
            if message is not None:
                data = message["data"]
                if json.loads(data).get("container_name") == container:
                    messages.append(data)
            if done(messages):
                break
    finally:
        forwarder.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await forwarder
        await pubsub.aclose()
        await redis.aclose()
    return messages


def _structured(lines: list[v1.LogLine]) -> list[v1.LogLine]:
    return [line for line in lines if not line.fields.get("raw")]


def _exit_code(name: str) -> int:
    result = subprocess.run(
        ["podman", "inspect", "--format", "{{.State.ExitCode}}", name],
        capture_output=True,
        text=True,
        timeout=PODMAN_CLI_TIMEOUT_S,
    )
    return int(result.stdout.strip())


class TestRecorderJsonLogs:
    """The Recorder as the Controller starts it, followed by the forwarder."""

    @pytest.mark.timeout(180)
    def test_recorder_records_and_its_lines_arrive_structured(
        self,
        system_redis: tuple[str, int, str],
        system_network: str,
        tmp_path: Path,
        run_id: str,
    ) -> None:
        """Record, forward, SIGTERM; then check the segments and the lines."""
        require_recorder_image()
        assert TIER2_DEVELOPMENT_MODE == "false"
        _, redis_port, _ = system_redis
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True)
        workspace.chmod(0o777)
        raw_dir = workspace / "data" / "raw"
        processed_dir = workspace / "data" / "processed"
        name = f"silvasonic-recorder-jsonlogs-{run_id}"
        owner = f"controller-test-jsonlogs-{run_id}"

        env = make_recorder_env()
        env["SILVASONIC_DEVELOPMENT_MODE"] = TIER2_DEVELOPMENT_MODE
        env["SILVASONIC_RECORDER_CONFIG_JSON"] = json.dumps(
            {
                "audio": {"sample_rate_hz": 48_000, "channels": 1, "sample_format": "S16LE"},
                "stream": {
                    "raw_enabled": True,
                    "processed_enabled": True,
                    "segment_duration_s": SEGMENT_S,
                },
            }
        )
        labels = {
            "io.silvasonic.owner": owner,
            "io.silvasonic.service": "recorder",
            "io.silvasonic.device_id": f"mic-{run_id}",
        }

        def recorded_and_structured(messages: list[bytes]) -> bool:
            now = datetime.datetime.now(datetime.UTC)
            lines = [line for data in messages if (line := parse_payload(data, now)) is not None]
            return (
                len(list_audio_segments(raw_dir)) >= SEGMENTS_BEFORE_STOP
                and len(_structured(lines)) >= 3
            )

        client = SilvasonicPodmanClient(socket_path=PODMAN_SOCKET, max_retries=2, retry_delay=0.5)
        client.connect()
        try:
            podman_run(
                name,
                RECORDER_IMAGE,
                env=env,
                labels=labels,
                volumes=[f"{workspace}:/app/workspace:z"],
                network=system_network,
            )
            messages = asyncio.run(
                _forward_until(
                    _OwnContainers(client, owner),
                    redis_port,
                    name,
                    recorded_and_structured,
                    timeout=SEGMENT_S * SEGMENTS_BEFORE_STOP + 60,
                )
            )
            stop = subprocess.run(
                ["podman", "stop", "--time", "20", name],
                capture_output=True,
                text=True,
                timeout=20 + PODMAN_CLI_TIMEOUT_S,
            )
            assert stop.returncode == 0, stop.stderr
            logs = podman_logs(name)
            stdout = subprocess.run(
                ["podman", "logs", name],
                capture_output=True,
                text=True,
                timeout=PODMAN_CLI_TIMEOUT_S,
            ).stdout
            exit_code = _exit_code(name)
        finally:
            podman_stop_rm(name)
            client.close()

        # The recording, unchanged by the log format.
        assert exit_code == 0, f"Recorder did not shut down cleanly ({exit_code}):\n{logs}"
        assert len(list_audio_segments(raw_dir)) >= SEGMENTS_BEFORE_STOP, logs
        assert len(list_audio_segments(processed_dir)) >= SEGMENTS_BEFORE_STOP, logs
        for stream in ("raw", "processed"):
            left = list((workspace / ".buffer" / stream).glob("*"))
            assert left == [], f".buffer/{stream} not emptied at the stop: {left}"

        # The Recorder's own output is JSON.
        printed = [line for line in stdout.splitlines() if line.strip()]
        assert printed, logs
        json_lines = [line for line in printed if line.lstrip().startswith("{")]
        assert json_lines, f"no JSON line in the Recorder's output:\n{logs}"

        # Its lines arrive structured, through the forwarder and the API's parser.
        now = datetime.datetime.now(datetime.UTC)
        lines = [parse_payload(data, now) for data in messages]
        assert all(line is not None for line in lines), "a published message the API rejects"
        parsed = [line for line in lines if line is not None]
        structured = _structured(parsed)
        assert structured, f"every forwarded line is raw:\n{[line.message for line in parsed]}"
        for line in structured:
            assert line.level in STRUCTLOG_LEVELS
            assert line.fields["service"] == "recorder"
            assert line.component_id == f"recorder:mic-{run_id}"
        for line in parsed:
            if line.fields.get("raw"):
                assert not line.message.lstrip().startswith("{"), (
                    f"a JSON line arrived as raw text: {line.message[:200]}"
                )
        assert any(set(line.fields) - ROUTING_FIELDS for line in structured), (
            "no structured line carries a key the Recorder logged"
        )
