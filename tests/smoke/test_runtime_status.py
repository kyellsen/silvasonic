"""Smoke test: status files over the runtime directory as compose.yml mounts it.

ADR-0041 §5, stage 1a, on the path a station takes: ``scripts/compose.py``
makes the runtime directory and exports its path, and podman-compose renders
``compose.yml`` with it.  The Processor and the Station API start with
exactly the runtime mounts and variables of that rendering: the Processor
its own subdirectory, the API the whole directory read-only with its own
subdirectory read-write over it.  The Processor reaches no Redis, so the API
can only know it from its status file.
"""

import importlib
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from silvasonic.test_utils.built_images import require_image
from silvasonic.test_utils.stack import (
    api_on,
    container,
    redis_on,
    seed_auth_credentials,
    wait_for_schema,
)
from testcontainers.core.network import Network

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
compose = importlib.import_module("compose")

pytestmark = [
    pytest.mark.smoke,
    pytest.mark.skipif(
        shutil.which("podman-compose") is None, reason="podman-compose renders compose.yml"
    ),
]

#: Inside every container, as compose.yml sets it.
CONTAINER_RUNTIME = "/run/silvasonic"
STATUS_FILE = "status.json"
# The smoke tier's test key (tests/smoke/conftest.py), never a station's.
ENCRYPTION_KEY = "zVwzBZb-B2UaAqyP3jDihh01e_-80u2rD5pYtQYkUaQ="

Mount = tuple[str, str, str]


def _rendered_services() -> dict[str, Any]:
    """``compose.yml`` as podman-compose renders it with this process's environment."""
    result = subprocess.run(
        ["podman-compose", "-f", "compose.yml", "config"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return yaml.safe_load(result.stdout)["services"]


def _runtime_of(service: dict[str, Any]) -> tuple[list[Mount], dict[str, str]]:
    """A rendered service's runtime mounts and its runtime variable."""
    mounts: list[Mount] = []
    for entry in service.get("volumes", []):
        host, target, *mode = str(entry).split(":")
        if target == CONTAINER_RUNTIME or target.startswith(f"{CONTAINER_RUNTIME}/"):
            mounts.append((host, target, mode[0] if mode else "rw"))
    environment = service.get("environment") or {}
    assert isinstance(environment, dict), environment
    return mounts, {
        key: str(value) for key, value in environment.items() if key == compose.RUNTIME_VAR
    }


def _station_components(api: Any, headers: dict[str, str]) -> dict[str, dict[str, Any]]:
    host = api.get_container_host_ip()
    url = f"http://{host}:{api.get_exposed_port(8000)}/api/v1/station/status"
    response = httpx.get(url, headers=headers, timeout=10)
    assert response.status_code == 200, response.text
    return {item["id"]: item for item in response.json()["components"]}


@pytest.mark.timeout(240)
def test_api_reads_a_real_service_through_the_compose_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Processor's status file reaches the API over compose.yml's own mounts.

    1. ``prepare_runtime_dir`` makes the directory and its Tier 1
       subdirectories; podman-compose renders ``compose.yml`` with it.
    2. The API starts with its rendered runtime mounts and variable, the
       Processor with its own and an unreachable Redis.
    3. The station status reports the Processor's indexing and retention
       from the file, and the API has written its own status file through
       the read-write subdirectory inside the read-only mount.
    """
    require_image("silvasonic_api")
    require_image("silvasonic_processor")
    runtime = tmp_path / "runtime"
    monkeypatch.setenv(compose.RUNTIME_VAR, str(runtime))
    assert compose.prepare_runtime_dir() == runtime

    services = _rendered_services()
    api_mounts, api_env = _runtime_of(services["api"])
    processor_mounts, processor_env = _runtime_of(services["processor"])
    assert sorted(api_mounts) == [
        (str(runtime), CONTAINER_RUNTIME, "ro,z"),
        (str(runtime / "api"), f"{CONTAINER_RUNTIME}/api", "z"),
    ]
    assert processor_mounts == [(str(runtime / "processor"), f"{CONTAINER_RUNTIME}/processor", "z")]
    assert api_env == processor_env == {compose.RUNTIME_VAR: CONTAINER_RUNTIME}

    database_dir = tmp_path / "database"
    database_dir.mkdir()
    database_dir.chmod(0o777)  # container root is the host user under rootless Podman
    # The station status measures the recordings' filesystem.
    workspace = tmp_path / "workspace"
    for name in ("recorder", "birdnet"):
        (workspace / name).mkdir(parents=True)

    with (
        Network() as network,
        redis_on(network),
        api_on(network, database_dir, workspace, volumes=api_mounts, environment=api_env) as api,
    ):
        wait_for_schema(api)
        creds = seed_auth_credentials(database_dir)
        auth_headers = {"Authorization": f"Bearer {creds.api_token}"}
        processor = (
            container("silvasonic_processor")
            .with_exposed_ports(9200)
            .with_volume_mapping(str(database_dir), "/data/database", "z")
            # No Redis: what the API learns of the Processor comes from its file.
            .with_env("SILVASONIC_REDIS_URL", "redis://no-redis.invalid:6379/0")
            .with_env("SILVASONIC_ENCRYPTION_KEY", ENCRYPTION_KEY)
            .with_network(network)
            .with_tmpfs_mount("/data/recorder")
            .with_tmpfs_mount("/data/processor")
        )
        for host, target, mode in processor_mounts:
            processor = processor.with_volume_mapping(host, target, mode)
        for key, value in processor_env.items():
            processor = processor.with_env(key, value)
        processor.start()
        try:
            deadline = time.monotonic() + 90
            components: dict[str, dict[str, Any]] = {}
            while time.monotonic() < deadline:
                components = _station_components(api, auth_headers)
                if all(
                    components.get(name, {}).get("state") not in (None, "unknown", "failed")
                    for name in ("indexing", "retention")
                ):
                    break
                time.sleep(2)
            for name in ("indexing", "retention"):
                assert components.get(name, {}).get("state") not in (None, "unknown", "failed"), (
                    components
                )
            assert (runtime / "processor" / STATUS_FILE).is_file()
            assert (runtime / "api" / STATUS_FILE).is_file()
        finally:
            processor.stop()
