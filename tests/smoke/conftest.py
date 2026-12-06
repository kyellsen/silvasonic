"""Testcontainer fixtures for smoke tests.

Provides isolated, ephemeral containers for each Silvasonic service.
All containers use random ephemeral ports to avoid conflicts with
the dev stack or any other running containers.

Workspace volumes use tmpfs. The one host directory is the shared station
database (SQLite, ADR-0037) in a pytest temp dir: SQLite needs every
client to see the same files, which a per-container tmpfs cannot give.
"""

import json
import shutil
import sqlite3
import time
import uuid
from collections.abc import Generator
from pathlib import Path

import httpx
import pytest
from silvasonic.test_utils.built_images import check_built_images, require_image
from silvasonic.test_utils.helpers import wait_for_http, wait_for_log
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network


def _container(image: str) -> DockerContainer:
    """A testcontainer whose logs go to a file, not the host's default journald.

    journald rate-limits user@1000.service across all containers of the
    session; ``get_logs()`` then returns nothing and the log checks below
    (database errors, startup lines) pass or fail without having read a line.
    """
    return DockerContainer(image).with_kwargs(log_config={"type": "k8s-file"})


@pytest.fixture(scope="session", autouse=True)
def _images_of_this_build() -> None:
    """Fail before the first test if the images to start are not this run's build.

    Two gate runs on 2026-12-06 tested an older build under the same name.
    """
    check_built_images("Smoke tests")


# ── Helper ────────────────────────────────────────────────────────────────────


def _require_image(image: str) -> None:
    """Skip the test if an image is missing, or inside ``just ci`` not built by this run.

    Produces a clear skip reason instead of a cryptic container-start failure.
    """
    require_image(image)


# ── Shared Network ────────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def smoke_network() -> Generator[Network]:
    """Create a shared network for inter-container communication.

    Ensures services can resolve each other by alias name.
    """
    with Network() as network:
        yield network


