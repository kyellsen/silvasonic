"""Reading the host name out of a ``Host`` header and out of the setting."""

from pathlib import Path

import pytest
from pydantic import ValidationError
from silvasonic.fleet.__main__ import main
from silvasonic.fleet.hosts import host_name
from silvasonic.fleet.settings import FleetServerSettings


def _settings(tmp_path: Path, hostnames: str) -> FleetServerSettings:
    return FleetServerSettings(DB_PATH=tmp_path / "fleet.db", ADMIN_HOSTNAMES=hostnames)


@pytest.mark.unit
class TestTheHostHeader:
    @pytest.mark.parametrize(
        ("header", "name"),
        [
            ("Fleet.Example.org", "fleet.example.org"),
            ("fleet.example.org:443", "fleet.example.org"),
            ("localhost.", "localhost"),
            ("[::1]:8001", "[::1]"),
            ("[::1]", "[::1]"),
            ("[0:0:0:0:0:0:0:1]:8001", "[::1]"),
            ("", ""),
        ],
    )
    def test_the_name_is_taken_without_its_port(self, header: str, name: str) -> None:
        assert host_name(header) == name


@pytest.mark.unit
class TestTheSetting:
    @pytest.mark.parametrize(
        ("setting", "names"),
        [
            ("localhost,127.0.0.1,[::1]", {"localhost", "127.0.0.1", "[::1]"}),
            (
                " Fleet.Example.org. , station-hub.tail0.ts.net",
                {"fleet.example.org", "station-hub.tail0.ts.net"},
            ),
            ("::1", {"[::1]"}),
            ("fd7a:115c:a1e0::1", {"[fd7a:115c:a1e0::1]"}),
            ("[FD7A:115C:A1E0:0:0:0:0:1]", {"[fd7a:115c:a1e0::1]"}),
            ("100.64.0.7", {"100.64.0.7"}),
        ],
    )
    def test_names_and_addresses_are_written_as_a_host_header_names_them(
        self, tmp_path: Path, setting: str, names: set[str]
    ) -> None:
        """An IPv6 address counts with and without brackets."""
        assert _settings(tmp_path, setting).admin_hostnames == names

    @pytest.mark.parametrize(
        "setting",
        [
            "",
            " ",
            "localhost,",
            "localhost,,127.0.0.1",
            "*",
            "*.example.org",
            "http://fleet.example.org",
            "fleet.example.org:443",
            "127.0.0.1:8001",
            "[::1]:8001",
            "fleet.example.org/console",
            "[::1",
            "evil@localhost",
            "two names",
            "-leading.example",
        ],
    )
    def test_an_entry_that_would_match_nothing_or_too_much_is_refused(
        self, tmp_path: Path, setting: str
    ) -> None:
        """Empty would let a request without ``Host`` in; the rest would match nothing."""
        with pytest.raises(ValidationError, match="ADMIN_HOSTNAMES"):
            _settings(tmp_path, setting)

    def test_the_server_does_not_start_with_such_an_entry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SILVASONIC_FLEET_SERVER_DB_PATH", str(tmp_path / "fleet.db"))
        monkeypatch.setenv("SILVASONIC_FLEET_SERVER_ADMIN_HOSTNAMES", "localhost,*")

        with pytest.raises(ValidationError, match="ADMIN_HOSTNAMES entry '\\*'"):
            main(["serve"])
