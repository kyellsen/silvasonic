"""Reading the host name out of a ``Host`` header and out of the setting."""

import pytest
from silvasonic.fleet.hosts import host_name, host_names


@pytest.mark.unit
class TestHostNames:
    @pytest.mark.parametrize(
        ("header", "name"),
        [
            ("Fleet.Example.org", "fleet.example.org"),
            ("fleet.example.org:443", "fleet.example.org"),
            ("localhost.", "localhost"),
            ("[::1]:8001", "[::1]"),
            ("[::1]", "[::1]"),
            ("", ""),
        ],
    )
    def test_the_name_is_taken_without_its_port(self, header: str, name: str) -> None:
        assert host_name(header) == name

    def test_a_setting_is_split_at_commas(self) -> None:
        assert host_names(" a.example , [::1],, ") == {"a.example", "[::1]"}
