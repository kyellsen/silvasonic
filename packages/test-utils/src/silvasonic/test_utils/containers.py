"""Shared Docker/Podman container fixtures for Silvasonic integration tests.

All fixtures are ``session``-scoped: each is created exactly **once** per
``pytest`` process and shared across every integration test that declares it.

Usage (in a test file — no import needed if consumed via root conftest.py):

    @pytest.mark.integration
    async def test_something(station_db: Path) -> None:
        engine = create_station_engine(station_db)
        ...

"""

import socket
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import redis
from testcontainers.community.redis import RedisContainer
from testcontainers.core.network import Network

#: The Redis image of compose.yml, for every test that starts its own.
REDIS_IMAGE = "docker.io/library/redis:8-alpine"


def _get_repo_root() -> Path:
    """Return the repository root directory.

    Walks up until a ``.git`` directory is found (repo root anchor).
    """
    for parent in Path(__file__).resolve().parents:
        if (parent / ".git").exists():
            return parent
    return Path(__file__).resolve().parents[5]  # Fallback


@pytest.fixture(scope="session")
def shared_network() -> Iterator[Network]:
    """Provide a shared Docker/Podman network for inter-container communication.

    Session-scoped: the network is created once per ``pytest`` run and removed
    after all tests complete. All containers that need to communicate must be
    attached to this network.

    Yields:
        A running ``testcontainers`` ``Network`` instance.
    """
    with Network() as network:
        yield network


@pytest.fixture(scope="session")
def station_db(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Provide a session-scoped station database file (SQLite, ADR-0037).

    One file per ``pytest`` process, so every xdist worker has its own.  The
    schema is created by the first connection, exactly as on a station.
    Point services at it with ``SILVASONIC_DB_PATH`` or create an engine
    with ``silvasonic.core.database.create_station_engine(station_db)``.

    Yields:
        Path of the database file (it may not exist until first connect).
    """
    yield tmp_path_factory.mktemp("database") / "silvasonic.db"


@pytest.fixture(scope="session")
def redis_container(shared_network: Network) -> Iterator[RedisContainer]:
    """Provide a session-scoped Redis container on the shared network.

    Network aliases ``silvasonic-redis`` and ``redis`` allow other containers
    or test code to resolve Redis by name inside the shared network.

    Yields:
        A running ``RedisContainer`` instance.
    """
    container = RedisContainer(REDIS_IMAGE)
    container.with_network(shared_network)
    container.with_network_aliases("silvasonic-redis", "redis")

    with container:
        yield container


@contextmanager
def restartable_redis() -> Generator[RedisContainer]:
    """Run a Redis container of its own whose host port survives a restart.

    The shared ``redis_container`` maps a random host port, which a restart
    may change; this one binds a free port chosen up front, so clients keep
    their URL across :func:`restart_redis`, as on a station.

    Yields:
        A running ``RedisContainer`` instance.
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    container = RedisContainer(REDIS_IMAGE).with_bind_ports(6379, port)
    with container:
        yield container


def restart_redis(container: RedisContainer, timeout: float = 30.0) -> None:
    """Restart a container from :func:`restartable_redis` and wait for it.

    Redis runs without persistence, so every key is gone afterwards.
    """
    container.get_wrapped_container().restart(timeout=1)
    host = container.get_container_host_ip()
    port = int(container.get_exposed_port(6379))
    deadline = time.monotonic() + timeout
    while True:
        try:
            with redis.Redis(host=host, port=port, socket_connect_timeout=1) as client:
                if client.ping():
                    return
        except redis.RedisError:
            if time.monotonic() > deadline:
                raise
        time.sleep(0.2)
