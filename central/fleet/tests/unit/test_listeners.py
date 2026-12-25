"""Which routes each listener mounts, and where each listens by default."""

from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from silvasonic.fleet.app import FleetServer, admin_app, create_app, public_app
from silvasonic.fleet.database import create_fleet_engine
from silvasonic.fleet.deps import API_PREFIX
from silvasonic.fleet.listeners import Listeners
from silvasonic.fleet.settings import FleetServerSettings
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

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
    for name in ("HOST", "PORT", "ADMIN_HOST", "ADMIN_PORT", "FORWARDED_ALLOW_IPS"):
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


async def _client_seen(listener: Any, client: str, forwarded_for: str) -> str:
    """The client address the listener's application sees behind ``client``."""
    config = listener.config
    if not config.loaded:
        config.load()
    seen: dict[str, Any] = {}

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        return None

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        seen["client"] = scope["client"][0]

    # The middleware Uvicorn wraps around the application, with the
    # listener's own settings; the application itself is replaced by a probe.
    middleware = config.loaded_app
    while not isinstance(middleware, ProxyHeadersMiddleware):
        middleware = middleware.app
    middleware.app = app
    scope = {
        "type": "http",
        "client": (client, 50000),
        "headers": [(b"x-forwarded-for", forwarded_for.encode())],
        "scheme": "http",
    }
    await middleware(scope, receive, send)
    return str(seen["client"])


@pytest.mark.unit
class TestForwardedHeaders:
    async def test_a_stranger_cannot_name_another_client(self, server: FleetServer) -> None:
        """Before review finding 12, any client wrote the address it liked into the log."""
        listeners = Listeners(server)
        for listener in (listeners.public, listeners.admin):
            assert await _client_seen(listener, "203.0.113.7", "198.51.100.1") == "203.0.113.7"

    async def test_the_proxy_on_this_machine_names_the_client(self, server: FleetServer) -> None:
        listeners = Listeners(server)
        for listener in (listeners.public, listeners.admin):
            assert await _client_seen(listener, "127.0.0.1", "198.51.100.1") == "198.51.100.1"

    def test_everyone_is_trusted_only_when_set_so(
        self, server: FleetServer, tmp_path: Path
    ) -> None:
        settings = FleetServerSettings(DB_PATH=tmp_path / "unused.db", FORWARDED_ALLOW_IPS="*")
        engine = create_fleet_engine(settings.DB_PATH)
        listeners = Listeners(FleetServer(settings, engine=engine, reader=engine))
        assert listeners.public.config.forwarded_allow_ips == "*"
        assert server.settings.FORWARDED_ALLOW_IPS == "127.0.0.1"


@pytest.mark.unit
class TestAccessLog:
    """F4: Uvicorn's HTTP access log is off by default so station addresses are not logged."""

    def test_access_log_is_off_by_default(
        self, server: FleetServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SILVASONIC_FLEET_ACCESS_LOG", raising=False)
        monkeypatch.delenv("SILVASONIC_FLEET_SERVER_ACCESS_LOG", raising=False)
        listeners = Listeners(server)
        assert server.settings.ACCESS_LOG is False
        assert listeners.public.config.access_log is False
        assert listeners.admin.config.access_log is False

    @pytest.mark.parametrize(
        "env_var",
        ["SILVASONIC_FLEET_ACCESS_LOG", "SILVASONIC_FLEET_SERVER_ACCESS_LOG"],
    )
    def test_access_log_can_be_enabled_by_env_var(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_var: str
    ) -> None:
        monkeypatch.delenv("SILVASONIC_FLEET_ACCESS_LOG", raising=False)
        monkeypatch.delenv("SILVASONIC_FLEET_SERVER_ACCESS_LOG", raising=False)
        monkeypatch.setenv(env_var, "true")
        settings = FleetServerSettings(DB_PATH=tmp_path / "unused.db")
        engine = create_fleet_engine(settings.DB_PATH)
        listeners = Listeners(FleetServer(settings, engine=engine, reader=engine))
        assert settings.ACCESS_LOG is True
        assert listeners.public.config.access_log is True
        assert listeners.admin.config.access_log is True

    def test_unprefixed_access_log_env_var_is_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2: unprefixed ACCESS_LOG in env must not enable IP logging (AGENTS.md §7)."""
        monkeypatch.delenv("SILVASONIC_FLEET_ACCESS_LOG", raising=False)
        monkeypatch.delenv("SILVASONIC_FLEET_SERVER_ACCESS_LOG", raising=False)
        monkeypatch.setenv("ACCESS_LOG", "true")
        settings = FleetServerSettings(DB_PATH=tmp_path / "unused.db")
        assert settings.ACCESS_LOG is False