# ── Database ──────────────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def database_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Directory of the station database, shared by every DB client container.

    The first container that connects creates ``silvasonic.db`` and its
    schema, as on a station.
    """
    path = tmp_path_factory.mktemp("database")
    path.chmod(0o777)  # container root is the host user under rootless Podman
    return path


# ── Redis ─────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def redis_container_smoke(smoke_network: Network) -> Generator[DockerContainer]:
    """Start an isolated Redis container for smoke tests.

    Session-scoped: shared across all smoke tests for performance.
    Connected to the shared smoke_network so services can reach it
    via the 'test-redis' alias.
    """
    container = (
        _container("docker.io/library/redis:8-alpine")
        .with_exposed_ports(6379)
        .with_command("redis-server --save ''")
        .with_network(smoke_network)
        .with_network_aliases("test-redis")
    )
    container.start()
    wait_for_log(container, "Ready to accept connections")
    yield container
    container.stop()


# ── Controller ────────────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def controller_container(
    smoke_network: Network,
    database_dir: Path,
    redis_container_smoke: DockerContainer,
) -> Generator[DockerContainer]:
    """Start an isolated Controller container with the shared database and Redis.

    Session-scoped: shared across all smoke tests for performance.
    Opens the shared station database through ``database_dir`` and reaches
    Redis via the 'test-redis' alias on the shared smoke_network.
    Uses tmpfs for workspace directories.
    """
    _require_image("silvasonic_controller")
    # Ensure fixtures are used (dependency ordering)
    _ = redis_container_smoke

    container = (
        _container("silvasonic_controller")
        .with_exposed_ports(9100)
        .with_volume_mapping(str(database_dir), "/data/database", "z")
        .with_env("SILVASONIC_REDIS_URL", "redis://test-redis:6379/0")
        .with_network(smoke_network)
        .with_tmpfs_mount("/app/workspace")
        .with_tmpfs_mount("/app/recorder-workspace")
    )
    container.start()
    host = container.get_container_host_ip()
    port = int(container.get_exposed_port(9100))
    wait_for_http(host, port)
    yield container
    container.stop()


# ── Processor ─────────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def processor_container(
    smoke_network: Network,
    database_dir: Path,
    redis_container_smoke: DockerContainer,
) -> Generator[DockerContainer]:
    """Start an isolated Processor container with the shared database and Redis.

    Session-scoped: shared across all smoke tests for performance.
    Opens the shared station database through ``database_dir`` and reaches
    Redis via the 'test-redis' alias on the shared smoke_network.
    Uses tmpfs for workspace directories (no host writes).
    """
    _require_image("silvasonic_processor")
    # Ensure fixtures are used (dependency ordering)
    _ = redis_container_smoke

    container = (
        _container("silvasonic_processor")
        .with_exposed_ports(9200)
        .with_volume_mapping(str(database_dir), "/data/database", "z")
        .with_env("SILVASONIC_REDIS_URL", "redis://test-redis:6379/0")
        .with_env("SILVASONIC_ENCRYPTION_KEY", "zVwzBZb-B2UaAqyP3jDihh01e_-80u2rD5pYtQYkUaQ=")
        .with_network(smoke_network)
        .with_tmpfs_mount("/data/recorder")
        .with_tmpfs_mount("/data/processor")
    )
    container.start()
    host = container.get_container_host_ip()
    port = int(container.get_exposed_port(9200))
    wait_for_http(host, port)
    yield container
    container.stop()


# ── Recorder ──────────────────────────────────────────────────────────────────


@pytest.fixture()
def recorder_container(
    smoke_network: Network,
    redis_container_smoke: DockerContainer,
) -> Generator[DockerContainer]:
    """Start an isolated Recorder container with Redis.

    Function-scoped: fresh container per test (immutable Tier 2 pattern).
    No database connection needed. Connected to Redis via 'test-redis'
    alias on the shared smoke_network.
    Uses tmpfs for workspace directory.
    """
    _require_image("silvasonic_recorder")
    _ = redis_container_smoke

    container = (
        _container("silvasonic_recorder")
        .with_exposed_ports(9500)
        .with_env("SILVASONIC_REDIS_URL", "redis://test-redis:6379/0")
        .with_env("SILVASONIC_SKIP_DEVICE_CHECK", "true")
        .with_network(smoke_network)
        .with_tmpfs_mount("/app/workspace")
    )
    container.start()
    host = container.get_container_host_ip()
    port = int(container.get_exposed_port(9500))
    wait_for_http(host, port)
    yield container
    container.stop()


# ── Web-Mock ──────────────────────────────────────────────────────────────────


@pytest.fixture()
def birdnet_container(
    smoke_network: Network,
    database_dir: Path,
    redis_container_smoke: DockerContainer,
) -> Generator[DockerContainer]:
    """Start an isolated BirdNET container with the shared database and Redis."""
    _require_image("silvasonic_birdnet")
    _ = redis_container_smoke

    container = (
        _container("silvasonic_birdnet")
        .with_exposed_ports(9500)
        .with_volume_mapping(str(database_dir), "/data/database", "z")
        .with_env("SILVASONIC_REDIS_URL", "redis://test-redis:6379/0")
        .with_network(smoke_network)
        .with_tmpfs_mount("/app/workspace")
    )
    container.start()
    host = container.get_container_host_ip()
    port = int(container.get_exposed_port(9500))
    wait_for_http(host, port)
    yield container
    container.stop()


@pytest.fixture()
def bats_container(
    smoke_network: Network,
    database_dir: Path,
    redis_container_smoke: DockerContainer,
) -> Generator[DockerContainer]:
    """Start an isolated bat worker with the shared database and Redis.

    Function-scoped: fresh container per test. The module ``bats`` is seeded
    switched off; the test starts the container itself, as the Controller
    does once it is switched on. Its workspace and the Recorder's are tmpfs:
    no recording is offered.
    """
    _require_image("silvasonic_bats")
    _ = redis_container_smoke

    container = (
        _container("silvasonic_bats")
        .with_exposed_ports(9500)
        .with_volume_mapping(str(database_dir), "/data/database", "z")
        .with_env("SILVASONIC_REDIS_URL", "redis://test-redis:6379/0")
        .with_network(smoke_network)
        .with_tmpfs_mount("/data/bats")
        .with_tmpfs_mount("/data/recorder")
    )
    container.start()
    try:
        wait_for_http(container.get_container_host_ip(), int(container.get_exposed_port(9500)))
        yield container
    finally:
        container.stop()


@pytest.fixture()
def web_mock_container() -> Generator[DockerContainer]:
    """Start an isolated Web-Mock container.

    Function-scoped: fresh container per test (immutable Tier 2 pattern).
    No database connection needed — web-mock serves hardcoded mock data.
    No shared network needed.
    """
    _require_image("silvasonic_web-mock")
    container = _container("silvasonic_web-mock").with_exposed_ports(8001)
    container.start()
    host = container.get_container_host_ip()
    port = int(container.get_exposed_port(8001))
    wait_for_http(host, port)
    yield container
    container.stop()


# ── DB-Viewer ─────────────────────────────────────────────────────────────────


@pytest.fixture()
def db_viewer_container(
    smoke_network: Network,
    database_dir: Path,
) -> Generator[DockerContainer]:
    """Start an isolated DB-Viewer container.

    Function-scoped: fresh container per test.
    Opens the shared station database through ``database_dir``.
    """
    _require_image("silvasonic_db-viewer")

    container = (
        _container("silvasonic_db-viewer")
        .with_exposed_ports(8002)
        .with_volume_mapping(str(database_dir), "/data/database", "z")
        .with_network(smoke_network)
    )
    container.start()
    host = container.get_container_host_ip()
    port = int(container.get_exposed_port(8002))
    wait_for_http(host, port)
    yield container
    container.stop()


# ── Gateway (Caddy) ──────────────────────────────────────────────────────────


# Test-only login for the gateway, never one of an installation. The Caddyfile
# reads SILVASONIC_GATEWAY_USER and SILVASONIC_GATEWAY_PASSWORD_HASH
# (per-installation credentials, see scripts/setup.py). The hash is bcrypt of
# the plaintext below, generated with
# `caddy hash-password --plaintext smoke-test-password`.
_GATEWAY_TEST_USER = "smoke"
_GATEWAY_TEST_PASSWORD = "smoke-test-password"
_GATEWAY_TEST_PASSWORD_HASH = "$2a$14$T0vFTVr0QOSNT4/fbg.h0.GFYp9mdKI8iyDF7IdBndoovRnhW.mVa"


@pytest.fixture()
def gateway_credentials() -> tuple[str, str]:
    """Return the (user, plaintext password) the smoke gateway accepts."""
    return (_GATEWAY_TEST_USER, _GATEWAY_TEST_PASSWORD)


@pytest.fixture()
def gateway_container(
    smoke_network: Network,
) -> Generator[DockerContainer]:
    """Start the built gateway image with a networked web-mock backend.

    Function-scoped: fresh container per test.
    Spins up its own web-mock instance on the smoke_network with the alias
    'web-mock' so that Caddy's reverse_proxy directive can resolve it.
    Runs ``silvasonic_gateway`` as built, with the Caddyfile and the Station
    app inside it: the image a station runs, not Caddy with the file mounted.
    """
    _require_image("silvasonic_gateway")
    _require_image("silvasonic_web-mock")

    # Start a web-mock backend that Caddy can proxy to
    backend = (
        _container("silvasonic_web-mock")
        .with_exposed_ports(8001)
        .with_network(smoke_network)
        .with_network_aliases("web-mock")
    )
    container = (
        _container("silvasonic_gateway")
        .with_exposed_ports(80)
        .with_env("SILVASONIC_DOMAIN_NAME", "localhost")
        .with_env("SILVASONIC_GATEWAY_USER", _GATEWAY_TEST_USER)
        .with_env("SILVASONIC_GATEWAY_PASSWORD_HASH", _GATEWAY_TEST_PASSWORD_HASH)
        .with_network(smoke_network)
        .with_network_aliases("test-gateway")
    )

    # Stop both containers whatever fails: a Caddy that never comes up used
    # to leave its web-mock backend running after the test.
    backend.start()
    try:
        wait_for_http(backend.get_container_host_ip(), int(backend.get_exposed_port(8001)))
        container.start()
        try:
            wait_for_log(container, "serving initial configuration")
            yield container
        finally:
            container.stop()
    finally:
        backend.stop()


# ── API ──────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def api_workspace(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Recorder and BirdNET workspaces the API reads; the test writes files into them."""
    path = tmp_path_factory.mktemp("workspace")
    for name in ("recorder", "birdnet"):
        (path / name).mkdir()
        (path / name).chmod(0o777)
    return path


