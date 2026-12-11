"""Where the agent may report to, and with what (ADR-0047 §2.2)."""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError
from silvasonic.api.auth.crypto import generate_api_token
from silvasonic.api.auth.tokens import _stage_secret_file
from silvasonic.fleet_agent.settings import (
    FleetAgentSettings,
    ServiceSettings,
    describe,
    is_local_host,
    load_settings,
)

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
@pytest.mark.usefixtures("clear_fleet_env")
class TestLoadCredentialFleetToken:
    """Systemd LoadCredential=fleet-token support (ADR-0042 §2.4, §2.10, Ruling E-4)."""

    @pytest.mark.parametrize("suffix", ["", "\n", "\r\n", "  \t\n"])
    def test_credential_file_takes_precedence_over_env_and_strips_trailing_whitespace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
    ) -> None:
        cred_token = "sft_" + "c" * 43
        env_token = "sft_" + "e" * 43
        cred_file = tmp_path / "fleet-token"
        cred_file.write_text(f"{cred_token}{suffix}", encoding="utf-8")
        cred_file.chmod(0o600)

        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", env_token)

        settings = FleetAgentSettings()

        assert settings.TOKEN.get_secret_value() == cred_token

    def test_credential_file_written_with_api_secret_file_format_is_accepted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Accepts the exact mode-0600 + trailing-newline format written by API's writer."""
        cred_token = "sft_" + "f" * 43
        target = tmp_path / "fleet-token"
        staged = _stage_secret_file(target, cred_token)
        os.replace(staged, target)

        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")

        settings = FleetAgentSettings()

        assert settings.TOKEN.get_secret_value() == cred_token

    def test_station_api_sst_token_file_is_refused_as_fleet_token_without_leaking(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A Station API ``sst_`` file must never be accepted as the fleet ``sft_`` token."""
        api_secret, _, _ = generate_api_token()
        target = tmp_path / "fleet-token"
        staged = _stage_secret_file(target, api_secret)
        os.replace(staged, target)

        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", TOKEN)

        _, settings, reason = load_settings()

        assert settings is None
        assert reason is not None
        assert "TOKEN" in reason
        assert "does not start with sft_" in reason
        assert api_secret not in reason
        assert api_secret[4:16] not in reason

    @pytest.mark.parametrize("cred_dir_val", [None, "", "   "])
    def test_falls_back_to_env_when_credentials_directory_unset_or_blank(
        self, monkeypatch: pytest.MonkeyPatch, cred_dir_val: str | None
    ) -> None:
        if cred_dir_val is None:
            monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        else:
            monkeypatch.setenv("CREDENTIALS_DIRECTORY", cred_dir_val)
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", TOKEN)

        settings = FleetAgentSettings()

        assert settings.TOKEN.get_secret_value() == TOKEN

    def test_falls_back_to_env_when_credential_dir_or_file_is_absent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", TOKEN)

        # Missing directory
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path / "does-not-exist"))
        assert FleetAgentSettings().TOKEN.get_secret_value() == TOKEN

        # Existing directory without fleet-token file
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        assert FleetAgentSettings().TOKEN.get_secret_value() == TOKEN

    def test_invalid_token_in_credential_file_never_leaks_and_does_not_fall_back_to_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bad_secret = "ghp_invented_secret_value_987654321"
        (tmp_path / "fleet-token").write_text(f"{bad_secret}\n", encoding="utf-8")

        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", TOKEN)

        with pytest.raises(ValidationError) as exc_info:
            FleetAgentSettings()
        assert bad_secret not in str(exc_info.value)
        assert "invented_secret" not in str(exc_info.value)

        described = describe(exc_info.value)
        assert "TOKEN" in described
        assert bad_secret not in described
        assert "invented_secret" not in described

        _, settings, reason = load_settings()
        assert settings is None
        assert reason is not None and "TOKEN" in reason
        assert bad_secret not in reason

    def test_credential_with_embedded_control_chars_is_refused_without_leaking(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        malformed = "sft_invented_part\r\nX-Injected: evil_marker\n"
        (tmp_path / "fleet-token").write_text(malformed, encoding="utf-8")

        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", TOKEN)

        _, settings, reason = load_settings()

        assert settings is None
        assert reason is not None and "TOKEN" in reason
        assert "whitespace or control" in reason
        assert "invented_part" not in reason
        assert "evil_marker" not in reason

    def test_invalid_utf8_in_credential_file_is_refused_without_leaking_bytes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sentinel = "INVENTED_BINARY_SECRET_MARKER"
        (tmp_path / "fleet-token").write_bytes(b"\x80\xff" + sentinel.encode("ascii"))

        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", TOKEN)

        _, settings, reason = load_settings()

        assert settings is None
        assert reason is not None and "TOKEN" in reason
        assert sentinel not in reason
        assert "\\x80" not in reason

    @pytest.mark.parametrize("content", ["", "   \n\t\r\n"])
    def test_empty_credential_file_refused_without_env_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
    ) -> None:
        (tmp_path / "fleet-token").write_text(content, encoding="utf-8")

        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", TOKEN)

        _, settings, reason = load_settings()

        assert settings is None
        assert reason is not None and "TOKEN" in reason

    def test_oversized_credential_file_refused_without_leaking(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        oversized = "sft_" + "q" * 5000
        (tmp_path / "fleet-token").write_text(oversized, encoding="utf-8")

        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", TOKEN)

        _, settings, reason = load_settings()

        assert settings is None
        assert reason is not None and "TOKEN" in reason
        assert "maximum size" in reason
        assert "qqqqqq" not in reason

    def test_non_regular_credential_paths_refused_without_blocking(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", TOKEN)

        dir_case = tmp_path / "dir_case"
        (dir_case / "fleet-token").mkdir(parents=True)
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(dir_case))
        _, settings, reason = load_settings()
        assert settings is None
        assert reason is not None and "TOKEN" in reason

        fifo_case = tmp_path / "fifo_case"
        fifo_case.mkdir()
        os.mkfifo(fifo_case / "fleet-token")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(fifo_case))
        _, settings, reason = load_settings()
        assert settings is None
        assert reason is not None and "TOKEN" in reason

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores mode 0o000 permissions")
    def test_unreadable_credential_file_and_dir_degrade_cleanly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SILVASONIC_FLEET_URL", "https://fleet.example.org")
        monkeypatch.setenv("SILVASONIC_FLEET_TOKEN", TOKEN)

        # Unreadable file
        file_dir = tmp_path / "unreadable_file"
        file_dir.mkdir()
        cred_file = file_dir / "fleet-token"
        cred_file.write_text(f"{TOKEN}\n", encoding="utf-8")
        cred_file.chmod(0o000)
        try:
            monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(file_dir))
            _, settings, reason = load_settings()
            assert settings is None
            assert reason is not None and "TOKEN" in reason
            assert TOKEN not in reason
        finally:
            cred_file.chmod(0o600)

        # Unsearchable directory
        locked_dir = tmp_path / "locked_dir"
        locked_dir.mkdir()
        (locked_dir / "fleet-token").write_text(f"{TOKEN}\n", encoding="utf-8")
        locked_dir.chmod(0o000)
        try:
            monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(locked_dir))
            _, settings, reason = load_settings()
            assert settings is None
            assert reason is not None and "TOKEN" in reason
            assert TOKEN not in reason
        finally:
            locked_dir.chmod(0o700)

        # Non-directory CREDENTIALS_DIRECTORY
        not_a_dir = tmp_path / "plain_file"
        not_a_dir.write_text("x", encoding="utf-8")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(not_a_dir))
        _, settings, reason = load_settings()
        assert settings is None
        assert reason is not None and "TOKEN" in reason

    def test_explicit_init_token_takes_precedence_over_credentials_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cred_token = "sft_" + "c" * 43
        explicit_token = "sft_" + "x" * 43
        (tmp_path / "fleet-token").write_text(f"{cred_token}\n", encoding="utf-8")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))

        settings = FleetAgentSettings(
            URL="https://fleet.example.org",
            TOKEN=SecretStr(explicit_token),
        )

        assert settings.TOKEN.get_secret_value() == explicit_token

    def test_empty_redis_url_is_accepted_for_native_mode(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SILVASONIC_REDIS_URL", "")
        assert ServiceSettings().REDIS_URL == ""


@pytest.mark.unit
class TestLocalHost:
    @pytest.mark.parametrize("host", ["localhost", "fleet", "10.0.0.4", "::1", "fd00::1"])
    def test_local(self, host: str) -> None:
        assert is_local_host(host)

    @pytest.mark.parametrize("host", ["fleet.example.org", "8.8.8.8", "2606:4700::1111", ""])
    def test_not_local(self, host: str) -> None:
        assert not is_local_host(host)
