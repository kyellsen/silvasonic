"""The station's stack as built, for the smoke and e2e tests.

Building blocks, not fixtures: each tier's ``conftest.py`` composes its own
fixtures from them, with the scope it needs.  Every block starts the image a
station runs (``localhost/silvasonic_<service>:latest``) on a network of the
caller's, and stops it however the block is left.

No service package is imported here (the import rule ``test_gate_imports``):
what needs a service's own functions, a seed for instance, lives in the tier's
directory under ``tests/``.
"""

import json
import sqlite3
import time
import uuid
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
from silvasonic.test_utils.built_images import require_image
from silvasonic.test_utils.containers import REDIS_IMAGE
from silvasonic.test_utils.helpers import wait_for_http, wait_for_log
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network

# Test-only login for the gateway, never one of an installation. The Caddyfile
# reads SILVASONIC_GATEWAY_USER and SILVASONIC_GATEWAY_PASSWORD_HASH
# (per-installation credentials, see scripts/setup.py). The hash is bcrypt of
# the plaintext below, generated with
# `caddy hash-password --plaintext smoke-test-password`.
GATEWAY_TEST_USER = "smoke"
GATEWAY_TEST_PASSWORD = "smoke-test-password"
GATEWAY_TEST_PASSWORD_HASH = "$2a$14$T0vFTVr0QOSNT4/fbg.h0.GFYp9mdKI8iyDF7IdBndoovRnhW.mVa"

#: The alias the Caddyfile proxies ``/api/*`` to.
API_ALIAS = "api"
#: The alias the API reads Redis at, in the URL every block passes it.
REDIS_ALIAS = "test-redis"


def container(image: str, **kwargs: Any) -> DockerContainer:
    """A testcontainer whose logs go to a file, not the host's default journald.

    journald rate-limits user@1000.service across all containers of the
    session; ``get_logs()`` then returns nothing and the log checks of the
    tests (database errors, startup lines) pass or fail without having read a
    line.
    """
    return DockerContainer(image).with_kwargs(log_config={"type": "k8s-file"}, **kwargs)


@contextmanager
def redis_on(network: Network) -> Generator[DockerContainer]:
    """Redis on ``network`` under the alias the other blocks give the API."""
    redis = (
        container(REDIS_IMAGE)
        .with_exposed_ports(6379)
        .with_command("redis-server --save ''")
        .with_network(network)
        .with_network_aliases(REDIS_ALIAS)
    )
    redis.start()
    try:
        wait_for_log(redis, "Ready to accept connections")
        yield redis
    finally:
        redis.stop()


@contextmanager
def api_on(
    network: Network,
    database_dir: Path,
    workspace: Path | None = None,
    *,
    writes: bool = False,
    volumes: Sequence[tuple[str, str, str]] = (),
    environment: Mapping[str, str] | None = None,
) -> Generator[DockerContainer]:
    """The Station API on ``network`` under the alias the Caddyfile names.

    Args:
        network: The network of the caller's stack; Redis is on it already.
        database_dir: The directory of the station database, mounted as on a
            station.
        workspace: A directory with ``recorder`` and ``birdnet``, mounted
            read-only as in ``compose.yml``; none if omitted.
        writes: ``SILVASONIC_API_WRITES_ENABLED``; off, a station's default.
        volumes: Further mounts as ``(host, container, mode)``, such as the
            runtime directory's of ``compose.yml``.
        environment: Further variables.
    """
    require_image("silvasonic_api")
    api = (
        container("silvasonic_api")
        .with_exposed_ports(8000)
        .with_volume_mapping(str(database_dir), "/data/database", "z")
        .with_env("SILVASONIC_REDIS_URL", f"redis://{REDIS_ALIAS}:6379/0")
        .with_network(network)
        .with_network_aliases(API_ALIAS)
    )
    if workspace is not None:
        api = api.with_volume_mapping(
            str(workspace / "recorder"), "/data/recorder", "ro,z"
        ).with_volume_mapping(str(workspace / "birdnet"), "/data/birdnet", "ro,z")
    if writes:
        api = api.with_env("SILVASONIC_API_WRITES_ENABLED", "true")
    for host, target, mode in volumes:
        api = api.with_volume_mapping(host, target, mode)
    for key, value in (environment or {}).items():
        api = api.with_env(key, value)
    api.start()
    try:
        wait_for_http(api.get_container_host_ip(), int(api.get_exposed_port(8000)))
        yield api
    finally:
        api.stop()


@contextmanager
def gateway_on(
    network: Network,
    *aliases: str,
    extra_hosts: Mapping[str, str] | None = None,
) -> Generator[DockerContainer]:
    """The built gateway on ``network`` with the test login, port 80 published.

    The image a station runs, with its Caddyfile and the Station app's build
    inside, not Caddy with the file mounted. ``extra_hosts`` writes fixed
    ``/etc/hosts`` entries when the container starts (``--add-host``).
    """
    require_image("silvasonic_gateway")
    kwargs: dict[str, Any] = {"extra_hosts": dict(extra_hosts)} if extra_hosts else {}
    gateway = (
        container("silvasonic_gateway", **kwargs)
        .with_exposed_ports(80)
        .with_env("SILVASONIC_DOMAIN_NAME", "localhost")
        .with_env("SILVASONIC_GATEWAY_USER", GATEWAY_TEST_USER)
        .with_env("SILVASONIC_GATEWAY_PASSWORD_HASH", GATEWAY_TEST_PASSWORD_HASH)
        .with_network(network)
    )
    if aliases:
        gateway = gateway.with_network_aliases(*aliases)
    gateway.start()
    try:
        wait_for_log(gateway, "serving initial configuration")
        yield gateway
    finally:
        gateway.stop()


def wait_for_schema(api: DockerContainer, timeout: float = 30.0) -> None:
    """Wait until the API has built the schema of a new database file.

    The API builds it when it first opens the file; before the ``station``
    section exists, ``GET /station`` answers ``503 station_not_initialized``.
    """
    url = f"http://{api.get_container_host_ip()}:{api.get_exposed_port(8000)}/api/v1/station"
    deadline = time.monotonic() + timeout
    while (status := httpx.get(url, timeout=10).status_code) != 503:
        if time.monotonic() > deadline:
            raise AssertionError(f"GET /api/v1/station answered {status}, not 503, unseeded")
        time.sleep(0.5)


def seed_station(database_dir: Path, name: str = "Fleet Smoke Test") -> None:
    """Give the station its identity, unless it has one: the ``station`` section.

    The Controller writes it from ``config/defaults.yml``, which a station
    mounts into it (``compose.yml``) and its image does not carry; the smoke
    Controller runs without that mount. ``tests/system/test_fleet_reporting.py``
    writes the section the same way.
    """
    value = json.dumps({"id": str(uuid.uuid4()), "name": name})
    connection = sqlite3.connect(database_dir / "silvasonic.db", timeout=10)
    try:
        with connection:
            connection.execute(
                "INSERT INTO settings (section, value) VALUES ('station', ?) "
                "ON CONFLICT (section) DO NOTHING",
                (value,),
            )
    finally:
        connection.close()
