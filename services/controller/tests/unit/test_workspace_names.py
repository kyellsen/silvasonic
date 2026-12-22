"""Unit tests for workspace naming helpers (``workspace_names.py``, K-02)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from silvasonic.controller.recorder_config import build_recorder_config
from silvasonic.controller.workspace_names import generate_workspace_name
from silvasonic.core.database.models.system import Microphone


def _mic(bus_path: str, workspace_name: str | None = None) -> Microphone:
    return Microphone(
        hardware_id=f"0d8c-0014-port{bus_path}",
        hardware={"usb_serial": None, "usb_bus_path": bus_path, "alsa_card_index": 2},
        workspace_name=workspace_name,
    )


@pytest.mark.unit
class TestWorkspaceNameSuffix:
    """K-02: serial, hub-port, stored-name, and card-index fallback rules."""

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


@pytest.mark.unit
class TestWorkspaceNameContract:
    """Verify generate_workspace_name matches ``build_recorder_config().workspace_name``."""

    def test_workspace_name_matches_config_dir_serial(self) -> None:
        """generate_workspace_name matches build_recorder_config workspace_name (serial)."""
        microphone = MagicMock()
        microphone.hardware_id = "0869-0389-00000000034F"
        microphone.workspace_name = None
        microphone.hardware = {
            "alsa_device": "hw:2,0",
            "usb_serial": "00000000034F",
            "usb_vendor_id": "0869",
            "usb_product_id": "0389",
        }

        profile = MagicMock()
        profile.slug = "ultramic_384_evo"
        profile.config = {"audio": {"sample_rate_hz": 384000, "channels": 1}}

        ws = generate_workspace_name(profile.slug, microphone)
        cfg = build_recorder_config(microphone, profile)

        assert ws == cfg.workspace_name
        assert ws == "ultramic-384-evo-034f"

    def test_workspace_name_matches_config_dir_bus_path(self) -> None:
        """generate_workspace_name matches build_recorder_config workspace_name (bus path)."""
        microphone = MagicMock()
        microphone.hardware_id = "19f7-0003-port3-6"
        microphone.workspace_name = None
        microphone.hardware = {
            "alsa_device": "hw:1,0",
            "usb_vendor_id": "19f7",
            "usb_product_id": "0003",
            "usb_bus_path": "3-6",
        }

        profile = MagicMock()
        profile.slug = "rode_nt_usb"
        profile.config = {"audio": {"sample_rate_hz": 48000, "channels": 2}}

        ws = generate_workspace_name(profile.slug, microphone)
        cfg = build_recorder_config(microphone, profile)

        assert ws == cfg.workspace_name
        assert ws == "rode-nt-usb-p3d6"
