"""Where the agent may report to, and with what (ADR-0047 §2.2)."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from silvasonic.fleet_agent.settings import FleetAgentSettings, is_local_host

TOKEN = "sft_" + "a" * 43


def _settings(**values: Any) -> FleetAgentSettings:
    return FleetAgentSettings.model_validate(
        {"URL": "https://fleet.example.org", "TOKEN": TOKEN} | values
    )


@pytest.mark.unit
@pytest.mark.usefixtures("clear_fleet_env")
class TestSettings:
    def test_an_https_address_and_a_token_are_enough(self) -> None:
        settings = _settings(URL="https://fleet.example.org/")

        assert settings.URL == "https://fleet.example.org"
        assert settings.REPORT_INTERVAL_S == 60
        assert settings.STATION_API_URL == "http://api:8000"

    def test_without_address_or_token_the_agent_does_not_start(self) -> None:
        with pytest.raises(ValidationError):
            FleetAgentSettings()  # the point of the test

    def test_a_token_of_something_else_is_refused_without_showing_it(self) -> None:
        with pytest.raises(ValidationError, match="is no station token") as refused:
            _settings(TOKEN="sst_s3cr3t")

        assert "s3cr3t" not in str(refused.value)

    def test_the_token_does_not_appear_in_the_settings_text(self) -> None:
        assert TOKEN not in repr(_settings())

    def test_an_interval_shorter_than_a_minute_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            _settings(REPORT_INTERVAL_S=30)

    def test_plain_http_needs_to_be_allowed(self) -> None:
        with pytest.raises(ValidationError, match="ALLOW_HTTP"):
            _settings(URL="http://192.168.1.20:8000")

    @pytest.mark.parametrize(
        "url", ["http://192.168.1.20:8000", "http://127.0.0.1:8000", "http://fleet:8000"]
    )
    def test_plain_http_is_allowed_in_the_stations_own_network(self, url: str) -> None:
        assert url == _settings(URL=url, ALLOW_HTTP=True).URL

    @pytest.mark.parametrize("url", ["http://fleet.example.org", "http://9.9.9.9"])
    def test_plain_http_to_a_public_address_is_refused_even_when_allowed(self, url: str) -> None:
        with pytest.raises(ValidationError, match="own network only"):
            _settings(URL=url, ALLOW_HTTP=True)

    @pytest.mark.parametrize("url", ["fleet.example.org", "ftp://fleet.example.org", "https://"])
    def test_what_is_no_address_is_refused(self, url: str) -> None:
        with pytest.raises(ValidationError, match="https://"):
            _settings(URL=url)

    def test_redis_comes_from_the_stations_own_variable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SILVASONIC_REDIS_URL", "redis://redis:6379/0")

        assert _settings().REDIS_URL == "redis://redis:6379/0"

    def test_the_environment_is_read(
        self, monkeypatch: pytest.MonkeyPatch, clear_fleet_env: Callable[[], None]
    ) -> None:
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", TOKEN)

        settings = FleetAgentSettings()  # from the environment

        assert settings.TOKEN.get_secret_value() == TOKEN

    def test_station_token_path_defaults_to_none(self) -> None:
        assert _settings().STATION_TOKEN_PATH is None

    def test_station_token_path_is_read_from_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", TOKEN)
        monkeypatch.setenv(
            "SILVASONIC_FLEET_STATION_TOKEN_PATH",
            "/run/silvasonic/api/fleet-agent.token",
        )

        settings = FleetAgentSettings()

        assert Path("/run/silvasonic/api/fleet-agent.token") == settings.STATION_TOKEN_PATH

    @pytest.mark.parametrize("raw", ["", "   ", "\t\n"])
    def test_blank_station_token_path_in_environment_is_treated_as_none(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", TOKEN)
        monkeypatch.setenv("SILVASONIC_FLEET_STATION_TOKEN_PATH", raw)

        settings = FleetAgentSettings()

        assert settings.STATION_TOKEN_PATH is None

    def test_station_token_path_strips_surrounding_whitespace(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", TOKEN)
        monkeypatch.setenv(
            "SILVASONIC_FLEET_STATION_TOKEN_PATH",
            "  /run/silvasonic/api/fleet-agent.token \n",
        )

        settings = FleetAgentSettings()

        assert Path("/run/silvasonic/api/fleet-agent.token") == settings.STATION_TOKEN_PATH


@pytest.mark.unit
class TestLocalHost:
    @pytest.mark.parametrize("host", ["localhost", "fleet", "10.0.0.4", "::1", "fd00::1"])
    def test_local(self, host: str) -> None:
        assert is_local_host(host)

    @pytest.mark.parametrize("host", ["fleet.example.org", "8.8.8.8", "2606:4700::1111", ""])
    def test_not_local(self, host: str) -> None:
        assert not is_local_host(host)
