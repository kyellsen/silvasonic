"""Unit tests for the workspace-name suffix of ``container_spec`` (K-02)."""

import pytest
from silvasonic.controller.container_spec import generate_workspace_name
from silvasonic.core.database.models.system import Microphone


def _mic(bus_path: str, workspace_name: str | None = None) -> Microphone:
    return Microphone(
        hardware_id=f"0d8c-0014-port{bus_path}",
        hardware={"usb_serial": None, "usb_bus_path": bus_path, "alsa_card_index": 2},
        workspace_name=workspace_name,
    )


@pytest.mark.unit
class TestWorkspaceNameSuffix:
    def test_hub_ports_get_distinct_names(self) -> None:
        """Serial-less microphones on one hub must not share a workspace name."""
        names = {
            generate_workspace_name("generic_usb", _mic(f"1-1.{port}")) for port in range(1, 5)
        }
        assert names == {
            "generic-usb-p1d1d1",
            "generic-usb-p1d1d2",
            "generic-usb-p1d1d3",
            "generic-usb-p1d1d4",
        }

    def test_short_bus_path_name_is_unchanged(self) -> None:
        """A direct port keeps the name the 4-character scheme gave it."""
        assert generate_workspace_name("rode_nt_usb", _mic("3-6")) == "rode-nt-usb-p3d6"

    def test_stored_legacy_name_is_kept(self) -> None:
        """An enrolled microphone keeps its stored, formerly truncated name."""
        mic = _mic("1-1.2", workspace_name="generic-usb-p1d1")
        assert generate_workspace_name("generic_usb", mic) == "generic-usb-p1d1"

    def test_a_stored_name_is_the_identity(self) -> None:
        """A changed profile keeps the stored name: it is never derived again."""
        mic = _mic("1-1.2", workspace_name="old-profile-p1d1")
        assert generate_workspace_name("generic_usb", mic) == "old-profile-p1d1"

    def test_stored_numbered_name_is_kept(self) -> None:
        """A name the scan numbered because another microphone held it stays."""
        mic = _mic("1-1", workspace_name="generic-usb-p1d1-2")
        assert generate_workspace_name("generic_usb", mic) == "generic-usb-p1d1-2"
        assert generate_workspace_name("rode_nt_usb", mic) == "generic-usb-p1d1-2"

    def test_without_serial_or_bus_path_the_card_index_names(self) -> None:
        """The last fallback, unstable across reboots (review L4)."""
        mic = Microphone(
            hardware_id="0d8c-0014-card3",
            hardware={"usb_serial": None, "usb_bus_path": None, "alsa_card_index": 3},
        )
        assert generate_workspace_name("generic_usb", mic) == "generic-usb-c003"

    def test_empty_hardware_names_card_zero(self) -> None:
        mic = Microphone(hardware_id="0d8c-0014-none", hardware={})
        assert generate_workspace_name("generic_usb", mic) == "generic-usb-c000"
