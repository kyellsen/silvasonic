"""Smoke tests: the fleet server starts from its built image (ADR-0047).

``tests/system/test_fleet_reporting.py`` has a station report to a fleet
server; these only check that the fleet server image starts, passes its
compose healthcheck, and serves the Console build on the admin listener only.
"""

import httpx
import pytest
from testcontainers.core.container import DockerContainer

HEALTH = "/api/v1/health"


def _url(container: DockerContainer, port: int) -> str:
    return f"http://{container.get_container_host_ip()}:{int(container.get_exposed_port(port))}"


@pytest.mark.smoke
class TestFleetServer:
    def test_the_public_listener_is_healthy_as_deploy_fleet_checks_it(
        self, fleet_server_container: DockerContainer
    ) -> None:
        """The healthcheck of ``deploy/fleet/compose.yml``, run inside the container."""
        code, output = fleet_server_container.exec(
            ["curl", "-fsS", f"http://127.0.0.1:8000{HEALTH}"]
        )

        assert code == 0, output.decode(errors="replace")

    def test_both_listeners_answer_health(self, fleet_server_container: DockerContainer) -> None:
        public = httpx.get(_url(fleet_server_container, 8000) + HEALTH, timeout=5.0)
        admin = httpx.get(_url(fleet_server_container, 8001) + HEALTH, timeout=5.0)

        assert public.status_code == 200, public.text
        assert admin.status_code == 200, admin.text

    def test_the_admin_listener_serves_the_console_build(
        self, fleet_server_container: DockerContainer
    ) -> None:
        """The image carries the Console; the public listener does not serve it."""
        page = httpx.get(_url(fleet_server_container, 8001) + "/", timeout=5.0)
        public = httpx.get(_url(fleet_server_container, 8000) + "/", timeout=5.0)

        assert page.status_code == 200
        assert page.headers["content-type"].startswith("text/html")
        assert public.status_code == 404
