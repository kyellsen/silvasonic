"""Which routes each listener mounts, and where each listens by default."""

from pathlib import Path

import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from silvasonic.fleet.app import FleetServer, admin_app, create_app, public_app
from silvasonic.fleet.database import create_fleet_engine
from silvasonic.fleet.deps import API_PREFIX
from silvasonic.fleet.settings import FleetServerSettings

#: Everything a station and an outside monitor call; the public listener's whole surface.
PUBLIC = frozenset(
    {
        ("POST", API_PREFIX + "/reports"),
        ("GET", API_PREFIX + "/info"),
        ("GET", API_PREFIX + "/health"),
    }
)


def _routes(app: FastAPI) -> set[tuple[str, str]]:
    """Every operation of ``app``.

    Read from the schema, not by walking ``app.routes``: FastAPI 0.165 keeps
    included routers nested there (as ``services/api`` notes too).  The
    schema leaves out ``/healthy``, the container's probe on the admin
    listener; the integration tests request it.
    """
    return {
        (method.upper(), path) for path, item in app.openapi()["paths"].items() for method in item
    }


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FleetServer:
    for name in ("HOST", "PORT", "ADMIN_HOST", "ADMIN_PORT"):
        monkeypatch.delenv(f"SILVASONIC_FLEET_SERVER_{name}", raising=False)
    settings = FleetServerSettings(DB_PATH=tmp_path / "unused.db")
    engine = create_fleet_engine(settings.DB_PATH)
    return FleetServer(settings, engine=engine, reader=engine)


@pytest.mark.unit
class TestRoutes:
    def test_the_public_listener_mounts_the_report_info_and_health_and_nothing_else(
        self, server: FleetServer
    ) -> None:
        assert _routes(public_app(server)) == PUBLIC

    def test_the_admin_listener_mounts_the_whole_contract(self, server: FleetServer) -> None:
        admin = _routes(admin_app(server))

        assert admin > PUBLIC
        assert ("DELETE", API_PREFIX + "/stations/{station_id}") in admin
        assert ("POST", API_PREFIX + "/station-tokens") in admin

    def test_the_app_for_tests_is_the_admin_listener(self, server: FleetServer) -> None:
        assert _routes(create_app(server.settings)) == _routes(admin_app(server))

    def test_both_applications_share_one_server(self, server: FleetServer) -> None:
        """One database, one clock, one watch: a report on one is read on the other."""
        public, admin = public_app(server), admin_app(server)

        assert public.state.server is admin.state.server is server
        assert public.state.watch is admin.state.watch is server.watch


@pytest.mark.unit
class TestDefaults:
    def test_reading_and_administration_listen_on_loopback_unless_set(
        self, server: FleetServer
    ) -> None:
        assert server.settings.ADMIN_HOST == "127.0.0.1"
        assert not server.settings.admin_on_every_address

    def test_the_public_listener_listens_on_every_address(self, server: FleetServer) -> None:
        assert (server.settings.HOST, server.settings.PORT) == ("0.0.0.0", 8000)
        assert server.settings.ADMIN_PORT == 8001

    @pytest.mark.parametrize("host", ["0.0.0.0", "::", ""])
    def test_an_admin_address_of_every_interface_is_noticed(self, host: str) -> None:
        assert FleetServerSettings(ADMIN_HOST=host).admin_on_every_address

    def test_both_listeners_cannot_share_a_port(self) -> None:
        with pytest.raises(ValidationError, match="must differ"):
            FleetServerSettings(PORT=9000, ADMIN_PORT=9000)

    def test_both_may_take_a_free_port_of_the_system(self) -> None:
        settings = FleetServerSettings(PORT=0, ADMIN_PORT=0)
        assert (settings.PORT, settings.ADMIN_PORT) == (0, 0)
