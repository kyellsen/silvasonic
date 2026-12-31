"""Unit tests for ``provision.py bootloader-card`` (mass1 R9)."""

from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.unit._provision_fixtures import build_test_slot_bundle

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
PROVISION_DIR = REPO_ROOT / "deploy" / "provision"
LAYOUT_DIR = REPO_ROOT / "deploy" / "layout"
for _p in (PROVISION_DIR, LAYOUT_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _make_sparse(path: Path, size_bytes: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        fh.truncate(size_bytes)
    return path


def _make_disk_info(
    path: Path,
    *,
    name: str = "sdb",
    size_bytes: int | None = None,
    tran: str = "usb",
    removable: bool = True,
    serial: str = "BLCARD-001",
    model: str = "Small SD Card",
    disk_type: str = "disk",
    mountpoints: tuple[str, ...] = (),
    children: tuple[Any, ...] = (),
) -> Any:
    from _provision import disks

    st = path.stat()
    return disks.DiskInfo(
        name=name,
        path=str(path),
        real_path=os.path.realpath(str(path)),
        size_bytes=size_bytes if size_bytes is not None else st.st_size,
        tran=tran,
        removable=removable,
        disk_type=disk_type,
        model=model,
        serial=serial,
        mountpoints=mountpoints,
        children=children,
        st_rdev=st.st_rdev,
        st_ino=st.st_ino,
        is_block_device=False,
        is_regular_file=True,
    )


class TestBootloaderCardR9:
    """R9: reusable FAT32 recovery card from verified bundle with write's refusals."""

    def test_writes_reusable_fat32_card_and_does_not_update_bootloaders_cache(
        self, tmp_path: Path
    ) -> None:
        from _provision import bootloader, writer, writer_child
        from silvasonic_layout import filesystems

        built = build_test_slot_bundle(
            tmp_path / "bundle_src",
            include_rpi_eeprom=True,
            rpi_eeprom_date="2026-02-01",
        )
        cache_dir = tmp_path / "cache"
        card_path = _make_sparse(tmp_path / "small_card.raw", 128 * 1024 * 1024)
        disk = _make_disk_info(card_path)

        def _facts() -> list[Any]:
            return [disk]

        def _card_child(plan_path: Path, **_kw: Any) -> writer_child.BootloaderCardResult:
            plan = writer_child.load_bootloader_card_plan(plan_path)
            return writer_child.execute_bootloader_card_plan(
                plan, facts_reader=_facts, _allow_sparse_file_for_tests=True
            )

        prompts: list[str] = []

        def _confirm(prompt: str) -> str:
            prompts.append(prompt)
            return "y"

        res = writer.write_bootloader_card(
            built.bundle_path,
            device=card_path,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            facts_reader=_facts,
            confirm_fn=_confirm,
            card_child_runner=_card_child,
            _allow_sparse_file_for_tests=True,
        )

        # Confirmation and result both state that boards do NOT enter bootloaders.json.
        assert len(prompts) == 1
        assert "bootloaders.json" in prompts[0]
        assert res.boards_record_updated is False
        assert "bootloaders.json" in res.to_dict()["note"]
        assert not bootloader.default_bootloader_cache_path(cache_dir).exists()

        # Verify exact filenames (pieeprom.bin, NEVER pieeprom.upd!).
        assert set(res.files_written) == {
            "recovery.bin",
            "recovery.dat",
            "pieeprom.bin",
            "pieeprom.sig",
            "config.txt",
        }
        assert "pieeprom.upd" not in res.files_written

        # Verify MBR sector 0: single FAT32 LBA (0x0C) primary partition at 1 MiB.
        with card_path.open("rb") as fh:
            mbr = fh.read(512)
        assert mbr[510:512] == b"\x55\xaa"
        ptype = mbr[446 + 4]
        start_lba, size_sectors = struct.unpack_from("<II", mbr, 446 + 8)
        assert ptype == 0x0C
        assert start_lba == 2048
        assert size_sectors == (64 * 1024 * 1024) // 512

        # Verify FAT32 contents directly with mdir & mtype at offset 1 MiB.
        mtarget = filesystems.mcopy_target(card_path, offset_bytes=1 * 1024 * 1024)
        listing = subprocess.run(
            ["mdir", "-a", "-b", "-i", mtarget, "::/"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.lower()
        for expected in (
            "recovery.bin",
            "recovery.dat",
            "pieeprom.bin",
            "pieeprom.sig",
            "config.txt",
        ):
            assert expected in listing
        assert "pieeprom.upd" not in listing

        pieeprom_bytes = subprocess.run(
            ["mtype", "-i", mtarget, "::/pieeprom.bin"], check=True, capture_output=True
        ).stdout
        sig_text = subprocess.run(
            ["mtype", "-i", mtarget, "::/pieeprom.sig"], check=True, capture_output=True, text=True
        ).stdout
        cfg_text = subprocess.run(
            ["mtype", "-i", mtarget, "::/config.txt"], check=True, capture_output=True, text=True
        ).stdout

        assert sig_text.splitlines()[0].strip() == hashlib.sha256(pieeprom_bytes).hexdigest()
        assert sig_text.splitlines()[1].startswith("ts: ")
        assert "recovery_reboot=0" in cfg_text
        # Embedded D2 config inside pieeprom.bin matches write --usb.
        assert b"BOOT_ORDER=0xf461" in pieeprom_bytes
        assert b"PCIE_PROBE=1" in pieeprom_bytes
        assert b"POWER_OFF_ON_HALT=0" in pieeprom_bytes
        assert b"BOOT_UART=0" in pieeprom_bytes

    def test_refuses_system_fixed_and_existing_station_medium_without_wipe(
        self, tmp_path: Path
    ) -> None:
        from _provision import disks, writer
        from silvasonic_layout import table

        built = build_test_slot_bundle(tmp_path / "bundle_src", include_rpi_eeprom=True)
        cache_dir = tmp_path / "cache"

        # 1. System disk refused before writing anything.
        sys_path = _make_sparse(tmp_path / "sys.raw", 128 * 1024 * 1024)
        sys_disk = _make_disk_info(sys_path, mountpoints=("/",))
        with pytest.raises(disks.DiskRefusalError) as exc_sys:
            writer.write_bootloader_card(
                built.bundle_path,
                device=sys_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                facts_reader=lambda: [sys_disk],
                confirm_fn=lambda _p: "y",
                _allow_sparse_file_for_tests=True,
            )
        assert exc_sys.value.rule == disks.RULE_SYSTEM_DISK

        # 2. Fixed disk refused when wrong serial typed.
        fixed_path = _make_sparse(tmp_path / "fixed.raw", 128 * 1024 * 1024)
        fixed_disk = _make_disk_info(fixed_path, tran="sata", removable=False, serial="SSD-99")
        with pytest.raises(disks.DiskRefusalError) as exc_fix:
            writer.write_bootloader_card(
                built.bundle_path,
                device=fixed_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                facts_reader=lambda: [fixed_disk],
                confirm_fn=lambda _p: "WRONG-SERIAL",
                _allow_sparse_file_for_tests=True,
            )
        assert exc_fix.value.rule == disks.RULE_FIXED_DISK

        # 3. Existing Silvasonic station medium refused without --wipe.
        station_path = _make_sparse(tmp_path / "station.raw", 64 * 1000**3)
        layout = table.compute_layout(64 * 1000**3)
        table.write_gpt(station_path, layout, table.generate_gpt_identifiers())
        station_disk = _make_disk_info(station_path, serial="ST-CARD-1")
        with pytest.raises(disks.DiskRefusalError) as exc_st:
            writer.write_bootloader_card(
                built.bundle_path,
                device=station_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                facts_reader=lambda: [station_disk],
                confirm_fn=lambda _p: "y",
                _allow_sparse_file_for_tests=True,
            )
        assert exc_st.value.rule == disks.RULE_STATION_DATA

        # 4. Card smaller than 66 MiB refused.
        tiny_path = _make_sparse(tmp_path / "tiny.raw", 32 * 1024 * 1024)
        tiny_disk = _make_disk_info(tiny_path, serial="TINY-1")
        with pytest.raises(disks.DiskRefusalError) as exc_tiny:
            writer.write_bootloader_card(
                built.bundle_path,
                device=tiny_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                facts_reader=lambda: [tiny_disk],
                confirm_fn=lambda _p: "y",
                _allow_sparse_file_for_tests=True,
            )
        assert exc_tiny.value.rule == disks.RULE_MIN_SIZE

    def test_cli_bootloader_card_json_output(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import provision
        from _provision import writer

        fake_res = writer.BootloaderCardWriteResult(
            bundle_release="0.14.0+12345678",
            device_path="/dev/sdb",
            bootloader_date="2026-02-01",
            bootloader_sha256="a" * 64,
            files_written=(
                "recovery.bin",
                "recovery.dat",
                "pieeprom.bin",
                "pieeprom.sig",
                "config.txt",
            ),
            total_seconds=1.2,
        )
        monkeypatch.setattr(writer, "write_bootloader_card", lambda *_a, **_kw: fake_res)
        rc = provision.main(
            ["bootloader-card", str(tmp_path / "b.slot.tar"), "--device", "/dev/sdb", "--json"]
        )
        assert rc == 0
        doc = json.loads(capsys.readouterr().out)
        assert doc["boards_record_updated"] is False
        assert "pieeprom.bin" in doc["files_written"]
        assert "bootloaders.json" in doc["note"]
