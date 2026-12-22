"""Fixtures for smoke tests.

Station smoke tests (``test_native_*.py``) run native Stage 2 processes via
:class:`~silvasonic.test_utils.process_harness.NativeStationHarness` with zero
Podman and zero Redis.  The fleet server (``test_fleet.py``, ADR-0047) still
ships as a Podman container on its own host and uses ``fleet_server_container``
below.
"""

from collections.abc import Generator

import pytest
from silvasonic.test_utils.built_images import check_built_images, require_image
from silvasonic.test_utils.helpers import wait_for_http
from silvasonic.test_utils.stack import container as _container
from testcontainers.core.container import DockerContainer


@pytest.fixture(scope="session", autouse=True)
def _images_of_this_build() -> None:
    """Fail before the first test if the fleet image built by this run is stale.

    Two gate runs on 2026-12-06 tested an older build under the same name.
    """
    check_built_images("Smoke tests")


@pytest.fixture()
def fleet_server_container() -> Generator[DockerContainer]:
    """Start the fleet server from its image, both listeners reachable from the host.

    The fleet server runs on a host of its own (``deploy/fleet/``), not in the
    station's stack, so it gets no station network.  Its database lies in a
    tmpfs.  The listener for reading and administration binds every address of
    the container here, so the test reaches it through its published port; it
    still answers loopback host names only, its default.
    """
    require_image("silvasonic_fleet")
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
