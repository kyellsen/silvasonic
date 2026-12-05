"""Unit tests for scripts/flash_station.py — the parts that need no Pi and no disk."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from flash_station import (
    Disk,
    FlashError,
    build_user_data,
    choose_target,
    new_usb_disks,
    parse_disks,
    partition,
    read_public_keys,
)

GIB = 1024**3
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTestsOnly0000000000000000000000 laptop"

INTERNAL = Disk(name="nvme0n1", size=1907 * GIB, tran="nvme", model="SAMSUNG MZVLC2T0HBLD")
PI_NVME = Disk(name="sda", size=931 * GIB, tran="usb", model="Samsung SSD 990")
PI_CARD = Disk(name="sdb", size=59 * GIB, tran="usb", model="SD Card")


def _lsblk(*disks: Disk) -> str:
    return json.dumps(
        {
            "blockdevices": [
                {"name": d.name, "size": d.size, "tran": d.tran, "model": d.model, "type": "disk"}
                for d in disks
            ]
        }
    )


@pytest.mark.unit
class TestUserData:
    def test_is_cloud_config_with_one_key_only_user(self) -> None:
        text = build_user_data("silvasonic-proto", "silvasonic", [KEY])

        assert text.startswith("#cloud-config\n")
        data = yaml.safe_load(text)
        assert data["hostname"] == "silvasonic-proto"
        assert data["ssh_pwauth"] is False
        (user,) = data["users"]
        assert user["name"] == "silvasonic"
        assert user["lock_passwd"] is True
        assert user["ssh_authorized_keys"] == [KEY]
        assert "audio" in user["groups"]
        assert "sudo" in user["groups"]

    @pytest.mark.parametrize("hostname", ["", "Station", "a_b", "-edge", "a b", "x" * 64])
    def test_refuses_what_is_not_a_hostname(self, hostname: str) -> None:
        with pytest.raises(FlashError):
            build_user_data(hostname, "silvasonic", [KEY])

    @pytest.mark.parametrize("user", ["", "Root", "1st", "a b", "x: y"])
    def test_refuses_what_is_not_a_user_name(self, user: str) -> None:
        with pytest.raises(FlashError):
            build_user_data("station", user, [KEY])

    def test_refuses_a_station_nobody_can_log_in_to(self) -> None:
        with pytest.raises(FlashError):
            build_user_data("station", "silvasonic", [])


@pytest.mark.unit
class TestPublicKeys:
    def test_reads_keys_and_skips_comments(self, tmp_path: Path) -> None:
        path = tmp_path / "id.pub"
        path.write_text(f"# laptop\n{KEY}\n\n")

        assert read_public_keys(path) == [KEY]

    def test_refuses_a_private_key(self, tmp_path: Path) -> None:
        path = tmp_path / "id"
        path.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n")

        with pytest.raises(FlashError):
            read_public_keys(path)

    def test_refuses_an_empty_file(self, tmp_path: Path) -> None:
        path = tmp_path / "id.pub"
        path.write_text("\n")

        with pytest.raises(FlashError):
            read_public_keys(path)


@pytest.mark.unit
class TestDisks:
    def test_parse_keeps_whole_disks_only(self) -> None:
        raw = json.loads(_lsblk(INTERNAL))
        raw["blockdevices"].append({"name": "zram0", "size": 8 * GIB, "type": "swap"})
        raw["blockdevices"].append(
            {"name": "sr0", "size": None, "tran": None, "model": None, "type": "disk"}
        )

        disks = parse_disks(json.dumps(raw))

        assert set(disks) == {"nvme0n1", "sr0"}
        assert disks["nvme0n1"] == INTERNAL
        assert disks["sr0"].size == 0

    def test_a_disk_present_before_is_never_a_candidate(self) -> None:
        # Even one that reports USB: it was here before the Pi was attached.
        stick = Disk(name="sda", size=32 * GIB, tran="usb", model="Stick")
        before = parse_disks(_lsblk(INTERNAL, stick))
        after = parse_disks(_lsblk(INTERNAL, stick, PI_CARD))

        assert new_usb_disks(before, after) == [PI_CARD]

    def test_a_new_disk_that_is_not_usb_is_ignored(self) -> None:
        second = Disk(name="nvme1n1", size=931 * GIB, tran="nvme", model="Samsung SSD 990")
        before = parse_disks(_lsblk(INTERNAL))
        after = parse_disks(_lsblk(INTERNAL, second, PI_NVME))

        assert new_usb_disks(before, after) == [PI_NVME]

    def test_an_empty_card_slot_is_ignored(self) -> None:
        slot = Disk(name="sdb", size=0, tran="usb", model="SD Card")
        before = parse_disks(_lsblk(INTERNAL))
        after = parse_disks(_lsblk(INTERNAL, PI_NVME, slot))

        assert new_usb_disks(before, after) == [PI_NVME]

    def test_partition_names(self) -> None:
        assert partition(PI_NVME, 1) == "/dev/sda1"
        assert partition(INTERNAL, 2) == "/dev/nvme0n1p2"


@pytest.mark.unit
class TestChooseTarget:
    def test_the_single_fitting_disk(self) -> None:
        assert choose_target([PI_NVME], 3 * GIB) == PI_NVME

    def test_a_disk_too_small_is_not_a_target(self) -> None:
        tiny = Disk(name="sdb", size=1 * GIB, tran="usb", model="SD Card")

        assert choose_target([PI_NVME, tiny], 3 * GIB) == PI_NVME

    def test_nothing_found_stops(self) -> None:
        with pytest.raises(FlashError, match="No new USB disk"):
            choose_target([], 3 * GIB)

    def test_two_fitting_disks_stop(self) -> None:
        with pytest.raises(FlashError, match="More than one"):
            choose_target([PI_NVME, PI_CARD], 3 * GIB)