@pytest.fixture(scope="session")
def api_container(
    smoke_network: Network,
    database_dir: Path,
    api_workspace: Path,
    controller_container: DockerContainer,
) -> Generator[DockerContainer]:
    """Start an isolated Station API on the shared database, Redis and workspaces.

    Session-scoped. The Controller creates the database first; the workspaces
    are mounted read-only, as in ``compose.yml``. The alias ``api`` is the
    upstream the Caddyfile names, so a test can reach it through the gateway.
    """
    _require_image("silvasonic_api")
    _ = controller_container

    container = (
        _container("silvasonic_api")
        .with_exposed_ports(8000)
        .with_volume_mapping(str(database_dir), "/data/database", "z")
        .with_volume_mapping(str(api_workspace / "recorder"), "/data/recorder", "ro,z")
        .with_volume_mapping(str(api_workspace / "birdnet"), "/data/birdnet", "ro,z")
        .with_env("SILVASONIC_REDIS_URL", "redis://test-redis:6379/0")
        .with_network(smoke_network)
        .with_network_aliases("api")
    )
    container.start()
    wait_for_http(container.get_container_host_ip(), int(container.get_exposed_port(8000)))
    yield container
    container.stop()


# ── Fleet server and Fleet-Agent (ADR-0047) ──────────────────────────────────


