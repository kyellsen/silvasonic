"""The stack the e2e tests drive the Station app on.

A seeded station (``_seed.py``) behind the API and the gateway as built, on a
network of its own; the browser is the pinned Playwright image
(``_browser.py``) on the same network.  Everything is removed when the session
ends: containers and network by their context managers, the database and the
workspaces with their directory.
"""

import asyncio
import shutil
from collections.abc import Callable, Generator
from dataclasses import dataclass

import pytest
from silvasonic.test_utils.built_images import check_built_images
from silvasonic.test_utils.stack import (
    GATEWAY_TEST_PASSWORD,
    GATEWAY_TEST_USER,
    api_on,
    gateway_on,
    redis_on,
)
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network

from ._browser import missing_prerequisite
from ._seed import SeededStation, seed

#: The gateway's name on the stack's network, the browser's base URL host.
GATEWAY_ALIAS = "test-gateway"


def _container_tail(name: str, container: DockerContainer, *, lines: int = 40) -> str:
    """Return container status plus the tail of its stdout/stderr logs."""
    try:
        wrapped = container.get_wrapped_container()
        wrapped.reload()
        status = wrapped.status
    except Exception as exc:
        status = f"status-error({exc})"
    try:
        stdout, stderr = container.get_logs()
        combined = (stdout + stderr).decode(errors="replace").splitlines()
        tail = "\n".join(combined[-lines:]) if combined else "(no logs)"
    except Exception as exc:
        tail = f"(log-error: {exc})"
    return f"[{name} status={status}]\n{tail}"


@dataclass(frozen=True)
class Stack:
    """What a test needs to reach the running stack."""

    network: Network
    #: The base URL inside the stack's network (the browser's view).
    base_url: str
    #: The gateway's address from the host, for a test that asks it directly.
    host_url: str
    station: SeededStation
    #: Snapshot of API and gateway container status + tail logs on failure.
    diagnostics: Callable[[], str] = lambda: ""


@pytest.fixture(scope="session", autouse=True)
def _images_of_this_build() -> None:
    """Fail before the first test if the images to start are not this run's build."""
    check_built_images("E2E tests")


@pytest.fixture(scope="session")
def _browser_ready() -> None:
    """Fail before starting containers if the browser run cannot happen here."""
    missing = missing_prerequisite()
    if missing is not None:
        pytest.fail(f"E2E browser run impossible: {missing}")


@pytest.fixture(scope="session")
def gateway_credentials() -> tuple[str, str]:
    """The (user, plaintext password) of the gateway's test login: ``httpCredentials``."""
    return (GATEWAY_TEST_USER, GATEWAY_TEST_PASSWORD)


@pytest.fixture(scope="session")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Generator[Stack]:
    """The seeded station behind the API and the gateway, for the whole session."""
    root = tmp_path_factory.mktemp("e2e-station")
    database, workspace = root / "database", root / "workspace"
    for directory in (database, workspace / "recorder", workspace / "birdnet"):
        directory.mkdir(parents=True)
    try:
        station = asyncio.run(seed(database, workspace))
        with (
            Network() as network,
            redis_on(network),
            api_on(network, database, workspace) as api,
            gateway_on(network, GATEWAY_ALIAS) as gateway,
        ):
            host = gateway.get_container_host_ip()
            yield Stack(
                network=network,
                base_url=f"http://{GATEWAY_ALIAS}",
                host_url=f"http://{host}:{gateway.get_exposed_port(80)}",
                station=station,
                diagnostics=lambda: "\n\n".join(
                    (
                        _container_tail("api", api),
                        _container_tail("gateway", gateway),
                    )
                ),
            )
    finally:
        # Database with its WAL, the recordings and the clip.
        shutil.rmtree(root, ignore_errors=True)
