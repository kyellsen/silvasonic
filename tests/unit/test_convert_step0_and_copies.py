"""Unit tests for Step 0 read-only inventory, hard blockers, and verified copies (R2, R3)."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import sqlite3
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"


def _import_modules() -> tuple[Any, Any, Any, Any, Any]:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    convert = importlib.import_module("convert")
    common = importlib.import_module("_convert.common")
    ext4 = importlib.import_module("_convert.ext4")
    step0 = importlib.import_module("_convert.step0")
    copies = importlib.import_module("_convert.copies")
    return convert, common, ext4, step0, copies


def _snapshot_tree(root: Path) -> dict[str, tuple[int, str]]:
    """Return a deterministic byte-for-byte snapshot of every file/symlink under *root*."""
    snap: dict[str, tuple[int, str]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        cur = Path(dirpath)
        for name in filenames:
            p = cur / name
            rel = p.relative_to(root).as_posix()
            st = p.lstat()
            if p.is_symlink():
                snap[rel] = (st.st_mode, f"link:{os.readlink(p)}")
            else:
                snap[rel] = (st.st_mode, hashlib.sha256(p.read_bytes()).hexdigest())
    return snap


def _build_fabricated_station(
    base: Path,
    *,
    mbr_id: int = 0xDEADBEEF,
    uid_450_taken: bool = False,
    unshrinkable_ext4: bool = False,
    low_memory_kib: int | None = None,
    unrewritable_mbr_file: bool = False,
    wifi_interface_will_change: bool = False,
) -> dict[str, Path]:
    """Create a realistic fabricated station root, MBR disk image, and real ext4 partition image."""
    root = base / "root"
    (root / "etc" / "silvasonic" / "credentials").mkdir(parents=True)
    (root / "etc" / "NetworkManager" / "system-connections").mkdir(parents=True)
    (root / "etc" / "ssh").mkdir(parents=True)
    (root / "etc" / "systemd" / "network").mkdir(parents=True)
    (root / "etc" / "cron.d").mkdir(parents=True)
    (root / "var" / "spool" / "cron" / "crontabs").mkdir(parents=True)
    (root / "home" / "operator" / ".ssh").mkdir(parents=True)
    (root / "boot" / "firmware").mkdir(parents=True)
    (root / "proc").mkdir(parents=True)
    (root / "var" / "lib" / "silvasonic" / "database").mkdir(parents=True)
    (root / "var" / "lib" / "silvasonic" / "config").mkdir(parents=True)
    (root / "var" / "lib" / "silvasonic" / "recorder" / "mic1" / "data" / "raw").mkdir(parents=True)
    (root / "var" / "lib" / "silvasonic" / "network-helper").mkdir(parents=True)

    # Secrets with unmistakable sentinels to prove nothing ever prints them
    (root / "etc" / "silvasonic" / "credentials" / "encryption-key").write_text(
        "SUPER_SECRET_ENC_KEY_998877\n", encoding="utf-8"
    )
    (root / "etc" / "silvasonic" / "credentials" / "fleet-token").write_text(
        "SUPER_SECRET_FLEET_TOKEN_665544\n", encoding="utf-8"
    )
    (root / "etc" / "silvasonic" / "gateway.env").write_text(
        "SILVASONIC_GATEWAY_HASH=SUPER_SECRET_GATEWAY_HASH\n", encoding="utf-8"
    )
    (root / "etc" / "ssh" / "ssh_host_ed25519_key").write_text(
        "-----BEGIN OPENSSH PRIVATE KEY-----\nSUPER_SECRET_SSH_PRIVKEY\n-----END-----\n",
        encoding="utf-8",
    )
    (root / "etc" / "ssh" / "ssh_host_ed25519_key.pub").write_text(
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey station\n", encoding="utf-8"
    )
    (root / "home" / "operator" / ".ssh" / "authorized_keys").write_text(
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOperatorKey op\n", encoding="utf-8"
    )

    # Wi-Fi profile (also carries a secret PSK)
    iface_line = "interface-name=wlx001122334455\n" if wifi_interface_will_change else ""
    (root / "etc" / "NetworkManager" / "system-connections" / "station.nmconnection").write_text(
        "[connection]\n"
        "id=station-wifi\n"
        "type=wifi\n"
        f"{iface_line}"
        "[wifi-security]\n"
        "psk=SUPER_SECRET_WIFI_PSK_112233\n",
        encoding="utf-8",
    )
    if wifi_interface_will_change:
        (root / "etc" / "systemd" / "network" / "73-usb-net-by-mac.link").write_text(
            "[Match]\nType=wlan\n[Link]\nNamePolicy=mac\n", encoding="utf-8"
        )

    # Passwd & group
    passwd_lines = [
        "root:x:0:0:root:/root:/bin/bash",
        "operator:x:1000:1000::/home/operator:/bin/bash",
        "silvasonic:x:996:996:Silvasonic:/var/lib/silvasonic:/usr/sbin/nologin",
    ]
    group_lines = [
        "root:x:0:",
        "operator:x:1000:",
        "silvasonic:x:996:",
    ]
    if uid_450_taken:
        passwd_lines.append("otherdaemon:x:450:450:Other:/nonexistent:/usr/sbin/nologin")
        group_lines.append("otherdaemon:x:450:")
    (root / "etc" / "passwd").write_text("\n".join(passwd_lines) + "\n", encoding="utf-8")
    (root / "etc" / "group").write_text("\n".join(group_lines) + "\n", encoding="utf-8")

    # Memory info
    mem_kib = low_memory_kib if low_memory_kib is not None else 8 * 1024 * 1024
    (root / "proc" / "meminfo").write_text(
        f"MemTotal:       {mem_kib} kB\nMemAvailable:   {int(mem_kib * 0.8)} kB\n",
        encoding="utf-8",
    )

    # Kernel config with watchdog options
    (root / "boot" / "config-6.12.0-rpi5").write_text(
        "CONFIG_BCM2835_WDT=y\n"
        "CONFIG_WATCHDOG_HANDLE_BOOT_ENABLED=y\n"
        "CONFIG_WATCHDOG_OPEN_TIMEOUT=y\n",
        encoding="utf-8",
    )

    # Boot files + fstab referencing MBR identifier
    mbr_hex = f"{mbr_id:08x}"
    (root / "boot" / "firmware" / "cmdline.txt").write_text(
        f"console=serial0,115200 console=tty1 root=PARTUUID={mbr_hex}-02 "
        "rootfstype=ext4 fsck.repair=yes rootwait cgroup_enable=memory "
        "cfg80211.ieee80211_regdom=DE\n",
        encoding="utf-8",
    )
    (root / "boot" / "firmware" / "config.txt").write_text("arm_64bit=1\n", encoding="utf-8")
    (root / "etc" / "fstab").write_text(
        f"PARTUUID={mbr_hex}-01 /boot/firmware vfat defaults 0 2\n"
        f"PARTUUID={mbr_hex}-02 / ext4 defaults,noatime 0 1\n",
        encoding="utf-8",
    )
    if unrewritable_mbr_file:
        (root / "etc" / "crypttab").write_text(
            f"extra PARTUUID={mbr_hex}-02 none luks\n", encoding="utf-8"
        )

    # Config + kept recording + real SQLite DB in WAL mode
    (root / "var" / "lib" / "silvasonic" / "config" / "station.yaml").write_text(
        "profile: test\n", encoding="utf-8"
    )
    kept_rec = (
        root
        / "var"
        / "lib"
        / "silvasonic"
        / "recorder"
        / "mic1"
        / "data"
        / "raw"
        / "2026-12-05T10-00-00Z_10s.flac"
    )
    kept_rec.write_bytes(b"fLaC" + b"\x42" * 2048)

    db_path = root / "var" / "lib" / "silvasonic" / "database" / "silvasonic.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO t VALUES (1, 'initial')")
    conn.commit()
    conn.close()

    # Build real ext4 image (32 MiB) and whole-disk MBR image (128 MiB)
    ext4_img = base / "root_part.ext4"
    with ext4_img.open("wb") as fh:
        fh.truncate(32 * 1024 * 1024)
    mkfs_cmd = ["mkfs.ext4", "-q", "-F", "-b", "4096"]
    if unshrinkable_ext4:
        mkfs_cmd.extend(["-O", "bigalloc"])
    mkfs_cmd.append(str(ext4_img))
    subprocess.run(mkfs_cmd, check=True)

    disk_img = base / "disk.img"
    total_sectors = 200_000
    with disk_img.open("wb") as fh:
        fh.truncate(total_sectors * 512)
    mbr = bytearray(512)
    mbr[440:444] = struct.pack("<I", mbr_id)
    mbr[446:462] = struct.pack(
        "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x0C, b"\x00\x00\x00", 2048, 20_480
    )
    mbr[462:478] = struct.pack(
        "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x83, b"\x00\x00\x00", 22_528, total_sectors - 22_528
    )
    mbr[510:512] = b"\x55\xaa"
    with disk_img.open("r+b") as fh:
        fh.seek(0)
        fh.write(mbr)

    return {
        "root": root,
        "disk": disk_img,
        "ext4": ext4_img,
        "db": db_path,
        "kept_rec": kept_rec,
    }


class TestStep0ReadOnlyAndBlockers:
    """R2: Step 0 leaves root and disk byte-for-byte unchanged and stops on every hard blocker."""

    def test_step0_reads_everything_and_writes_nothing_to_root_or_disk(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, common, _, step0, _ = _import_modules()
        env = _build_fabricated_station(tmp_path)
        state_dir = tmp_path / "state"

        root_before = _snapshot_tree(env["root"])
        disk_before = env["disk"].read_bytes()
        ext4_before = env["ext4"].read_bytes()

        report = step0.run_step0(
            root=env["root"],
            disk_path=env["disk"],
            root_part_path=env["ext4"],
            state_dir=state_dir,
            apply=True,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
            boot_fs_uuid="ABCD-1234",
        )
        assert report["status"] == "proven"
        assert report["blockers"] == []
        assert report["fsck_ro_elapsed_s"] >= 0.0
        assert report["kernel_watchdog"]["CONFIG_BCM2835_WDT"] == "y"
        assert report["station_user"]["uid"] == 996
        assert "boot/firmware/cmdline.txt" in report["mbr_id_files"]["rewritable"]
        assert "etc/fstab" in report["mbr_id_files"]["rewritable"]
        assert (state_dir / "step0_report.json").is_file()
        assert (state_dir / "state.json").is_file()

        # Byte-for-byte immutability of root, disk, and ext4 partition image
        assert _snapshot_tree(env["root"]) == root_before
        assert env["disk"].read_bytes() == disk_before
        assert env["ext4"].read_bytes() == ext4_before

        # Secrets must NEVER appear in stdout, stderr, report, or state
        captured = capsys.readouterr()
        blob = (
            captured.out
            + captured.err
            + (state_dir / "step0_report.json").read_text(encoding="utf-8")
            + (state_dir / "state.json").read_text(encoding="utf-8")
        )
        for secret in (
            "SUPER_SECRET_ENC_KEY_998877",
            "SUPER_SECRET_FLEET_TOKEN_665544",
            "SUPER_SECRET_GATEWAY_HASH",
            "SUPER_SECRET_SSH_PRIVKEY",
            "SUPER_SECRET_WIFI_PSK_112233",
        ):
            assert secret not in blob

        # State recorded step 0 as proven
        state = common.StateStore(state_dir).load()
        assert state["steps"]["0"]["status"] == "proven"

    @pytest.mark.parametrize(
        ("kwargs", "expected_code"),
        [
            ({"uid_450_taken": True}, "uid_450_taken"),
            ({"unshrinkable_ext4": True}, "ext4_unshrinkable_feature"),
            ({"low_memory_kib": 256 * 1024}, "memory_too_small"),
            ({"unrewritable_mbr_file": True}, "unrewritable_mbr_reference"),
            ({"wifi_interface_will_change": True}, "wifi_interface_name_change"),
        ],
    )
    def test_step0_hard_blockers_end_conversion(
        self, tmp_path: Path, kwargs: dict[str, Any], expected_code: str
    ) -> None:
        _, common, _, step0, _ = _import_modules()
        env = _build_fabricated_station(tmp_path, **kwargs)
        state_dir = tmp_path / "state"

        with pytest.raises(common.BlockedError) as exc_info:
            step0.run_step0(
                root=env["root"],
                disk_path=env["disk"],
                root_part_path=env["ext4"],
                state_dir=state_dir,
                apply=True,
                boot_slot_bytes=4 * 1024 * 1024,
                root_slot_bytes=16 * 1024 * 1024,
                safety_margin_bytes=256 * 1024,
                boot_fs_uuid="ABCD-1234",
            )
        assert expected_code in str(exc_info.value)
        report = json.loads((state_dir / "step0_report.json").read_text(encoding="utf-8"))
        assert report["status"] == "blocked"
        codes = {b["code"] for b in report["blockers"]}
        assert expected_code in codes
        # Step 0 MUST NOT be marked proven when blocked
        state = common.StateStore(state_dir).load()
        assert state["steps"]["0"]["status"] == "blocked"


class TestCopiesAndVerifyCopies:
    """R3: Manifest + SHA-256, SQLite backup API, off-disk refusal, verify-copies, no secrets."""

    def test_copies_uses_sqlite_backup_and_verifies_off_host_and_gates_step1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, common, _, step0, copies = _import_modules()
        env = _build_fabricated_station(tmp_path)
        state_dir = tmp_path / "state"
        step0.run_step0(
            root=env["root"],
            disk_path=env["disk"],
            root_part_path=env["ext4"],
            state_dir=state_dir,
            apply=True,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
            boot_fs_uuid="ABCD-1234",
        )

        # Refuses destination inside the converted root unless --fetch-from-here is given
        in_root_dest = env["root"] / "var" / "tmp" / "copies"
        with pytest.raises(common.PreconditionError, match="fetch-from-here"):
            copies.run_copies(
                root=env["root"],
                disk_path=env["disk"],
                state_dir=state_dir,
                dest_dir=in_root_dest,
                keep_paths=[env["kept_rec"]],
                fetch_from_here=False,
                apply=True,
            )

        # Hold an open WAL connection with uncheckpointed committed row while taking copies!
        live_conn = sqlite3.connect(str(env["db"]))
        live_conn.execute("INSERT INTO t VALUES (2, 'wal_committed')")
        live_conn.commit()
        # Keep a reader open so WAL is NOT auto-checkpointed into the main file
        reader = sqlite3.connect(str(env["db"]))
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM t").fetchall()

        dest_dir = tmp_path / "external_copies"
        try:
            res = copies.run_copies(
                root=env["root"],
                disk_path=env["disk"],
                state_dir=state_dir,
                dest_dir=dest_dir,
                keep_paths=[env["kept_rec"]],
                fetch_from_here=True,
                apply=True,
            )
        finally:
            reader.rollback()
            reader.close()
            live_conn.close()

        assert res["status"] == "copied"
        manifest_path = dest_dir / "manifest.json"
        assert manifest_path.is_file()

        # Copied SQLite DB MUST have row 2 (from WAL via sqlite3.backup, not raw file copy!)
        copied_db = dest_dir / "database" / "silvasonic.db"
        assert copied_db.is_file()
        chk = sqlite3.connect(str(copied_db))
        try:
            assert chk.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            rows = chk.execute("SELECT id, val FROM t ORDER BY id").fetchall()
            assert rows == [(1, "initial"), (2, "wal_committed")]
        finally:
            chk.close()

        # Before verify-copies, require_copies_verified MUST refuse!
        state = common.StateStore(state_dir).load()
        with pytest.raises(common.PreconditionError, match="verified"):
            common.require_copies_verified(state)

        # Simulate fetching copies to another machine and running standalone verify-copies
        verify_res = copies.run_verify_copies(copies_dir=dest_dir)
        assert verify_res["verified"] is True
        receipt = verify_res["receipt_sha256"]
        assert len(receipt) == 64

        # Tampering with any copied file makes verify-copies fail!
        kept_copy = next(p for p in (dest_dir / "kept").rglob("*.flac"))
        orig_bytes = kept_copy.read_bytes()
        kept_copy.write_bytes(orig_bytes[:-1] + b"\xff")
        with pytest.raises(common.ConvertError, match="SHA-256"):
            copies.run_verify_copies(copies_dir=dest_dir)
        kept_copy.write_bytes(orig_bytes)

        # Recording a wrong receipt fails; recording the real receipt unlocks step 1!
        with pytest.raises(common.PreconditionError, match="receipt"):
            copies.record_copies_verification(
                state_dir=state_dir, receipt_sha256="0" * 64, apply=True
            )
        copies.record_copies_verification(state_dir=state_dir, receipt_sha256=receipt, apply=True)
        state_after = common.StateStore(state_dir).load()
        common.require_copies_verified(state_after)

        # Verify zero secrets leaked to stdout/stderr/manifest/state
        captured = capsys.readouterr()
        blob = (
            captured.out
            + captured.err
            + manifest_path.read_text(encoding="utf-8")
            + (state_dir / "state.json").read_text(encoding="utf-8")
        )
        for secret in (
            "SUPER_SECRET_ENC_KEY_998877",
            "SUPER_SECRET_FLEET_TOKEN_665544",
            "SUPER_SECRET_GATEWAY_HASH",
            "SUPER_SECRET_SSH_PRIVKEY",
            "SUPER_SECRET_WIFI_PSK_112233",
        ):
            assert secret not in blob