@pytest.fixture()
def fleet_server_container() -> Generator[DockerContainer]:
    """Start the fleet server from its image, both listeners reachable from the host.

    The fleet server runs on a host of its own (``deploy/fleet/``), not in the
    station's stack, so it gets no network of the smoke tests. Its database
    lies in a tmpfs. The listener for reading and administration binds every
    address of the container here, so the test reaches it through its
    published port; it still answers loopback host names only, its default.
    """
    _require_image("silvasonic_fleet")
    container = (
        _container("silvasonic_fleet")
        .with_exposed_ports(8000, 8001)
        .with_env("SILVASONIC_FLEET_SERVER_ADMIN_HOST", "0.0.0.0")
        .with_tmpfs_mount("/data/fleet")
    )
    container.start()
    try:
        wait_for_http(
            container.get_container_host_ip(),
            int(container.get_exposed_port(8000)),
            path="/api/v1/health",
        )
        yield container
    finally:
        container.stop()


# A token of the right shape that no fleet server issued: the agent checks the
# prefix only, and the server it would go to does not exist.
_FLEET_TEST_TOKEN = "sft_smoke-test-token-issued-by-no-server"


def _seed_station(database_dir: Path) -> None:
    """Give the station its identity, unless it has one: the ``station`` section.

    The Controller writes it from ``config/defaults.yml``, which a station
    mounts into it (``compose.yml``) and its image does not carry; the smoke
    Controller runs without that mount. ``tests/system/test_fleet_reporting.py``
    writes the section the same way.
    """
    value = json.dumps({"id": str(uuid.uuid4()), "name": "Fleet Smoke Test"})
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


