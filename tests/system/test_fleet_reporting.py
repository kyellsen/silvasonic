"""System tests: a station reports to a fleet server container (ADR-0047, Phase 5).

The Station API and the Fleet-Agent run from their images on the test's
station database; the fleet server runs from its own image, as on a VM or a
home machine.  The agent reaches the server by a name without a dot, which
``SILVASONIC_FLEET_ALLOW_HTTP`` permits for a server in the station's own
network.  The server's administration listener is on its loopback, so the
test reads it from inside the container.
"""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest
from redis import Redis
from silvasonic.test_utils.built_images import image_of, require_image

from ._system_helpers import (
    DB_PATH_IN_CONTAINER,
    PODMAN_CLI_TIMEOUT_S,
    count_wav_files,
    db_query,
    make_recorder_env,
    podman_logs,
    podman_run,
    podman_stop_rm,
    wait_for_wavs,
    wait_until,
)
from .conftest import PODMAN_SOCKET, SOCKET_AVAILABLE, require_recorder_image

API_IMAGE = image_of("api")
AGENT_IMAGE = image_of("fleet-agent")
#: Not a station service: ``just ci`` builds it under this name (scripts/build.py).
FLEET_IMAGE = image_of("fleet")

pytestmark = [
    pytest.mark.system,
    pytest.mark.skipif(not SOCKET_AVAILABLE, reason=f"Podman socket not found at {PODMAN_SOCKET}"),
]


def _require_images() -> None:
    for image in (API_IMAGE, AGENT_IMAGE, FLEET_IMAGE):
        require_image(image)


def _exec(container: str, *command: str) -> str:
    result = subprocess.run(
        ["podman", "exec", container, *command],
        capture_output=True,
        text=True,
        timeout=PODMAN_CLI_TIMEOUT_S,
    )
    assert result.returncode == 0, f"{command} in {container}: {result.stderr}"
    return result.stdout


def _admin(container: str, path: str, body: dict[str, Any] | None = None) -> Any:
    """Ask the fleet server's administration listener, from inside its container."""
    command = ["curl", "-sf", f"http://127.0.0.1:8001/api/v1{path}"]
    if body is not None:
        # The Console's CSRF header: a request that changes something needs it there.
        command += ["-H", "X-Silvasonic-Csrf: 1"]
        command += ["-H", "content-type: application/json", "-d", json.dumps(body)]
    return json.loads(_exec(container, *command))


def _healthy(container: str, port: int, path: str) -> bool:
    result = subprocess.run(
        ["podman", "exec", container, "curl", "-sf", f"http://127.0.0.1:{port}{path}"],
        capture_output=True,
        timeout=PODMAN_CLI_TIMEOUT_S,
    )
    return result.returncode == 0


def _seed_station(db_dir: str) -> uuid.UUID:
    """Write the ``station`` settings section the Controller seeds."""
    station_id = uuid.uuid4()
    value = json.dumps({"id": str(station_id), "name": "Fleet System Test"})
    db_query(
        db_dir,
        f"INSERT INTO settings (section, value) VALUES ('station', '{value}') "
        "ON CONFLICT (section) DO UPDATE SET value = EXCLUDED.value",
        retries=10,
    )
    return station_id


def _start_api(name: str, network: str, workspace: Path, runtime: Path) -> None:
    for part in ("recorder", "birdnet"):
        (workspace / part).mkdir(parents=True, exist_ok=True)
        (workspace / part).chmod(0o777)
    (runtime / "api").mkdir(parents=True, exist_ok=True)
    runtime.chmod(0o777)
    (runtime / "api").chmod(0o777)
    podman_run(
        name,
        API_IMAGE,
        env={
            "SILVASONIC_DB_PATH": DB_PATH_IN_CONTAINER,
            "SILVASONIC_REDIS_URL": "redis://redis:6379/0",
            "SILVASONIC_RUNTIME_PATH": "/run/silvasonic",
        },
        volumes=[
            f"{workspace / 'recorder'}:/data/recorder:ro,z",
            f"{workspace / 'birdnet'}:/data/birdnet:ro,z",
            f"{runtime}:/run/silvasonic:z",
        ],
        network=network,
        network_aliases=["api"],
    )
    wait_until(
        f"{name} healthy",
        lambda: _healthy(name, 8000, "/healthy"),
        timeout=60,
    )


def _start_agent(name: str, network: str, fleet_url: str, token: str, runtime: Path) -> None:
    podman_run(
        name,
        AGENT_IMAGE,
        env={
            "SILVASONIC_FLEET_URL": fleet_url,
            "SILVASONIC_FLEET_TOKEN": token,
            "SILVASONIC_FLEET_ALLOW_HTTP": "true",
            "SILVASONIC_FLEET_STATION_API_URL": "http://api:8000",
            "SILVASONIC_FLEET_STATION_TOKEN_FILE": "/run/silvasonic/api/fleet-agent.token",
            "SILVASONIC_REDIS_URL": "redis://redis:6379/0",
            "SILVASONIC_HEARTBEAT_INTERVAL_S": "2",
        },
        volumes=[f"{runtime / 'api'}:/run/silvasonic/api:ro,z"],
        network=network,
    )


def _heartbeat_with(redis_port: int, field: str) -> dict[str, Any]:
    """The agent's last heartbeat once its meta holds ``field``; empty before."""
    client = Redis(host="127.0.0.1", port=redis_port)
    try:
        raw = client.get("silvasonic:status:fleet-agent")
    finally:
        client.close()
    beat: dict[str, Any] = json.loads(raw) if raw else {}
    return beat if beat.get("meta", {}).get(field) else {}


