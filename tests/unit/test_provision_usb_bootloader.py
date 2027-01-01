"""Unit tests for Pi 5 USB board discovery, bootloader extraction/flashing, and cache (usb1)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.unit._provision_fixtures import build_test_slot_bundle

# Ensure deploy/provision is importable as in other provision unit tests.
_PROVISION_DIR = Path(__file__).resolve().parents[2] / "deploy" / "provision"
if str(_PROVISION_DIR) not in sys.path:
    sys.path.insert(0, str(_PROVISION_DIR))


#: Minimal stand-in for Raspberry Pi's ``rpi-eeprom-config`` Python CLI.
#: Stores config text after a magic header inside a fixed binary EEPROM blob and
#: reads it back when invoked without ``--config`` / ``--out``.
FAKE_RPI_EEPROM_CONFIG_PY = """#!/usr/bin/env python3
import argparse
import sys
from pathlib import Path

MAGIC = b"PI5EEPROM\\x00CONF:"
END_MAGIC = b"\\x00ENDCONF\\x00"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=None)
    parser.add_argument("--out", default=None)
    parser.add_argument("image")
    args = parser.parse_args()

    raw = Path(args.image).read_bytes()
    if args.config is not None:
        if args.out is None:
            print("missing --out", file=sys.stderr)
            return 2
        cfg = Path(args.config).read_bytes()
        base = raw.split(MAGIC, 1)[0]
        built = base + MAGIC + cfg + END_MAGIC
        Path(args.out).write_bytes(built)
        return 0

    if MAGIC not in raw:
        return 0
    rest = raw.split(MAGIC, 1)[1]
    cfg = rest.split(END_MAGIC, 1)[0]
    sys.stdout.buffer.write(cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _make_fake_usb_device(
    sys_usb_root: Path,
    port: str,
    *,
    vendor: str = "0a5c",
    product: str = "2712",
    serial: str = "10000000aabbcc11",
    devnum: str | None = "7",
    speed: str | None = None,
) -> Path:
    dev_dir = sys_usb_root / port
    dev_dir.mkdir(parents=True, exist_ok=True)
    (dev_dir / "idVendor").write_text(f"{vendor}\n", encoding="ascii")
    (dev_dir / "idProduct").write_text(f"{product}\n", encoding="ascii")
    (dev_dir / "serial").write_text(f"{serial}\n", encoding="ascii")
    if devnum is not None:
        (dev_dir / "devnum").write_text(f"{devnum}\n", encoding="ascii")
    if speed is not None:
        (dev_dir / "speed").write_text(f"{speed}\n", encoding="ascii")
    return dev_dir


def _build_root_img_with_eeprom(
    work_dir: Path,
    *,
    pieeprom_dates: tuple[str, ...] = ("2025-03-10", "2026-01-15"),
    use_default_symlink: bool = True,
    include_recovery_dat: bool = True,
    include_eeprom_config: bool = True,
    include_recovery_bin: bool = True,
    eeprom_body_prefix: bytes = b"BASE-PI5-EEPROM-IMAGE-V1",
) -> Path:
    """Create a real ext4 ``root.img`` containing ``rpi-eeprom`` files."""
    rootfs = work_dir / "eeprom_rootfs"
    fw_base = rootfs / "usr" / "lib" / "firmware" / "raspberrypi" / "bootloader-2712"
    target_dir = fw_base / ("latest" if use_default_symlink else "default")
    target_dir.mkdir(parents=True, exist_ok=True)

    for date_str in pieeprom_dates:
        (target_dir / f"pieeprom-{date_str}.bin").write_bytes(
            eeprom_body_prefix + f"-{date_str}".encode("ascii")
        )
    if include_recovery_bin:
        (target_dir / "recovery.bin").write_bytes(b"RECOVERY-BIN-2712")
    if include_recovery_dat:
        (target_dir / "recovery.dat").write_bytes(b"RECOVERY-DAT-2712")
    if use_default_symlink:
        os.symlink("latest", fw_base / "default")

    if include_eeprom_config:
        usr_bin = rootfs / "usr" / "bin"
        usr_bin.mkdir(parents=True, exist_ok=True)
        script = usr_bin / "rpi-eeprom-config"
        script.write_text(FAKE_RPI_EEPROM_CONFIG_PY, encoding="utf-8")
        os.chmod(script, 0o755)

    img = work_dir / "root_eeprom.img"
    with img.open("wb") as fh:
        fh.truncate(8 * 1024 * 1024)
    subprocess.run(
        ["mke2fs", "-t", "ext4", "-q", "-F", "-d", str(rootfs), str(img)],
        check=True,
        capture_output=True,
    )
    return img


@pytest.mark.unit
class TestBootloaderConfigD2:
    """D2: single repository configuration text, never includes RPIBOOT in BOOT_ORDER."""

    def test_repo_bootloader_config_matches_d2_exact_values(self) -> None:
        from _provision import bootloader

        text = bootloader.load_bootloader_config()
        parsed = bootloader.validate_bootloader_config(text)
        assert parsed["BOOT_ORDER"] == "0xf461"
        assert parsed["PCIE_PROBE"] == "1"
        assert parsed["POWER_OFF_ON_HALT"] == "0"
        assert parsed["BOOT_UART"] == "0"

    def test_validate_bootloader_config_refuses_rpiboot_in_boot_order(self) -> None:
        from _provision import bootloader

        bad = "[all]\nBOOT_ORDER=0xf4361\nPCIE_PROBE=1\nPOWER_OFF_ON_HALT=0\nBOOT_UART=0\n"
        with pytest.raises(bootloader.BootloaderError, match="RPIBOOT"):
            bootloader.validate_bootloader_config(bad)


@pytest.mark.unit
class TestUsbBoardDiscoveryR2R6:
    """R2 & R6: sysfs discovery for 0a5c:2712 before any sudo."""

    def test_list_rpiboot_boards_ignores_non_matching_devices_and_interfaces(
        self, tmp_path: Path
    ) -> None:
        from _provision import bootloader

        usb_root = tmp_path / "sys_usb"
        _make_fake_usb_device(usb_root, "1-2.2", serial="10000000dddd2222")
        _make_fake_usb_device(usb_root, "1-2.1", serial="10000000aaaa1111")
        # Interface directory and other USB vendor/product must be ignored.
        iface = usb_root / "1-2.1:1.0"
        iface.mkdir(parents=True)
        _make_fake_usb_device(usb_root, "1-3", vendor="1234", product="5678", serial="OTHER-DEVICE")
        _make_fake_usb_device(usb_root, "usb1", vendor="1d6b", product="0002", serial="ROOTHUB")

        boards = bootloader.list_rpiboot_boards(sys_usb_root=usb_root)
        assert [b.usb_port for b in boards] == ["1-2.1", "1-2.2"]
        assert [b.serial_suffix for b in boards] == ["aa1111", "dd2222"]

    def test_wait_for_board_timeout_and_multi_board_messages_r2(self, tmp_path: Path) -> None:
        from _provision import bootloader

        usb_root = tmp_path / "sys_usb"
        usb_root.mkdir()
        now = {"t": 0.0}

        def _mono() -> float:
            return now["t"]

        def _sleep(dt_s: float) -> None:
            now["t"] += max(dt_s, 1.0)

        # Zero boards after 60 s -> one-line actionable error.
        with pytest.raises(bootloader.BootloaderError) as exc_none:
            bootloader.wait_for_rpiboot_board(
                sys_usb_root=usb_root,
                timeout_s=60.0,
                poll_interval_s=5.0,
                monotonic=_mono,
                sleep_fn=_sleep,
            )
        msg_none = str(exc_none.value)
        assert "\n" not in msg_none
        assert "60" in msg_none
        assert "power button" in msg_none.lower()

        # Two boards without selector -> one-line error naming --usb-port and --board.
        _make_fake_usb_device(usb_root, "1-2.1", serial="10000000aaaa1111")
        _make_fake_usb_device(usb_root, "1-2.2", serial="10000000bbbb2222")
        with pytest.raises(bootloader.BootloaderError) as exc_multi:
            bootloader.wait_for_rpiboot_board(
                sys_usb_root=usb_root,
                timeout_s=5.0,
                monotonic=_mono,
                sleep_fn=_sleep,
            )
        msg_multi = str(exc_multi.value)
        assert "\n" not in msg_multi
        assert "--usb-port" in msg_multi
        assert "--board" in msg_multi
        assert "1-2.1" in msg_multi and "1-2.2" in msg_multi

        # Selecting by --usb-port or --board suffix picks the matching board cleanly.
        b_port = bootloader.wait_for_rpiboot_board(
            usb_port="1-2.2", sys_usb_root=usb_root, timeout_s=5.0, monotonic=_mono, sleep_fn=_sleep
        )
        assert b_port.usb_port == "1-2.2"
        assert b_port.serial == "10000000bbbb2222"

        b_ser = bootloader.wait_for_rpiboot_board(
            board_suffix="AA1111",
            sys_usb_root=usb_root,
            timeout_s=5.0,
            monotonic=_mono,
            sleep_fn=_sleep,
        )
        assert b_ser.usb_port == "1-2.1"
        assert b_ser.serial == "10000000aaaa1111"


@pytest.mark.unit
class TestBootloaderExtractBuildFlashCacheD1D3D4R3:
    """D1-D4 & R3: extract from root.img, python3 -I config embed + read-back, sig, rpiboot -j."""

    def test_extract_build_readback_and_sig_with_python_isolated_r3(self, tmp_path: Path) -> None:
        from _provision import bootloader

        root_img = _build_root_img_with_eeprom(tmp_path)
        payload = bootloader.extract_bootloader_from_root_img(root_img)
        assert payload.date == "2026-01-15"
        assert payload.recovery_bin_bytes == b"RECOVERY-BIN-2712"
        assert payload.recovery_dat_bytes == b"RECOVERY-DAT-2712"

        stage_dir = tmp_path / "stage"
        stage_dir.mkdir(mode=0o700)
        seen_cmds: list[list[str]] = []

        real_run = subprocess.run

        def _spy_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            seen_cmds.append(list(cmd))
            return real_run(cmd, capture_output=True, check=False)

        built = bootloader.build_bootloader_staging_dir(
            payload,
            stage_dir,
            now_ts=1767000000,
            runner=_spy_runner,
        )
        # Must invoke python3 -I for rpi-eeprom-config (embed + readback verification).
        assert any(cmd[1] == "-I" and "--config" in cmd for cmd in seen_cmds)
        assert (stage_dir / "bootcode5.bin").read_bytes() == b"RECOVERY-BIN-2712"
        assert (stage_dir / "recovery.dat").read_bytes() == b"RECOVERY-DAT-2712"
        assert "recovery_reboot=1" in (stage_dir / "config.txt").read_text(encoding="utf-8")

        # Verify pieeprom.sig format: lowercase hex sha256 on line 1, ts: <unix> on line 2.
        expected_sha = hashlib.sha256(built.pieeprom_path.read_bytes()).hexdigest()
        assert built.sha256 == expected_sha
        sig_lines = built.sig_path.read_text(encoding="ascii").splitlines()
        assert sig_lines == [expected_sha, "ts: 1767000000"]

        # Read the configuration back out of the built pieeprom.bin and compare with D2.
        readback_proc = subprocess.run(
            [sys.executable, "-I", str(stage_dir / ".rpi-eeprom-config"), str(built.pieeprom_path)],
            capture_output=True,
            check=True,
        )
        readback_cfg = bootloader.validate_bootloader_config(readback_proc.stdout.decode("utf-8"))
        expected_cfg = bootloader.validate_bootloader_config(bootloader.load_bootloader_config())
        assert readback_cfg == expected_cfg

    def test_bundle_without_rpi_eeprom_is_refused_naming_bootloader_never_d1(
        self, tmp_path: Path
    ) -> None:
        from _provision import bootloader

        built_bundle = build_test_slot_bundle(tmp_path / "no_eeprom")
        # Extract root.img from test bundle via unpack helper or build bare ext4
        bare_root = tmp_path / "bare.img"
        bare_dir = tmp_path / "bare_rootfs"
        (bare_dir / "etc").mkdir(parents=True)
        (bare_dir / "etc" / "passwd").write_text("root:x:0:0::/root:/bin/sh\n", encoding="utf-8")
        with bare_root.open("wb") as fh:
            fh.truncate(4 * 1024 * 1024)
        subprocess.run(
            ["mke2fs", "-t", "ext4", "-q", "-F", "-d", str(bare_dir), str(bare_root)],
            check=True,
            capture_output=True,
        )
        assert built_bundle.bundle_path.is_file()
        with pytest.raises(bootloader.BootloaderError, match="--bootloader never"):
            bootloader.extract_bootloader_from_root_img(bare_root)

    def test_flash_bootloader_metadata_success_and_failure_recovery_message_r3(
        self, tmp_path: Path
    ) -> None:
        from _provision import bootloader

        root_img = _build_root_img_with_eeprom(tmp_path)
        payload = bootloader.extract_bootloader_from_root_img(root_img)
        stage_dir = tmp_path / "stage"
        stage_dir.mkdir(mode=0o700)
        built = bootloader.build_bootloader_staging_dir(payload, stage_dir, now_ts=1767000000)

        board = bootloader.UsbBootBoard(usb_port="1-2.1", serial="10000000abcd1234", devnum="5")
        meta_dir = tmp_path / "meta"
        meta_dir.mkdir(mode=0o700)
        seen_cmds: list[list[str]] = []

        def _ok_rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            seen_cmds.append(list(cmd))
            j_idx = cmd.index("-j")
            out_dir = Path(cmd[j_idx + 1])
            (out_dir / f"{board.serial.upper()}.json").write_text(
                json.dumps({"EEPROM_UPDATE": "SUCCESS", "EEPROM_HASH": built.sha256}),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        meta = bootloader.flash_bootloader_rpiboot(
            "/usr/bin/rpiboot",
            built,
            board=board,
            meta_dir=meta_dir,
            timeout_s=90,
            runner=_ok_rpiboot,
        )
        assert meta["EEPROM_UPDATE"] == "SUCCESS"
        assert seen_cmds == [
            [
                "sudo",
                "timeout",
                "90",
                "/usr/bin/rpiboot",
                "-i",
                board.serial,
                "-d",
                str(stage_dir),
                "-j",
                str(meta_dir),
            ]
        ]

        # Non-success metadata must fail with recovery instruction naming ROM recovery.
        meta_fail = tmp_path / "meta_fail"
        meta_fail.mkdir(mode=0o700)

        def _bad_meta_rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            j_idx = cmd.index("-j")
            out_dir = Path(cmd[j_idx + 1])
            (out_dir / f"{board.serial}.json").write_text(
                json.dumps({"EEPROM_UPDATE": "FAILED"}),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with pytest.raises(bootloader.BootloaderError, match=r"(?i)ROM|recover"):
            bootloader.flash_bootloader_rpiboot(
                "/usr/bin/rpiboot",
                built,
                board=board,
                meta_dir=meta_fail,
                timeout_s=90,
                runner=_bad_meta_rpiboot,
            )

        # Mismatched EEPROM_HASH must also fail with recovery instruction.
        meta_hash = tmp_path / "meta_hash"
        meta_hash.mkdir(mode=0o700)

        def _wrong_hash_rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            j_idx = cmd.index("-j")
            out_dir = Path(cmd[j_idx + 1])
            (out_dir / f"{board.serial}.json").write_text(
                json.dumps({"EEPROM_UPDATE": "SUCCESS", "EEPROM_HASH": "0" * 64}),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with pytest.raises(bootloader.BootloaderError, match=r"(?i)hash|ROM|recover"):
            bootloader.flash_bootloader_rpiboot(
                "/usr/bin/rpiboot",
                built,
                board=board,
                meta_dir=meta_hash,
                timeout_s=90,
                runner=_wrong_hash_rpiboot,
            )

    def test_ensure_bootloader_auto_caches_and_skips_repeat_always_reflashes_never_skips_d3_d4(
        self, tmp_path: Path
    ) -> None:
        from _provision import bootloader

        root_img = _build_root_img_with_eeprom(tmp_path)
        usb_root = tmp_path / "sys_usb"
        _make_fake_usb_device(usb_root, "1-2.1", serial="10000000cafe9999", devnum="3")
        board = bootloader.list_rpiboot_boards(sys_usb_root=usb_root)[0]
        cache_path = tmp_path / "cache" / "bootloaders.json"

        now = {"t": 0.0}
        messages: list[str] = []
        flash_calls = {"n": 0}
        replug_stage = {"polls": 0}

        def _mono() -> float:
            return now["t"]

        def _sleep(dt_s: float) -> None:
            now["t"] += max(dt_s, 4.0)
            replug_stage["polls"] += 1
            if replug_stage["polls"] == 1:
                # Board disappeared after recovery_reboot=1.
                for p in (usb_root / "1-2.1").iterdir():
                    p.unlink()
                (usb_root / "1-2.1").rmdir()
            elif replug_stage["polls"] >= 4:
                # Board comes back after replug prompt (t >= 10 s) with new devnum.
                _make_fake_usb_device(usb_root, "1-2.1", serial="10000000cafe9999", devnum="4")

        def _fake_rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            flash_calls["n"] += 1
            j_idx = cmd.index("-j")
            d_idx = cmd.index("-d")
            pieeprom_sha = hashlib.sha256(
                (Path(cmd[d_idx + 1]) / "pieeprom.bin").read_bytes()
            ).hexdigest()
            (Path(cmd[j_idx + 1]) / f"{board.serial}.json").write_text(
                json.dumps({"EEPROM_UPDATE": "SUCCESS", "EEPROM_HASH": pieeprom_sha}),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        # 1. auto on new board -> flashes, caches, waits for replug (emits replug prompt).
        new_board, outcome1 = bootloader.ensure_board_bootloader(
            board,
            root_img=root_img,
            mode="auto",
            rpiboot_bin="/usr/bin/rpiboot",
            cache_path=cache_path,
            sys_usb_root=usb_root,
            rpiboot_runner=_fake_rpiboot,
            progress_fn=messages.append,
            replug_prompt_after_s=10.0,
            replug_timeout_s=60.0,
            monotonic=_mono,
            sleep_fn=_sleep,
        )
        assert outcome1.status == "written"
        assert outcome1.date == "2026-01-15"
        assert outcome1.sha256 is not None
        assert flash_calls["n"] == 1
        assert new_board.devnum == "4"
        assert any("unplug" in m.lower() and "power button" in m.lower() for m in messages)
        assert stat.S_IMODE(cache_path.stat().st_mode) == 0o600

        # 2. auto repeat on same board & same image -> skipped without calling rpiboot!
        _b2, outcome2 = bootloader.ensure_board_bootloader(
            new_board,
            root_img=root_img,
            mode="auto",
            rpiboot_bin="/usr/bin/rpiboot",
            cache_path=cache_path,
            sys_usb_root=usb_root,
            rpiboot_runner=_fake_rpiboot,
            progress_fn=messages.append,
            monotonic=_mono,
            sleep_fn=_sleep,
        )
        assert outcome2.status == "skipped"
        assert outcome2.reason == "already_current"
        assert outcome2.sha256 == outcome1.sha256
        assert flash_calls["n"] == 1

        # 3. always on same board -> flashes again even though cached!
        replug_stage["polls"] = 0
        _b3, outcome3 = bootloader.ensure_board_bootloader(
            new_board,
            root_img=root_img,
            mode="always",
            rpiboot_bin="/usr/bin/rpiboot",
            cache_path=cache_path,
            sys_usb_root=usb_root,
            rpiboot_runner=_fake_rpiboot,
            progress_fn=messages.append,
            replug_prompt_after_s=10.0,
            replug_timeout_s=60.0,
            monotonic=_mono,
            sleep_fn=_sleep,
        )
        assert outcome3.status == "written"
        assert flash_calls["n"] == 2

        # 4. never -> skips without extracting or flashing.
        _b4, outcome4 = bootloader.ensure_board_bootloader(
            new_board,
            root_img=tmp_path / "does_not_even_exist.img",
            mode="never",
            rpiboot_bin="/usr/bin/rpiboot",
            cache_path=cache_path,
            sys_usb_root=usb_root,
            rpiboot_runner=_fake_rpiboot,
            progress_fn=messages.append,
        )
        assert outcome4.status == "skipped"
        assert outcome4.reason == "never"
        assert flash_calls["n"] == 2


@pytest.mark.unit
class TestDiskUsbPortSpeedAndLedgerR2R5R7:
    """R2, R5, R7: sysfs USB port/speed mapping, rpiboot -i, and ledger compatibility."""

    def test_read_disk_usb_port_and_speed_distinguishes_sibling_ports(self, tmp_path: Path) -> None:
        from _provision import disks

        sys_devices = tmp_path / "sys_devices" / "pci0000:00" / "usb1" / "1-2"
        dev_a = sys_devices / "1-2.3" / "1-2.3:1.0" / "host0" / "target0:0:0" / "0:0:0:0"
        dev_b = sys_devices / "1-2.4" / "1-2.4:1.0" / "host1" / "target1:0:0" / "1:0:0:0"
        dev_a.mkdir(parents=True)
        dev_b.mkdir(parents=True)

        usb_root = tmp_path / "sys_usb"
        _make_fake_usb_device(usb_root, "1-2.3", serial="10000000aaaa1111", speed="480")
        _make_fake_usb_device(usb_root, "1-2.4", serial="10000000bbbb2222", speed="5000")

        block_root = tmp_path / "sys_block"
        (block_root / "sdb").mkdir(parents=True)
        (block_root / "sdc").mkdir(parents=True)
        os.symlink(dev_a, block_root / "sdb" / "device")
        os.symlink(dev_b, block_root / "sdc" / "device")

        assert disks.read_disk_usb_port("sdb", sys_block_root=block_root) == "1-2.3"
        assert disks.read_disk_usb_port("sdc", sys_block_root=block_root) == "1-2.4"
        assert disks.read_disk_usb_port("sdd", sys_block_root=block_root) is None

        speed_a = disks.read_disk_usb_speed("sdb", sys_block_root=block_root, sys_usb_root=usb_root)
        speed_b = disks.read_disk_usb_speed("sdc", sys_block_root=block_root, sys_usb_root=usb_root)
        assert speed_a is not None and "480" in speed_a
        assert speed_b is not None and "5000" in speed_b
        assert (
            disks.read_disk_usb_speed("sdd", sys_block_root=block_root, sys_usb_root=usb_root)
            is None
        )

    def test_rpiboot_disk_mode_passes_serial_and_wait_filters_port_r2(self, tmp_path: Path) -> None:
        from _provision import disks

        gadget = tmp_path / "mass-storage-gadget64"
        gadget.mkdir()
        seen_cmds: list[list[str]] = []

        def _runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            seen_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        disks.boot_rpiboot_usb_disk_mode(
            "/usr/bin/rpiboot",
            gadget,
            serial="10000000aaaa1111",
            timeout_s=90,
            runner=_runner,
        )
        assert seen_cmds == [
            [
                "sudo",
                "timeout",
                "90",
                "/usr/bin/rpiboot",
                "-i",
                "10000000aaaa1111",
                "-v",
                "-d",
                str(gadget),
            ]
        ]

        # Disk appearing on a different port is ignored by disk_filter.
        d_other = disks.DiskInfo(
            name="sdb",
            path="/dev/sdb",
            real_path="/dev/sdb",
            size_bytes=64 * 1024**3,
            tran="usb",
            removable=True,
            disk_type="disk",
            model="Other USB",
            serial="OTHER-SER",
            usb_port="1-9",
        )
        d_board = disks.DiskInfo(
            name="sdc",
            path="/dev/sdc",
            real_path="/dev/sdc",
            size_bytes=64 * 1024**3,
            tran="usb",
            removable=True,
            disk_type="disk",
            model="Pi Medium",
            serial="PI-SER",
            usb_port="1-2.3",
        )
        polls = {"n": 0}

        def _facts() -> list[disks.DiskInfo]:
            polls["n"] += 1
            return [d_other] if polls["n"] == 1 else [d_other, d_board]

        appeared = disks.wait_for_new_disk(
            [],
            facts_reader=_facts,
            disk_filter=lambda d: d.usb_port == "1-2.3",
            settle_s=0.0,
            poll_interval_s=0.0,
        )
        assert [d.name for d in appeared] == ["sdc"]

    def test_ledger_records_way_board_suffix_bootloader_and_reads_older_lines_r5(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger

        lp = tmp_path / "batch.ledger.jsonl"
        sid1 = ledger.generate_uuid7()
        sid2 = ledger.generate_uuid7()
        sid3 = ledger.generate_uuid7()

        # Older ledger line (without way, board_serial_suffix, bootloader) stays readable.
        old_line = json.dumps(
            {
                "schema_version": 1,
                "event": "written",
                "batch_id": "b1",
                "station_id": sid1,
                "name": "Legacy",
                "host": "silvasonic-legacy",
                "bundle_release": "0.14.0+12345678",
                "bundle_sha256": "a" * 64,
                "medium": {
                    "model": "SD",
                    "size_bytes": 64_000_000_000,
                    "serial": "S1",
                    "gpt_guid": "g1",
                },
                "token_id": None,
                "token_prefix": None,
                "token_status": None,
                "ssh_host_key_fingerprints": None,
                "timestamp": "2026-12-28T10:00:00Z",
            }
        )
        lp.write_text(old_line + "\n", encoding="utf-8")

        # New USB line with written bootloader.
        ledger.record_write_completed(
            lp,
            batch_id="b1",
            station_id=sid2,
            name="UsbStation",
            host="silvasonic-usb",
            bundle_release="0.14.0+12345678",
            bundle_sha256="b" * 64,
            medium=ledger.MediumRecord(
                model="NVMe", size_bytes=256_000_000_000, serial="S2", gpt_guid="g2"
            ),
            way="usb",
            board_serial_suffix="aa1111",
            bootloader=ledger.BootloaderRecord(
                status="written", date="2026-01-15", sha256="c" * 64
            ),
        )
        # Reader line and skipped-never USB line.
        ledger.record_write_completed(
            lp,
            batch_id="b1",
            station_id=sid3,
            name="ReaderStation",
            host="silvasonic-reader",
            bundle_release="0.14.0+12345678",
            bundle_sha256="b" * 64,
            medium=ledger.MediumRecord(
                model="SD", size_bytes=64_000_000_000, serial="S3", gpt_guid="g3"
            ),
            way="reader",
        )

        events = ledger.read_ledger(lp)
        assert len(events) == 3
        assert events[0].way is None and events[0].bootloader is None
        assert events[1].way == "usb"
        assert events[1].board_serial_suffix == "aa1111"
        assert events[1].bootloader == ledger.BootloaderRecord(
            status="written", date="2026-01-15", sha256="c" * 64
        )
        assert events[2].way == "reader"
        assert events[2].board_serial_suffix is None
        assert events[2].bootloader is None

    def test_wait_loops_always_terminate_by_deadline_on_injected_clock(
        self, tmp_path: Path
    ) -> None:
        from _provision import bootloader, disks

        usb_root = tmp_path / "sys_usb"
        usb_root.mkdir()
        clock = {"t": 0.0, "ticks": 0}

        def _mono() -> float:
            return clock["t"]

        def _sleep(dt_s: float) -> None:
            clock["ticks"] += 1
            clock["t"] += max(dt_s, 1.0)

        with pytest.raises(bootloader.BootloaderError):
            bootloader.wait_for_rpiboot_board(
                sys_usb_root=usb_root,
                timeout_s=5.0,
                poll_interval_s=1.0,
                monotonic=_mono,
                sleep_fn=_sleep,
            )
        assert clock["ticks"] <= 6

        clock["t"] = 0.0
        clock["ticks"] = 0
        board = bootloader.UsbBootBoard(usb_port="1-2.1", serial="10000000aaaa1111", devnum="5")
        with pytest.raises(bootloader.BootloaderError):
            bootloader.wait_for_board_replug(
                board,
                sys_usb_root=usb_root,
                prompt_after_s=2.0,
                timeout_s=5.0,
                poll_interval_s=1.0,
                monotonic=_mono,
                sleep_fn=_sleep,
            )
        assert clock["ticks"] <= 6

        # Even if a disk list oscillates every poll, wait_for_new_disk stops at deadline.
        clock["t"] = 0.0
        clock["ticks"] = 0
        d1 = disks.DiskInfo(
            name="sdb",
            path="/dev/sdb",
            real_path="/dev/sdb",
            size_bytes=64 * 1024**3,
            tran="usb",
            removable=True,
            disk_type="disk",
            model="Osc",
            serial="OSC1",
            usb_port="1-2.1",
        )
        flip = {"n": 0}

        def _osc_facts() -> list[disks.DiskInfo]:
            flip["n"] += 1
            return [d1] if flip["n"] % 2 else []

        res = disks.wait_for_new_disk(
            [],
            facts_reader=_osc_facts,
            timeout_s=5.0,
            settle_s=3.0,
            poll_interval_s=1.0,
            monotonic=_mono,
            sleep_fn=_sleep,
        )
        assert clock["ticks"] <= 6
        assert isinstance(res, list)