@pytest.fixture()
def fleet_agent_container(
    smoke_network: Network,
    database_dir: Path,
    controller_container: DockerContainer,
    redis_container_smoke: DockerContainer,
    api_container: DockerContainer,
) -> Generator[DockerContainer]:
    """Start the Fleet-Agent in front of the Station API, its fleet server unreachable.

    The Station API answers under the alias ``api``, as on a station; the
    fleet server's name does not resolve (``.invalid`` is reserved for that),
    so every delivery fails as it does on a station whose server is down.

    The agent starts once the station has its identity: without one the
    Station API answers ``503`` and the agent has nothing to report with.
    """
    _require_image("silvasonic_fleet-agent")
    _ = redis_container_smoke
    wait_for_log(controller_container, "controller.database_connected", timeout=20.0)
    _seed_station(database_dir)
    wait_for_http(
        api_container.get_container_host_ip(),
        int(api_container.get_exposed_port(8000)),
        path="/api/v1/station",
    )

    container = (
        _container("silvasonic_fleet-agent")
        .with_exposed_ports(9300)
        .with_env("SILVASONIC_FLEET_URL", "https://fleet.invalid")
        .with_env("SILVASONIC_FLEET_TOKEN", _FLEET_TEST_TOKEN)
        .with_env("SILVASONIC_FLEET_STATION_API_URL", "http://api:8000")
        .with_env("SILVASONIC_REDIS_URL", "redis://test-redis:6379/0")
        .with_network(smoke_network)
    )
    container.start()
    try:
        wait_for_http(container.get_container_host_ip(), int(container.get_exposed_port(9300)))
        yield container
    finally:
        container.stop()


# ── Station API with writes on, behind its own gateway ───────────────────────


def _wait_for_schema(api: DockerContainer) -> None:
    """Wait until the API has built the schema of a new database file.

    The API builds it when it first opens the file; before the ``station``
    section exists, ``GET /station`` answers ``503 station_not_initialized``.
    """
    url = f"http://{api.get_container_host_ip()}:{api.get_exposed_port(8000)}/api/v1/station"
    deadline = time.monotonic() + 30
    while (status := httpx.get(url, timeout=10).status_code) != 503:
        if time.monotonic() > deadline:
            raise AssertionError(f"GET /api/v1/station answered {status}, not 503, unseeded")
        time.sleep(0.5)


@pytest.fixture(scope="module")
def writable_gateway(tmp_path_factory: pytest.TempPathFactory) -> Generator[DockerContainer]:
    """The built gateway in front of a built API with writes on, on a station of its own.

    The session's API runs with writes off, a station's default. This stack
    has a network of its own, since the alias ``api`` the Caddyfile names is
    the session's API on ``smoke_network``, and Redis and a database of its own.
    """
    _require_image("silvasonic_api")
    _require_image("silvasonic_gateway")
    database = tmp_path_factory.mktemp("writable-database")
    database.chmod(0o777)  # container root is the host user under rootless Podman
    try:
        with Network() as network:
            redis = (
                _container("docker.io/library/redis:8-alpine")
                .with_command("redis-server --save ''")
                .with_network(network)
                .with_network_aliases("test-redis")
            )
            api = (
                _container("silvasonic_api")
                .with_exposed_ports(8000)
                .with_volume_mapping(str(database), "/data/database", "z")
                .with_env("SILVASONIC_REDIS_URL", "redis://test-redis:6379/0")
                .with_env("SILVASONIC_API_WRITES_ENABLED", "true")
                .with_network(network)
                .with_network_aliases("api")
            )
            gateway = (
                _container("silvasonic_gateway")
                .with_exposed_ports(80)
                .with_env("SILVASONIC_DOMAIN_NAME", "localhost")
                .with_env("SILVASONIC_GATEWAY_USER", _GATEWAY_TEST_USER)
                .with_env("SILVASONIC_GATEWAY_PASSWORD_HASH", _GATEWAY_TEST_PASSWORD_HASH)
                .with_network(network)
            )
            redis.start()
            try:
                wait_for_log(redis, "Ready to accept connections")
                api.start()
                try:
                    wait_for_http(api.get_container_host_ip(), int(api.get_exposed_port(8000)))
                    _wait_for_schema(api)
                    _seed_station(database)
                    gateway.start()
                    try:
                        wait_for_log(gateway, "serving initial configuration")
                        yield gateway
                    finally:
                        gateway.stop()
                finally:
                    api.stop()
            finally:
                redis.stop()
    finally:
        # The database file with its WAL: the stack leaves nothing behind.
        shutil.rmtree(database, ignore_errors=True)