def _written_files(container: str) -> list[str]:
    """Paths the container added or changed in its own filesystem.

    The directory ``/etc`` itself is left out: Podman places ``hosts`` and
    ``resolv.conf`` there for every container on a network, one that only
    sleeps included.  The read-only token bind-mount stub directories
    ``/run/silvasonic`` and ``/run/silvasonic/api`` are likewise created by
    Podman on container startup; any file written beneath them still counts.
    """
    result = subprocess.run(
        ["podman", "diff", "--format", "json", container],
        capture_output=True,
        text=True,
        timeout=PODMAN_CLI_TIMEOUT_S,
    )
    assert result.returncode == 0, result.stderr
    changes = json.loads(result.stdout or "{}")
    return sorted(
        {*changes.get("added", []), *changes.get("changed", [])}
        - {"/etc", "/run/silvasonic", "/run/silvasonic/api"}
    )


def _unreadable_profiles(api: str) -> list[str]:
    """The API's warnings about a stored profile that does not validate.

    The seed writes its profile as the Controller's seeder does: a row the
    API cannot read is test data no station holds, and must not show here.
    """
    logs = podman_logs(api)
    assert logs.startswith("STDOUT:"), logs
    return [line for line in logs.splitlines() if "api.profile_unreadable" in line]


class TestFleetReporting:
    """The stack with ``api`` and ``fleet-agent`` in front of a fleet server container."""

    @pytest.mark.timeout(180)
    def test_the_station_appears_on_the_fleet_server_with_its_status(
        self,
        system_network: str,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        tmp_path: Path,
        run_id: str,
    ) -> None:
        """One report arrives, its ``status`` read from the real ``/station/status``."""
        _require_images()
        db_dir, _ = system_db
        station_id = _seed_station(db_dir)
        api, agent, fleet = (
            f"silvasonic-api-{run_id}",
            f"silvasonic-fleet-agent-{run_id}",
            f"silvasonic-fleet-{run_id}",
        )
        try:
            podman_run(fleet, FLEET_IMAGE, network=system_network, network_aliases=["fleet"])
            wait_until(
                f"{fleet} healthy", lambda: _healthy(fleet, 8000, "/api/v1/health"), timeout=60
            )
            token = _admin(fleet, "/station-tokens", {"name": "system-test"})["token"]
            runtime = tmp_path / "runtime"
            _start_api(api, system_network, tmp_path / "workspace", runtime)
            _start_agent(agent, system_network, "http://fleet:8000", token, runtime)

            def _reported() -> dict[str, Any]:
                items = _admin(fleet, "/stations")["items"]
                return items[0] if items else {}

            station = wait_until("the station on the fleet server", _reported, timeout=60)

            assert station["id"] == str(station_id)
            report = station["report"]
            assert report["status"] is not None, "status was not read from /station/status"
            assert report["status"]["state"] in {"ok", "degraded", "error"}
            assert report["storage"] is not None
            assert report["dropped_count"] == 0
            beat = wait_until(
                "a heartbeat after the delivery",
                lambda: _heartbeat_with(system_redis[1], "delivered_at"),
                timeout=20,
            )
            assert beat["meta"]["last_outcome"] == "delivered"
            assert _unreadable_profiles(api) == []
        except BaseException:
            for name in (fleet, api, agent):
                print(podman_logs(name)[-4000:])
            raise
        finally:
            for name in (agent, api, fleet):
                podman_stop_rm(name)

    @pytest.mark.timeout(180)
    def test_an_unreachable_server_leaves_the_agent_healthy_and_recording_untouched(
        self,
        system_network: str,
        system_db: tuple[str, str],
        system_redis: tuple[str, int, str],
        tmp_path: Path,
        run_id: str,
    ) -> None:
        """The agent stays up and healthy, writes nothing, and the Recorder records on."""
        _require_images()
        require_recorder_image()
        db_dir, _ = system_db
        _seed_station(db_dir)
        recordings = tmp_path / "recorder"
        recordings.mkdir()
        recordings.chmod(0o777)
        api, agent, recorder = (
            f"silvasonic-api-{run_id}",
            f"silvasonic-fleet-agent-{run_id}",
            f"silvasonic-recorder-{run_id}",
        )
        try:
            podman_run(
                recorder,
                "localhost/silvasonic_recorder:latest",
                env=make_recorder_env(),
                volumes=[f"{recordings}:/app/workspace:z"],
                network=system_network,
            )
            runtime = tmp_path / "runtime"
            _start_api(api, system_network, tmp_path / "workspace", runtime)
            # Nothing answers at this name in the test's network.
            _start_agent(
                agent, system_network, "http://fleet-gone:8000", "sft_" + "x" * 43, runtime
            )

            beat = wait_until(
                "a heartbeat after a failed delivery",
                lambda: _heartbeat_with(system_redis[1], "last_outcome"),
                timeout=60,
            )
            assert beat["meta"]["last_outcome"] != "delivered"
            assert beat["health"]["status"] == "ok", beat["health"]
            assert _healthy(agent, 9300, "/healthy")

            before = count_wav_files(recordings)
            wait_for_wavs(recordings, min_count=before + 2, timeout=60)

            assert _healthy(agent, 9300, "/healthy")
            assert _written_files(agent) == []
            assert _unreadable_profiles(api) == []
        except BaseException:
            for name in (agent, api, recorder):
                print(podman_logs(name)[-4000:])
            raise
        finally:
            for name in (agent, api, recorder):
                podman_stop_rm(name)
