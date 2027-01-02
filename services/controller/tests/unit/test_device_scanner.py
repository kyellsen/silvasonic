"""Unit tests for DeviceScanner — device detection and parsing.

All hardware (sysfs, /proc/asound) dependencies are mocked.
DB upsert tests are in test_microphone_repository.py.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from silvasonic.controller.device_scanner import (
    CardUnreadableError,
    DeviceInfo,
    DeviceScanError,
    DeviceScanner,
    UsbInfo,
    _get_usb_info_for_card,
    _read_sysfs,
    parse_asound_cards,
)

# Fictional VID/PID for test isolation (not real hardware).
_MOCK_VID = "16d0"
_MOCK_PID = "0b40"


# ===========================================================================
# DeviceInfo — stable_device_id
# ===========================================================================
@pytest.mark.unit
class TestDeviceInfo:
    """Tests for the DeviceInfo model and stable_device_id property."""

    def test_stable_id_with_serial(self) -> None:
        """Full USB identity: vendor-product-serial."""
        info = DeviceInfo(
            alsa_card_index=2,
            alsa_name="UltraMic 384K",
            alsa_device="hw:2,0",
            usb_vendor_id=_MOCK_VID,
            usb_product_id=_MOCK_PID,
            usb_serial="ABC123",
            usb_bus_path="1-3.2",
        )
        assert info.stable_device_id == f"{_MOCK_VID}-{_MOCK_PID}-ABC123"

    def test_stable_id_without_serial(self) -> None:
        """No serial → port-bound fallback."""
        info = DeviceInfo(
            alsa_card_index=2,
            alsa_name="UltraMic 384K",
            alsa_device="hw:2,0",
            usb_vendor_id=_MOCK_VID,
            usb_product_id=_MOCK_PID,
            usb_serial=None,
            usb_bus_path="1-3.2",
        )
        assert info.stable_device_id == f"{_MOCK_VID}-{_MOCK_PID}-port1-3.2"

    def test_stable_id_fallback(self) -> None:
        """No USB info → ALSA card index fallback."""
        info = DeviceInfo(
            alsa_card_index=5,
            alsa_name="Some Card",
            alsa_device="hw:5,0",
        )
        assert info.stable_device_id == "alsa-card5"

    def test_stable_id_empty_strings(self) -> None:
        """Empty string vendor/product treated as missing → falls through to next level."""
        info = DeviceInfo(
            alsa_card_index=3,
            alsa_name="Card",
            alsa_device="hw:3,0",
            usb_vendor_id="",
            usb_product_id="",
        )
        # Empty strings are falsy → fallback to alsa-card
        assert info.stable_device_id == "alsa-card3"


# ===========================================================================
# parse_asound_cards
# ===========================================================================
@pytest.mark.unit
class TestParseAsoundCards:
    """Tests for /proc/asound/cards parser."""

    def test_parse_single_usb_card(self) -> None:
        """One USB-Audio card is parsed correctly."""
        text = " 2 [UltraMic384K  ]: USB-Audio - UltraMic 384K\n"
        cards = parse_asound_cards(text)
        assert len(cards) == 1
        assert cards[0]["index"] == 2
        assert cards[0]["id"] == "UltraMic384K"
        assert cards[0]["driver"] == "USB-Audio"
        assert cards[0]["name"] == "UltraMic 384K"

    def test_parse_multiple_cards(self) -> None:
        """Multiple cards, mixed drivers."""
        text = (
            " 0 [PCH             ]: HDA-Intel - HDA Intel PCH\n"
            "                      HDA Intel PCH at 0xf7200000 irq 32\n"
            " 1 [HDMI            ]: HDA-Intel - HDA Intel HDMI\n"
            "                      HDA Intel HDMI at 0xf7214000 irq 33\n"
            " 2 [UltraMic384K    ]: USB-Audio - UltraMic 384K\n"
            "                      Dodotronic UltraMic384K at usb-0000:00:14-2\n"
        )
        cards = parse_asound_cards(text)
        assert len(cards) == 3
        assert cards[0]["driver"] == "HDA-Intel"
        assert cards[2]["driver"] == "USB-Audio"

    def test_parse_empty_string(self) -> None:
        """Empty string returns empty list."""
        assert parse_asound_cards("") == []

    def test_parse_indented_description_lines_ignored(self) -> None:
        """Indented continuation lines are not matched."""
        text = (
            " 0 [PCH             ]: HDA-Intel - HDA Intel PCH\n"
            "                      HDA Intel PCH at 0xf7200000 irq 32\n"
        )
        cards = parse_asound_cards(text)
        assert len(cards) == 1


# ===========================================================================
# _read_sysfs
# ===========================================================================
@pytest.mark.unit
class TestReadSysfs:
    """Tests for the _read_sysfs helper function."""

    def test_read_existing_file(self, tmp_path: Any) -> None:
        """Returns stripped content from an existing file."""
        f = tmp_path / "idVendor"
        f.write_text("  16d0\n")
        assert _read_sysfs(f) == "16d0"

    def test_read_missing_file(self, tmp_path: Any) -> None:
        """Returns None when file does not exist."""
        assert _read_sysfs(tmp_path / "nonexistent") is None

    def test_read_empty_file(self, tmp_path: Any) -> None:
        """Returns None when file is empty (after strip)."""
        f = tmp_path / "serial"
        f.write_text("   \n")
        assert _read_sysfs(f) is None

    def test_read_permission_error(self, tmp_path: Any) -> None:
        """A file that exists but cannot be read is an error, not an absent attribute."""
        f = tmp_path / "protected"
        f.write_text("secret")
        f.chmod(0o000)
        try:
            with pytest.raises(CardUnreadableError):
                _read_sysfs(f)
        finally:
            f.chmod(0o644)  # Restore for cleanup


# ===========================================================================
# _get_usb_info_for_card
# ===========================================================================
@pytest.mark.unit
class TestGetUsbInfoForCard:
    """Tests for _get_usb_info_for_card (sysfs USB parent lookup)."""

    def test_card_path_not_found(self) -> None:
        """A card gone from sysfs (unplugged while scanned) is unknown, not id-less."""
        with patch(
            "silvasonic.controller.device_scanner.Path",
        ) as mock_path_cls:
            mock_card_path = MagicMock()
            mock_card_path.exists.return_value = False
            mock_path_cls.return_value = mock_card_path

            with pytest.raises(CardUnreadableError):
                _get_usb_info_for_card(99)

    def test_usb_parent_found(self, tmp_path: Any) -> None:
        """Returns populated UsbInfo when USB parent is found in sysfs tree."""
        # Build a fake sysfs tree:
        # tmp_path/1-3.2/sound/card2
        usb_parent = tmp_path / "1-3.2"
        card_dir = usb_parent / "sound" / "card2"
        card_dir.mkdir(parents=True)

        # USB parent has subsystem symlink → usb, uevent, and USB attrs
        subsystem_target = tmp_path / "bus" / "usb"
        subsystem_target.mkdir(parents=True)
        (usb_parent / "subsystem").symlink_to(subsystem_target)
        (usb_parent / "uevent").write_text("DEVTYPE=usb_device\nDRIVER=usb\n")
        (usb_parent / "idVendor").write_text("16d0\n")
        (usb_parent / "idProduct").write_text("0b40\n")
        (usb_parent / "serial").write_text("ABC123\n")

        with patch(
            "silvasonic.controller.device_scanner.Path",
        ) as mock_path_cls:
            # First call: Path(f"/sys/...") → redirect to our fake card_dir
            real_card_path = MagicMock()
            real_card_path.exists.return_value = True
            real_card_path.resolve.return_value = card_dir
            mock_path_cls.side_effect = lambda p: (
                real_card_path if "/sys/" in str(p) else type(card_dir)(p)
            )

            result = _get_usb_info_for_card(2)

        assert result.vendor_id == "16d0"
        assert result.product_id == "0b40"
        assert result.serial == "ABC123"
        assert result.bus_path == "1-3.2"

    def test_no_usb_subsystem(self, tmp_path: Any) -> None:
        """A USB-Audio card without a USB parent in sysfs is unknown."""
        # card_dir is at root of tmp_path — no USB parent above
        card_dir = tmp_path / "card0"
        card_dir.mkdir()

        with patch(
            "silvasonic.controller.device_scanner.Path",
        ) as mock_path_cls:
            real_card_path = MagicMock()
            real_card_path.exists.return_value = True
            real_card_path.resolve.return_value = card_dir
            mock_path_cls.return_value = real_card_path

            with pytest.raises(CardUnreadableError):
                _get_usb_info_for_card(0)

    def test_exception_makes_the_card_unknown(self) -> None:
        """An unexpected error while walking sysfs makes the card unknown (logged)."""
        with (
            patch(
                "silvasonic.controller.device_scanner.Path",
            ) as mock_path_cls,
            patch("silvasonic.controller.device_scanner.log"),
        ):
            mock_card_path = MagicMock()
            mock_card_path.exists.return_value = True
            mock_card_path.resolve.side_effect = RuntimeError("unexpected")
            mock_path_cls.return_value = mock_card_path

            with pytest.raises(CardUnreadableError):
                _get_usb_info_for_card(7)


# ===========================================================================
# DeviceScanner
# ===========================================================================
@pytest.mark.unit
class TestDeviceScanner:
    """Tests for the DeviceScanner class."""

    def test_scan_all_with_usb_card(self, tmp_path: Any) -> None:
        """scan_all returns DeviceInfo for USB-Audio cards."""
        cards_file = tmp_path / "cards"
        cards_file.write_text(
            " 0 [PCH             ]: HDA-Intel - HDA Intel PCH\n"
            " 2 [UltraMic384K    ]: USB-Audio - UltraMic 384K\n"
        )

        scanner = DeviceScanner(cards_path=cards_file)

        with patch(
            "silvasonic.controller.device_scanner._get_usb_info_for_card",
            return_value=UsbInfo(
                vendor_id=_MOCK_VID,
                product_id=_MOCK_PID,
                serial="ABC",
                bus_path="1-2",
            ),
        ):
            devices = scanner.scan_all()

        assert len(devices) == 1
        assert devices[0].alsa_name == "UltraMic 384K"
        assert devices[0].usb_vendor_id == _MOCK_VID
        assert devices[0].alsa_device == "hw:2,0"

    def test_scan_all_no_usb_cards(self, tmp_path: Any) -> None:
        """scan_all returns empty list when no USB-Audio cards exist."""
        cards_file = tmp_path / "cards"
        cards_file.write_text(" 0 [PCH             ]: HDA-Intel - HDA Intel PCH\n")
        scanner = DeviceScanner(cards_path=cards_file)
        devices = scanner.scan_all()
        assert devices == []

    def test_scan_all_file_not_found(self, tmp_path: Any) -> None:
        """A missing card list is unknown, never "no devices"."""
        scanner = DeviceScanner(cards_path=tmp_path / "nonexistent")
        with pytest.raises(DeviceScanError):
            scanner.scan_all()


# ===========================================================================
# Read errors: unknown, never "no device" or a different id
# ===========================================================================
def _usb_tree(tmp_path: Any, **attrs: str) -> Any:
    """A fake sysfs tree ``1-3.2/sound/card2`` with the given USB attributes."""
    usb_parent = tmp_path / "1-3.2"
    card_dir = usb_parent / "sound" / "card2"
    card_dir.mkdir(parents=True)
    subsystem_target = tmp_path / "bus" / "usb"
    subsystem_target.mkdir(parents=True)
    (usb_parent / "subsystem").symlink_to(subsystem_target)
    (usb_parent / "uevent").write_text("DEVTYPE=usb_device\nDRIVER=usb\n")
    for name, value in attrs.items():
        (usb_parent / name).write_text(value + "\n")
    return usb_parent, card_dir


def _lookup(card_dir: Any) -> UsbInfo:
    with patch("silvasonic.controller.device_scanner.Path") as mock_path_cls:
        real_card_path = MagicMock()
        real_card_path.exists.return_value = True
        real_card_path.resolve.return_value = card_dir
        mock_path_cls.side_effect = lambda p: (
            real_card_path if "/sys/" in str(p) else type(card_dir)(p)
        )
        return _get_usb_info_for_card(2)


@pytest.mark.unit
class TestReadErrors:
    def test_a_device_without_serial_is_identified_by_its_port(self, tmp_path: Any) -> None:
        """An attribute that does not exist is no error."""
        _, card_dir = _usb_tree(tmp_path, idVendor="16d0", idProduct="0b40")
        usb = _lookup(card_dir)
        assert (usb.vendor_id, usb.product_id, usb.serial, usb.bus_path) == (
            "16d0",
            "0b40",
            None,
            "1-3.2",
        )

    def test_an_unreadable_serial_makes_the_card_unknown(self, tmp_path: Any) -> None:
        """Not a serial-less device: its id would change from serial- to port-bound."""
        usb_parent, card_dir = _usb_tree(
            tmp_path, idVendor="16d0", idProduct="0b40", serial="ABC123"
        )
        (usb_parent / "serial").chmod(0o000)
        try:
            with pytest.raises(CardUnreadableError):
                _lookup(card_dir)
        finally:
            (usb_parent / "serial").chmod(0o644)

    def test_a_missing_vendor_id_makes_the_card_unknown(self, tmp_path: Any) -> None:
        """Every USB device has both ids: one missing means it went away while read."""
        _, card_dir = _usb_tree(tmp_path, idProduct="0b40", serial="ABC123")
        with pytest.raises(CardUnreadableError):
            _lookup(card_dir)

    def test_a_card_unplugged_during_the_walk_does_not_get_its_hubs_identity(
        self, tmp_path: Any
    ) -> None:
        """Card and device directory are gone; the walk reaches the hub above them."""
        hub = tmp_path / "usb1"
        hub.mkdir()
        subsystem_target = tmp_path / "bus" / "usb"
        subsystem_target.mkdir(parents=True)
        (hub / "subsystem").symlink_to(subsystem_target)
        (hub / "uevent").write_text("DEVTYPE=usb_device\nDRIVER=usb\n")
        for name, value in {"idVendor": "1d6b", "idProduct": "0002", "serial": "xhci"}.items():
            (hub / name).write_text(value + "\n")
        # 1-3/sound/card2 was removed between the exists() check and the walk
        with pytest.raises(CardUnreadableError, match="went away"):
            _lookup(hub / "1-3" / "sound" / "card2")

    def test_a_card_whose_usb_parent_is_a_root_hub_is_unknown(self, tmp_path: Any) -> None:
        usb_parent = tmp_path / "usb1"
        card_dir = usb_parent / "sound" / "card2"
        card_dir.mkdir(parents=True)
        subsystem_target = tmp_path / "bus" / "usb"
        subsystem_target.mkdir(parents=True)
        (usb_parent / "subsystem").symlink_to(subsystem_target)
        (usb_parent / "uevent").write_text("DEVTYPE=usb_device\nDRIVER=usb\n")
        (usb_parent / "idVendor").write_text("1d6b\n")
        (usb_parent / "idProduct").write_text("0002\n")
        with pytest.raises(CardUnreadableError, match="root hub"):
            _lookup(card_dir)

    def test_an_unreadable_card_list_raises(self, tmp_path: Any) -> None:
        cards = tmp_path / "cards"
        cards.write_text(" 2 [UltraMic384K    ]: USB-Audio - UltraMic 384K\n")
        cards.chmod(0o000)
        try:
            with pytest.raises(DeviceScanError):
                DeviceScanner(cards_path=cards).scan()
        finally:
            cards.chmod(0o644)

    def test_an_unknown_card_is_skipped_and_reported(self, tmp_path: Any) -> None:
        cards = tmp_path / "cards"
        cards.write_text(
            " 1 [UltraMic384K    ]: USB-Audio - UltraMic 384K\n"
            " 2 [M500            ]: USB-Audio - Pettersson M500\n"
        )

        def lookup(index: int) -> UsbInfo:
            if index == 2:
                raise CardUnreadableError("card2: not in sysfs")
            return UsbInfo(vendor_id="0869", product_id="0389", serial="34F", bus_path="1-2")

        with patch(
            "silvasonic.controller.device_scanner._get_usb_info_for_card", side_effect=lookup
        ):
            result = DeviceScanner(cards_path=cards).scan()
            devices = DeviceScanner(cards_path=cards).scan_all()

        assert [d.stable_device_id for d in result.devices] == ["0869-0389-34F"]
        assert result.unknown_cards == [2]
        assert [d.stable_device_id for d in devices] == ["0869-0389-34F"]


@pytest.mark.unit
class TestAbsentAsoundWithoutSoundCards:
    """R9: absent /proc/asound without sysfs sound cards is empty, not an error."""

    def test_absent_asound_with_readable_proc_and_empty_sys_sound_is_empty(
        self, tmp_path: Any
    ) -> None:
        proc_dir = tmp_path / "proc"
        proc_dir.mkdir()
        sys_sound = tmp_path / "sys" / "class" / "sound"
        sys_sound.mkdir(parents=True)

        scanner = DeviceScanner(
            cards_path=proc_dir / "asound" / "cards",
            sys_sound_path=sys_sound,
        )
        result = scanner.scan()
        assert result.devices == []
        assert result.unknown_cards == []
        assert result.refused_cards == []

    def test_absent_asound_with_readable_proc_and_absent_sys_sound_dir_is_empty(
        self, tmp_path: Any
    ) -> None:
        proc_dir = tmp_path / "proc"
        proc_dir.mkdir()
        sys_class = tmp_path / "sys" / "class"
        sys_class.mkdir(parents=True)

        scanner = DeviceScanner(
            cards_path=proc_dir / "asound" / "cards",
            sys_sound_path=sys_class / "sound",
        )
        result = scanner.scan()
        assert result.devices == []
        assert result.unknown_cards == []

    def test_absent_asound_while_sys_sound_lists_card_is_error(self, tmp_path: Any) -> None:
        proc_dir = tmp_path / "proc"
        proc_dir.mkdir()
        sys_sound = tmp_path / "sys" / "class" / "sound"
        (sys_sound / "card0").mkdir(parents=True)

        scanner = DeviceScanner(
            cards_path=proc_dir / "asound" / "cards",
            sys_sound_path=sys_sound,
        )
        with pytest.raises(DeviceScanError):
            scanner.scan()

    def test_absent_asound_with_unreadable_proc_is_error(self, tmp_path: Any) -> None:
        proc_dir = tmp_path / "proc"
        proc_dir.mkdir()
        sys_sound = tmp_path / "sys" / "class" / "sound"
        sys_sound.mkdir(parents=True)
        proc_dir.chmod(0o000)
        try:
            scanner = DeviceScanner(
                cards_path=proc_dir / "asound" / "cards",
                sys_sound_path=sys_sound,
            )
            with pytest.raises(DeviceScanError):
                scanner.scan()
        finally:
            proc_dir.chmod(0o755)

    def test_asound_dir_exists_but_cards_missing_stays_error(self, tmp_path: Any) -> None:
        asound_dir = tmp_path / "proc" / "asound"
        asound_dir.mkdir(parents=True)
        sys_sound = tmp_path / "sys" / "class" / "sound"
        sys_sound.mkdir(parents=True)

        scanner = DeviceScanner(
            cards_path=asound_dir / "cards",
            sys_sound_path=sys_sound,
        )
        with pytest.raises(DeviceScanError):
            scanner.scan()

    def test_absent_asound_with_unreadable_sys_sound_is_error(self, tmp_path: Any) -> None:
        proc_dir = tmp_path / "proc"
        proc_dir.mkdir()
        sys_sound = tmp_path / "sys" / "class" / "sound"
        sys_sound.mkdir(parents=True)
        sys_sound.chmod(0o000)
        try:
            scanner = DeviceScanner(
                cards_path=proc_dir / "asound" / "cards",
                sys_sound_path=sys_sound,
            )
            with pytest.raises(DeviceScanError):
                scanner.scan()
        finally:
            sys_sound.chmod(0o755)
