"""Unit tests for Step 7 staging (R3), R4 verification, R13 state, R14 login, R17 kill sweeps."""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"
SLOT_ROOT = REPO_ROOT / "deploy" / "slot"
SCRIPTS_DIR = REPO_ROOT / "scripts"
PERSISTENCE_TSV = REPO_ROOT / "deploy" / "image" / "persistence.tsv"
STATION_APPLICATION_ID = 0x5356534E


def _import_convert(name: str) -> Any:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    return importlib.import_module(name)


def _generate_signing_cert(tmp_path: Path, name: str = "signer") -> tuple[Path, Path]:
    key_path = tmp_path / f"{name}.key.pem"
    cert_path = tmp_path / f"{name}.cert.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "30",
            "-subj",
            f"/CN=silvasonic-test-{name}",
        ],
        check=True,
        capture_output=True,
    )
    return key_path, cert_path


def _build_signed_slot_bundle(
    tmp_path: Path,
    *,
    key_path: Path,
    cert_path: Path,
    release: str = "0.14.0+11111111",
    platform: str = "rpi5-arm64",
    schema_head: int = 12,
    models: list[dict[str, Any]] | None = None,
    boot_bytes: bytes = b"BOOTIMG" * 2048,
    root_bytes: bytes = b"ROOTIMG" * 4096,
    bundle_name: str = "slot-b.bundle.tar",
) -> Path:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    builder = importlib.import_module("build_slot_bundle")

    boot_img = tmp_path / f"{bundle_name}.boot.img"
    root_img = tmp_path / f"{bundle_name}.root.img"
    boot_img.write_bytes(boot_bytes)
    root_img.write_bytes(root_bytes)

    models_json: Path | None = None
    if models is not None:
        models_json = tmp_path / f"{bundle_name}.models.json"
        models_json.write_text(json.dumps(models), encoding="utf-8")

    out = tmp_path / bundle_name
    builder.build_slot_bundle(
        boot_image=boot_img,
        root_image=root_img,
        release=release,
        platform=platform,
        schema_head=schema_head,
        key_path=key_path,
        cert_path=cert_path,
        output_path=out,
        models_path=models_json,
    )
    return out


class _RecordingFsOps:
    """In-memory ownership tracker so unprivileged tests verify exact image numeric UID/GID."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.owners: dict[str, tuple[int, int]] = {}

    def _key(self, path: Path) -> str:
        return os.path.relpath(path.resolve(strict=False), self.root).replace(os.sep, "/")

    def chown(self, path: Path, uid: int, gid: int) -> None:
        key = self._key(path)
        cur_u, cur_g = self.owners.get(key, (0, 0))
        self.owners[key] = (cur_u if uid == -1 else uid, cur_g if gid == -1 else gid)

    def get_owner(self, path: Path) -> tuple[int, int]:
        return self.owners.get(self._key(path), (0, 0))


def _make_station_and_slot_b_fixture(
    tmp_path: Path,
    *,
    station_release: str = "0.14.0+11111111",
    image_release: str = "0.14.0+11111111",
    station_schema_head: int = 12,
    image_schema_head: int = 12,
    db_version: int = 12,
    station_uid: int = 450,
    with_fleet_env: bool = False,
    with_fleet_token: bool = False,
    shared_readonly: tuple[Path, Path, Path, Path] | None = None,
) -> dict[str, Any]:
    """Create a complete synthetic station tree, slot-b root tree, GPT disk, and signed bundle."""
    common = _import_convert("_convert.common")
    gpt = _import_convert("_convert.gpt")

    tmp_path.mkdir(parents=True, exist_ok=True)

    # 1. GPT disk & state proven through step 6
    total_sectors = 200_000
    layout = gpt.compute_target_layout(
        disk_size_bytes=total_sectors * 512,
        sector_size=512,
        p1_start=2048,
        p1_size=20_480,
        p2_start=22_528,
        fs_block_size=4096,
        boot_slot_bytes=4 * 1024 * 1024,
        root_slot_bytes=16 * 1024 * 1024,
        safety_margin_bytes=256 * 1024,
    )
    ids = gpt.generate_gpt_identifiers(6)
    if shared_readonly is not None:
        disk_img = shared_readonly[0]
    else:
        disk_img = tmp_path / "disk.img"
        with disk_img.open("wb") as fh:
            fh.truncate(total_sectors * 512)
        gpt.write_gpt_in_order(disk_img, layout, ids)
    table = gpt.parse_disk_table(disk_img)

    state_dir = tmp_path / "state"
    state = common.new_initial_state(
        disk_fingerprint=common.fingerprint_from_table(
            disk_img,
            table,
            boot_fs_uuid="1122-3344",
            root_fs_uuid="11111111-2222-3333-4444-555555555555",
            root_block_size=4096,
            root_block_count=layout.new_fs_blocks,
        ),
        target_layout=layout.to_dict(),
        saved_sector0_path=str(state_dir / "saved_sector0.bin"),
        saved_sector0_sha256="0" * 64,
    )
    state["gpt_identifiers"] = ids.to_dict()
    state["copies"]["verified"] = True
    for s in range(7):
        state["steps"][str(s)] = {"status": "proven"}
    common.StateStore(state_dir).save(state)

    # 2. Today's station root (also partition 2 / data!)
    root = tmp_path / "station_root"
    for rel in (
        "etc/silvasonic/credentials",
        "etc/silvasonic/recorder",
        "etc/NetworkManager/system-connections",
        "var/lib/NetworkManager",
        "var/lib/systemd/rfkill",
        "var/lib/systemd/timesync",
        "var/lib/caddy",
        "var/log/journal/0123456789abcdef0123456789abcdef",
        "etc/ssh",
        "home/silvasonic/.ssh",
        "home/silvasonic/notes",
        "boot/firmware",
        "opt/silvasonic/current",
        "var/lib/silvasonic/database",
        "var/lib/silvasonic/models",
        "var/lib/silvasonic/recorder",
        "var/lib/silvasonic/config",
        "proc",
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)

    # Today's station has DYNAMIC UIDs for caddy/timesync/journal (different from image!)
    # and login account IS silvasonic (R14: UID 450 after step 2, home /home/silvasonic)
    (root / "etc/passwd").write_text(
        "root:x:0:0:root:/root:/bin/bash\n"
        f"silvasonic:x:{station_uid}:{station_uid}:Silvasonic:/home/silvasonic:/bin/bash\n"
        "caddy:x:111:119:Caddy:/var/lib/caddy:/usr/sbin/nologin\n"
        "systemd-timesync:x:996:996:Timesync:/:/usr/sbin/nologin\n",
        encoding="utf-8",
    )
    (root / "etc/group").write_text(
        "root:x:0:\n"
        f"silvasonic:x:{station_uid}:\n"
        "caddy:x:119:\n"
        "systemd-timesync:x:996:\n"
        "systemd-journal:x:999:\n",
        encoding="utf-8",
    )
    (root / "etc/machine-id").write_text("0123456789abcdef0123456789abcdef\n", encoding="utf-8")
    (root / "etc/hostname").write_text("field-unit-01\n", encoding="utf-8")
    (root / "etc/timezone").write_text("Europe/Berlin\n", encoding="utf-8")
    (root / "boot/firmware/cmdline.txt").write_text(
        "console=tty1 root=UUID=11111111-2222-3333-4444-555555555555 "
        "fsck.repair=yes rootwait cgroup_enable=memory cfg80211.ieee80211_regdom=DE\n",
        encoding="utf-8",
    )
    (root / "etc/NetworkManager/system-connections/site-wifi.nmconnection").write_text(
        "[connection]\nid=site-wifi\ntype=wifi\n", encoding="utf-8"
    )
    os.chmod(root / "etc/NetworkManager/system-connections/site-wifi.nmconnection", 0o600)
    (root / "var/lib/NetworkManager/NetworkManager.state").write_text("[main]\n", encoding="utf-8")
    (root / "var/lib/systemd/rfkill/pci-wlan").write_text("0\n", encoding="utf-8")
    (root / "var/lib/systemd/timesync/clock").write_bytes(b"")
    (root / "var/lib/caddy/autosave.json").write_text("{}\n", encoding="utf-8")
    (root / "var/log/journal/0123456789abcdef0123456789abcdef/system.journal").write_bytes(
        b"JRNL" * 16
    )

    # SSH host keys (3 pairs) and silvasonic's login authorized_keys (R14)
    for algo in ("ed25519", "ecdsa", "rsa"):
        priv = root / f"etc/ssh/ssh_host_{algo}_key"
        pub = root / f"etc/ssh/ssh_host_{algo}_key.pub"
        priv.write_text(f"PRIVATE-{algo}-KEY\n", encoding="utf-8")
        os.chmod(priv, 0o600)
        pub.write_text(f"ssh-{algo} AAAA-HOST-{algo}\n", encoding="utf-8")
        os.chmod(pub, 0o644)

    auth_keys = root / "home/silvasonic/.ssh/authorized_keys"
    auth_keys.write_text(
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITESTKEY operator\n", encoding="utf-8"
    )
    os.chmod(auth_keys, 0o600)
    # Extra files in old home that must NOT be copied automatically, only listed by name & size!
    (root / "home/silvasonic/notes/field_log.txt").write_text(
        "SUPER-SECRET-HOME-CONTENT-NEVER-PRINTED\n", encoding="utf-8"
    )
    (root / "home/silvasonic/.bashrc").write_text("# bashrc\n", encoding="utf-8")

    # Identity & credentials under /etc/silvasonic
    enc_key = root / "etc/silvasonic/credentials/encryption-key"
    enc_key.write_text("SECRET-ENC-KEY-VALUE\n", encoding="utf-8")
    os.chmod(enc_key, 0o600)
    gw_env = root / "etc/silvasonic/gateway.env"
    gw_env.write_text("SILVASONIC_GATEWAY_PASSWORD_HASH=$2a$10$abc\n", encoding="utf-8")
    os.chmod(gw_env, 0o600)
    if with_fleet_env:
        (root / "etc/silvasonic/fleet.env").write_text("SILVASONIC_FLEET_URL=https://x\n")
        os.chmod(root / "etc/silvasonic/fleet.env", 0o600)
    if with_fleet_token:
        ft = root / "etc/silvasonic/credentials/fleet-token"
        ft.write_text("sft_secret_token\n", encoding="utf-8")
        os.chmod(ft, 0o600)
    # Unreferenced / non-carried file under /etc/silvasonic (must be listed by name, NEVER content!)
    stray = root / "etc/silvasonic/cutover-state.json"
    stray.write_text('{"secret_marker": "DO_NOT_LEAK_THIS_CONTENT"}\n', encoding="utf-8")
    stray2 = root / "etc/silvasonic/legacy-notes.txt"
    stray2.write_text("PRIVATE-STRAY-BODY\n", encoding="utf-8")

    # Station release & SQLite DB
    (root / "opt/silvasonic/current/release.env").write_text(
        f"SILVASONIC_RELEASE_VERSION={station_release}\n", encoding="utf-8"
    )
    (root / "opt/silvasonic/current/manifest.json").write_text(
        json.dumps(
            {"version": station_release.split("+")[0], "min_schema_version": station_schema_head}
        ),
        encoding="utf-8",
    )
    db_path = root / "var/lib/silvasonic/database/silvasonic.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(f"PRAGMA application_id = {STATION_APPLICATION_ID}")
    conn.execute(f"PRAGMA user_version = {db_version}")
    conn.commit()
    conn.close()

    # Model file on station
    model_data = b"BIRDNET-MODEL-BYTES" * 100
    model_sha = hashlib.sha256(model_data).hexdigest()
    model_rel = "birdnet/model.onnx"
    model_file = root / "var/lib/silvasonic/models" / model_rel
    model_file.parent.mkdir(parents=True, exist_ok=True)
    model_file.write_bytes(model_data)
    models_spec = [
        {
            "id": "birdnet-v3.0-10k-bnl-fp16",
            "path": model_rel,
            "sha256": model_sha,
            "size_bytes": len(model_data),
        }
    ]

    # 3. Slot B root filesystem tree (as the mounted ext4 root-b looks after streaming)
    slot_b_root = tmp_path / "slot_b_root"
    for rel in (
        "etc/ssh/sshd_config.d",
        "etc/systemd/system/multi-user.target.wants",
        "etc/systemd/system/timers.target.wants",
        "etc/systemd/system/sysinit.target.wants",
        "etc/systemd/system/caddy.service.d",
        "opt/silvasonic/current",
    ):
        (slot_b_root / rel).mkdir(parents=True, exist_ok=True)

    # Image fixed UIDs/GIDs from 00-silvasonic-image.conf!
    (slot_b_root / "etc/passwd").write_text(
        "root:x:0:0:root:/root:/bin/bash\n"
        "silvasonic:x:450:450:Silvasonic:/var/lib/silvasonic:/usr/sbin/nologin\n"
        "caddy:x:451:451:Caddy:/var/lib/caddy:/usr/sbin/nologin\n"
        "systemd-timesync:x:452:452:Timesync:/var/lib/systemd/timesync:/usr/sbin/nologin\n"
        "silvasonic-update-fetch:x:454:454:Update Fetcher:/data/update-spool:/usr/sbin/nologin\n"
        "station:x:1000:1000:Silvasonic Station Operator:/home/station:/bin/bash\n",
        encoding="utf-8",
    )
    (slot_b_root / "etc/group").write_text(
        "root:x:0:\n"
        "silvasonic:x:450:\n"
        "caddy:x:451:\n"
        "systemd-timesync:x:452:\n"
        "systemd-journal:x:453:\n"
        "silvasonic-update-fetch:x:454:\n"
        "station:x:1000:\n",
        encoding="utf-8",
    )
    shutil.copy2(
        REPO_ROOT / "deploy/image/rootfs/etc/ssh/sshd_config.d/50-silvasonic.conf",
        slot_b_root / "etc/ssh/sshd_config.d/50-silvasonic.conf",
    )
    (slot_b_root / "opt/silvasonic/current/release.env").write_text(
        f"SILVASONIC_RELEASE_VERSION={image_release}\n", encoding="utf-8"
    )
    (slot_b_root / "opt/silvasonic/current/manifest.json").write_text(
        json.dumps({"version": image_release.split("+")[0], "schema_head": image_schema_head}),
        encoding="utf-8",
    )
    # Copy real switcher units + release credential-loading units into slot_b_root
    src_slot_units = SLOT_ROOT / "etc/systemd/system"
    for unit_file in src_slot_units.glob("silvasonic-slot-*"):
        shutil.copy2(unit_file, slot_b_root / "etc/systemd/system" / unit_file.name)
    for unit_name, wants in (
        ("silvasonic-slot-guard.service", "multi-user.target.wants"),
        ("silvasonic-slot-confirm.service", "multi-user.target.wants"),
        ("silvasonic-slot-deadline.timer", "timers.target.wants"),
        ("silvasonic-slot-outer-deadline.timer", "sysinit.target.wants"),
    ):
        os.symlink(
            f"/etc/systemd/system/{unit_name}",
            slot_b_root / "etc/systemd/system" / wants / unit_name,
        )
    for native_unit in (
        "silvasonic-controller.service",
        "silvasonic-processor.service",
        "silvasonic-fleet-agent.service",
    ):
        shutil.copy2(
            REPO_ROOT / "deploy/native/stage2/systemd" / native_unit,
            slot_b_root / "etc/systemd/system" / native_unit,
        )
    shutil.copy2(
        REPO_ROOT / "deploy/native/stage2/caddy/caddy.service.d/silvasonic.conf",
        slot_b_root / "etc/systemd/system/caddy.service.d/silvasonic.conf",
    )

    # 4. Signed bundle & target partition image files for slot B
    if shared_readonly is not None:
        _, bundle_path, key_path, cert_path = shared_readonly
    else:
        key_path, cert_path = _generate_signing_cert(tmp_path)
        bundle_path = _build_signed_slot_bundle(
            tmp_path,
            key_path=key_path,
            cert_path=cert_path,
            release=image_release,
            schema_head=image_schema_head,
            models=models_spec,
        )
    boot_b_dev = tmp_path / "boot-b.img"
    root_b_dev = tmp_path / "root-b.img"
    boot_b_dev.write_bytes(b"\x00" * (256 * 1024))
    root_b_dev.write_bytes(b"\x00" * (512 * 1024))

    return {
        "disk_img": disk_img,
        "state_dir": state_dir,
        "root": root,
        "slot_b_root": slot_b_root,
        "boot_b_dev": boot_b_dev,
        "root_b_dev": root_b_dev,
        "bundle_path": bundle_path,
        "key_path": key_path,
        "cert_path": cert_path,
        "models_spec": models_spec,
        "fs_ops": _RecordingFsOps(root),
    }


class TestStep7StagingAndPersistenceR3R13R14:
    """R3, R13, R14: Signature check, image UIDs, unknown persistence row error, login migration."""

    def test_r3_r13_r14_step7_stages_slot_b_image_uids_login_and_switcher_arms_it(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        common = _import_convert("_convert.common")
        step7 = _import_convert("_convert.step7")
        slot_bridge = _import_convert("_convert.slot_bridge")
        fx = _make_station_and_slot_b_fixture(tmp_path)
        fs_ops: _RecordingFsOps = fx["fs_ops"]
        fs_ops.chown(fx["root"] / "var/lib/silvasonic", 450, 450)

        # Preview announces sign-in name change (silvasonic -> station), lists old home & stray
        # by name/size only, NEVER printing file contents, and writes nothing!
        preview = step7.run_step7(
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            bundle_path=fx["bundle_path"],
            keyring_path=fx["cert_path"],
            state_dir=fx["state_dir"],
            persistence_path=PERSISTENCE_TSV,
            slot_b_root_dir=fx["slot_b_root"],
            chown_fn=fs_ops.chown,
            owner_fn=fs_ops.get_owner,
            apply=False,
        )
        out = capsys.readouterr().out
        assert preview["status"] == "dry_run"
        assert "station" in out
        assert "silvasonic" in out
        assert "DO_NOT_LEAK_THIS_CONTENT" not in out
        assert "SUPER-SECRET-HOME-CONTENT-NEVER-PRINTED" not in out
        assert "cutover-state.json" in out
        assert "field_log.txt" in out
        assert not (fx["root"] / "silvasonic").exists()
        assert not (fx["root"] / "host").exists()

        # Apply Step 7
        res = step7.run_step7(
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            bundle_path=fx["bundle_path"],
            keyring_path=fx["cert_path"],
            state_dir=fx["state_dir"],
            persistence_path=PERSISTENCE_TSV,
            slot_b_root_dir=fx["slot_b_root"],
            chown_fn=fs_ops.chown,
            owner_fn=fs_ops.get_owner,
            allow_unweighted_io=True,
            apply=True,
        )
        assert res["status"] == "proven"

        root = fx["root"]
        # Relative symlinks on data (A-32)
        assert (root / "silvasonic").is_symlink()
        assert os.readlink(root / "silvasonic") == "var/lib/silvasonic"
        assert (root / "identity").is_symlink()
        assert os.readlink(root / "identity") == "etc/silvasonic"

        # R3: host/ owned by IMAGE numeric UIDs/GIDs (451/452/453/1000), not station's!
        assert fs_ops.get_owner(root / "host/caddy") == (451, 451)
        assert fs_ops.get_owner(root / "host/caddy/autosave.json") == (451, 451)
        assert fs_ops.get_owner(root / "host/timesync") == (452, 452)
        assert fs_ops.get_owner(root / "host/journal") == (0, 453)
        assert fs_ops.get_owner(root / "host/home/station") == (1000, 1000)

        # R14: silvasonic authorized_keys -> host/ssh/authorized_keys/station; old home uncopied!
        st_keys = root / "host/ssh/authorized_keys/station"
        assert st_keys.is_file()
        assert "AAAAC3NzaC1lZDI1NTE5AAAAITESTKEY" in st_keys.read_text(encoding="utf-8")
        assert (root / "host/home/station").is_dir()
        assert list((root / "host/home/station").iterdir()) == []
        assert not (root / "host/home/silvasonic").exists()
        assert any(item["path"] == "notes/field_log.txt" for item in res["old_home_entries"])

        # R3: machine-id written to BOTH host/machine-id and slot_b_root/etc/machine-id (0444)
        assert (root / "host/machine-id").read_text(encoding="utf-8").strip() == (
            "0123456789abcdef0123456789abcdef"
        )
        assert (fx["slot_b_root"] / "etc/machine-id").read_text(encoding="utf-8").strip() == (
            "0123456789abcdef0123456789abcdef"
        )
        assert stat.S_IMODE((fx["slot_b_root"] / "etc/machine-id").stat().st_mode) == 0o444

        # R3: unreferenced /etc/silvasonic files listed by name only
        assert "cutover-state.json" in res["unreferenced_identity_files"]
        assert "legacy-notes.txt" in res["unreferenced_identity_files"]

        # R13: state.json has complete SlotRecord metadata and real SlotSwitcher.activate() arms it!
        slot_state_mod = slot_bridge.load_slot_module("state")
        slot_boot_mod = slot_bridge.load_slot_module("boot")
        slot_switcher_mod = slot_bridge.load_slot_module("switcher")
        slot_confirm_mod = slot_bridge.load_slot_module("confirm")

        st_doc = slot_state_mod.read_state(root / "update/state.json")
        assert st_doc is not None
        assert st_doc.confirmed_slot == "a"
        assert st_doc.slots["a"].kind == "legacy"
        assert st_doc.slots["a"].status == "confirmed"
        rec_b = st_doc.slots["b"]
        assert rec_b.status == "written"
        assert rec_b.kind == "image"
        assert rec_b.release == "0.14.0+11111111"
        assert rec_b.platform == "rpi5-arm64"
        assert rec_b.schema_head == 12
        assert rec_b.boot_size_bytes == len(b"BOOTIMG" * 2048)
        assert rec_b.boot_sha256 == hashlib.sha256(b"BOOTIMG" * 2048).hexdigest()
        assert rec_b.root_size_bytes == len(b"ROOTIMG" * 4096)
        assert rec_b.root_sha256 == hashlib.sha256(b"ROOTIMG" * 4096).hexdigest()
        assert rec_b.bundle_name == fx["bundle_path"].name
        assert rec_b.bundle_sha256 == common.sha256_file(fx["bundle_path"])

        # R13 proof: real SlotSwitcher arms slot B directly from the state Step 7 wrote!
        bootsel_dir = tmp_path / "bootsel"
        backend = slot_boot_mod.FakeBootBackend(
            bootsel_dir=bootsel_dir, booted_slot="a", is_trial=False
        )
        backend.seed_autoboot("a")
        cfg = slot_switcher_mod.SwitcherConfig(
            platform="rpi5-arm64",
            data_dir=root,
            keyring_path=fx["cert_path"],
            run_dir=tmp_path / "run_slot",
            partition_paths={"boot-b": fx["boot_b_dev"], "root-b": fx["root_b_dev"]},
            slot_root_provider=lambda _slot: fx["slot_b_root"],
            is_partition_mounted=lambda _lbl: False,
            now_utc=lambda: dt.datetime.now(dt.UTC),
        )
        from silvasonic_slot import usb_audio as slot_usb_audio_mod

        env = slot_confirm_mod.ConfirmationEnvironment(
            is_data_mounted=lambda: True,
            is_identity_mounted=lambda: True,
            check_topology=lambda: (True, "ok"),
            unit_status=lambda _u: ("active", "success"),
            failed_release_units=lambda: [],
            read_db_schema_version=lambda: 12,
            has_cgroup_memory_controller=lambda: True,
            check_api_health=lambda: (True, "http_200"),
            check_gateway_health=lambda: (True, "http_200"),
            list_recorder_instances=lambda: [],
            is_unit_active=lambda _u: False,
            unit_main_pid=lambda _u: 0,
            read_proc_exe=lambda _p: None,
            exe_in_release=lambda _e, _r: True,
            read_and_validate_status=lambda _p, _i: (None, None, None),
            recorder_status_path=lambda _i: tmp_path / "none",
            recorder_config_path=lambda _i: tmp_path / "none",
            prune_set_aside=lambda: None,
            probe_usb_audio=lambda: slot_usb_audio_mod.UsbAudioProbe(
                readable=True, audio_device_count=0, root_hub_count=1
            ),
            count_alsa_capture_cards=lambda: (0, "ok"),
        )
        switcher = slot_switcher_mod.SlotSwitcher(boot_backend=backend, config=cfg, confirm_env=env)
        act = switcher.activate()
        assert act["target_slot"] == "b"
        assert backend.tryboot_armed is True

    def test_r3_unknown_persistence_row_is_an_error_never_skipped(self, tmp_path: Path) -> None:
        common = _import_convert("_convert.common")
        step7 = _import_convert("_convert.step7")
        fx = _make_station_and_slot_b_fixture(tmp_path)
        bad_tsv = tmp_path / "persistence_unknown.tsv"
        bad_tsv.write_text(
            PERSISTENCE_TSV.read_text(encoding="utf-8")
            + "\nFuture service state\tbind\thost/mystery\t/var/lib/mystery\t"
            "root\troot\t0755\t\tUnknown row\n",
            encoding="utf-8",
        )
        with pytest.raises(common.PreconditionError, match="host/mystery"):
            step7.run_step7(
                root=fx["root"],
                disk_path=fx["disk_img"],
                boot_b_part_path=fx["boot_b_dev"],
                root_b_part_path=fx["root_b_dev"],
                bundle_path=fx["bundle_path"],
                keyring_path=fx["cert_path"],
                state_dir=fx["state_dir"],
                persistence_path=bad_tsv,
                slot_b_root_dir=fx["slot_b_root"],
                chown_fn=fx["fs_ops"].chown,
                owner_fn=fx["fs_ops"].get_owner,
                allow_unweighted_io=True,
                apply=True,
            )

    def test_r3_refuses_foreign_signed_bundle_before_any_write(self, tmp_path: Path) -> None:
        common = _import_convert("_convert.common")
        step7 = _import_convert("_convert.step7")
        fx = _make_station_and_slot_b_fixture(tmp_path)
        _other_k, other_cert = _generate_signing_cert(tmp_path, name="foreign")
        boot_before = fx["boot_b_dev"].read_bytes()
        with pytest.raises(common.PreconditionError, match=r"signature|untrusted|certificate"):
            step7.run_step7(
                root=fx["root"],
                disk_path=fx["disk_img"],
                boot_b_part_path=fx["boot_b_dev"],
                root_b_part_path=fx["root_b_dev"],
                bundle_path=fx["bundle_path"],
                keyring_path=other_cert,
                state_dir=fx["state_dir"],
                persistence_path=PERSISTENCE_TSV,
                slot_b_root_dir=fx["slot_b_root"],
                chown_fn=fx["fs_ops"].chown,
                owner_fn=fx["fs_ops"].get_owner,
                allow_unweighted_io=True,
                apply=True,
            )
        assert fx["boot_b_dev"].read_bytes() == boot_before
        assert not (fx["root"] / "host").exists()

    def test_make_slot_write_runner_requires_root_even_on_systemd_host(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """System-bus systemd-run (IOWeight=50) requires root; unprivileged must return None."""
        slot_bridge = _import_convert("_convert.slot_bridge")
        fake_bin = tmp_path / "silvasonic-slot"
        fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_bin.chmod(0o755)

        monkeypatch.setattr(slot_bridge.shutil, "which", lambda name: "/usr/bin/systemd-run")
        orig_is_dir = Path.is_dir
        monkeypatch.setattr(
            Path,
            "is_dir",
            lambda self: True if str(self) == "/run/systemd/system" else orig_is_dir(self),
        )

        # Unprivileged user on a real systemd host MUST get None (avoids Access denied / polkit)
        monkeypatch.setattr(slot_bridge.os, "geteuid", lambda: 1000)
        assert slot_bridge.make_slot_write_runner(slot_bin=fake_bin) is None

        # Root on a real systemd host MUST get a callable systemd-run runner
        monkeypatch.setattr(slot_bridge.os, "geteuid", lambda: 0)
        runner = slot_bridge.make_slot_write_runner(slot_bin=fake_bin)
        assert callable(runner)


class TestPreActivationVerificationR4:
    """R4: Every pre-activation finding names what is missing and what the operator does."""

    def test_r4_catches_every_seeded_defect_with_missing_and_action(self, tmp_path: Path) -> None:
        step7 = _import_convert("_convert.step7")
        # Baseline healthy fixture -> passes with 0 findings
        fx = _make_station_and_slot_b_fixture(tmp_path / "ok")
        fx["fs_ops"].chown(fx["root"] / "var/lib/silvasonic", 450, 450)
        step7.run_step7(
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            bundle_path=fx["bundle_path"],
            keyring_path=fx["cert_path"],
            state_dir=fx["state_dir"],
            persistence_path=PERSISTENCE_TSV,
            slot_b_root_dir=fx["slot_b_root"],
            chown_fn=fx["fs_ops"].chown,
            owner_fn=fx["fs_ops"].get_owner,
            allow_unweighted_io=True,
            apply=True,
        )
        ok_findings = step7.verify_slot_b_ready(
            root=fx["root"],
            slot_b_root=fx["slot_b_root"],
            models=fx["models_spec"],
            owner_fn=fx["fs_ops"].get_owner,
        )
        assert ok_findings == []

        # Defect 1: release mismatch
        (fx["slot_b_root"] / "opt/silvasonic/current/release.env").write_text(
            "SILVASONIC_RELEASE_VERSION=0.15.0+22222222\n", encoding="utf-8"
        )
        f1 = step7.verify_slot_b_ready(
            root=fx["root"],
            slot_b_root=fx["slot_b_root"],
            models=fx["models_spec"],
            owner_fn=fx["fs_ops"].get_owner,
        )
        assert any(f.code == "release_mismatch" and f.missing and f.action for f in f1)
        (fx["slot_b_root"] / "opt/silvasonic/current/release.env").write_text(
            "SILVASONIC_RELEASE_VERSION=0.14.0+11111111\n", encoding="utf-8"
        )

        # Defect 2: schema head mismatch
        (fx["slot_b_root"] / "opt/silvasonic/current/manifest.json").write_text(
            json.dumps({"version": "0.14.0", "schema_head": 99}), encoding="utf-8"
        )
        f2 = step7.verify_slot_b_ready(
            root=fx["root"],
            slot_b_root=fx["slot_b_root"],
            models=fx["models_spec"],
            owner_fn=fx["fs_ops"].get_owner,
        )
        assert any(f.code == "schema_head_mismatch" and f.missing and f.action for f in f2)
        (fx["slot_b_root"] / "opt/silvasonic/current/manifest.json").write_text(
            json.dumps({"version": "0.14.0", "schema_head": 12}), encoding="utf-8"
        )

        # Defect 3: missing LoadCredential (encryption-key) and conditional fleet-token
        enc = fx["root"] / "etc/silvasonic/credentials/encryption-key"
        saved_enc = enc.read_bytes()
        enc.unlink()
        (fx["root"] / "etc/silvasonic/fleet.env").write_text("SILVASONIC_FLEET_URL=https://x\n")
        f3 = step7.verify_slot_b_ready(
            root=fx["root"],
            slot_b_root=fx["slot_b_root"],
            models=fx["models_spec"],
            owner_fn=fx["fs_ops"].get_owner,
        )
        cred_missing = [f for f in f3 if f.code == "credential_missing"]
        assert any("encryption-key" in f.missing and f.action for f in cred_missing)
        assert any("fleet-token" in f.missing and f.action for f in cred_missing)
        enc.write_bytes(saved_enc)
        os.chmod(enc, 0o600)
        (fx["root"] / "etc/silvasonic/fleet.env").unlink()

        # Defect 4: model hash mismatch
        mpath = fx["root"] / "var/lib/silvasonic/models/birdnet/model.onnx"
        saved_model = mpath.read_bytes()
        mpath.write_bytes(b"CORRUPT-MODEL")
        f4 = step7.verify_slot_b_ready(
            root=fx["root"],
            slot_b_root=fx["slot_b_root"],
            models=fx["models_spec"],
            owner_fn=fx["fs_ops"].get_owner,
        )
        assert any(f.code == "model_mismatch" and f.missing and f.action for f in f4)
        mpath.write_bytes(saved_model)

        # Defect 5: SSH host key mode 0644 (OpenSSH refuses!) and world-writable authorized_keys
        ed_key = fx["root"] / "host/ssh/ssh_host_ed25519_key"
        os.chmod(ed_key, 0o644)
        st_key = fx["root"] / "host/ssh/authorized_keys/station"
        os.chmod(st_key, 0o666)
        f5 = step7.verify_slot_b_ready(
            root=fx["root"],
            slot_b_root=fx["slot_b_root"],
            models=fx["models_spec"],
            owner_fn=fx["fs_ops"].get_owner,
        )
        assert any(f.code == "ssh_host_key_mode" and f.missing and f.action for f in f5)
        assert any(f.code == "ssh_login_key_mode" and f.missing and f.action for f in f5)

    @pytest.mark.parametrize("slice_idx", [0, 1, 2, 3, 4, 5, 6, 7])
    def test_r17_step7_forward_kill_sweep_converges(self, tmp_path: Path, slice_idx: int) -> None:
        """R17: Cutting off step 7 at EVERY forward write point and re-running converges."""
        common = _import_convert("_convert.common")
        step7 = _import_convert("_convert.step7")

        def _snap_tree(base: Path) -> dict[str, tuple[str, bytes | str]]:
            out: dict[str, tuple[str, bytes | str]] = {}
            for p in sorted(base.rglob("*")):
                rel = p.relative_to(base).as_posix()
                if p.is_symlink():
                    out[rel] = ("symlink", os.readlink(p))
                elif p.is_file():
                    out[rel] = ("file", p.read_bytes())
            return out

        fx0 = _make_station_and_slot_b_fixture(tmp_path / "disc")
        fx0["fs_ops"].chown(fx0["root"] / "var/lib/silvasonic", 450, 450)
        fwd_pts: list[str] = []
        step7.run_step7(
            root=fx0["root"],
            disk_path=fx0["disk_img"],
            boot_b_part_path=fx0["boot_b_dev"],
            root_b_part_path=fx0["root_b_dev"],
            bundle_path=fx0["bundle_path"],
            keyring_path=fx0["cert_path"],
            state_dir=fx0["state_dir"],
            persistence_path=PERSISTENCE_TSV,
            slot_b_root_dir=fx0["slot_b_root"],
            chown_fn=fx0["fs_ops"].chown,
            owner_fn=fx0["fs_ops"].get_owner,
            allow_unweighted_io=True,
            apply=True,
            hook=fwd_pts.append,
        )
        assert len(fwd_pts) >= 6
        ref_host = _snap_tree(fx0["root"] / "host")
        ref_slot = _snap_tree(fx0["slot_b_root"])

        shared = (fx0["disk_img"], fx0["bundle_path"], fx0["key_path"], fx0["cert_path"])
        for idx, pt in enumerate(fwd_pts):
            if idx % 8 != slice_idx:
                continue
            fx = _make_station_and_slot_b_fixture(tmp_path / f"fwd_{idx}", shared_readonly=shared)
            fx["fs_ops"].chown(fx["root"] / "var/lib/silvasonic", 450, 450)

            def _kill(target: str) -> Any:
                def _h(point: str) -> None:
                    if point == target:
                        raise common.SimulatedKillError(point)

                return _h

            with pytest.raises(common.SimulatedKillError):
                step7.run_step7(
                    root=fx["root"],
                    disk_path=fx["disk_img"],
                    boot_b_part_path=fx["boot_b_dev"],
                    root_b_part_path=fx["root_b_dev"],
                    bundle_path=fx["bundle_path"],
                    keyring_path=fx["cert_path"],
                    state_dir=fx["state_dir"],
                    persistence_path=PERSISTENCE_TSV,
                    slot_b_root_dir=fx["slot_b_root"],
                    chown_fn=fx["fs_ops"].chown,
                    owner_fn=fx["fs_ops"].get_owner,
                    allow_unweighted_io=True,
                    apply=True,
                    hook=_kill(pt),
                )
            res = step7.run_step7(
                root=fx["root"],
                disk_path=fx["disk_img"],
                boot_b_part_path=fx["boot_b_dev"],
                root_b_part_path=fx["root_b_dev"],
                bundle_path=fx["bundle_path"],
                keyring_path=fx["cert_path"],
                state_dir=fx["state_dir"],
                persistence_path=PERSISTENCE_TSV,
                slot_b_root_dir=fx["slot_b_root"],
                chown_fn=fx["fs_ops"].chown,
                owner_fn=fx["fs_ops"].get_owner,
                allow_unweighted_io=True,
                apply=True,
            )
            assert res["status"] == "proven", pt
            got_host = _snap_tree(fx["root"] / "host")
            got_slot = _snap_tree(fx["slot_b_root"])
            assert not any(".tmp." in k for k in got_host), pt
            assert not any(".tmp." in k for k in got_slot), pt
            assert got_host == ref_host, pt
            assert got_slot == ref_slot, pt

    def test_r17_step7_rollback_kill_sweep_converges(self, tmp_path: Path) -> None:
        """R17: Cutting off step7-rollback at EVERY write point and re-running converges."""
        common = _import_convert("_convert.common")
        step7 = _import_convert("_convert.step7")

        fx0 = _make_station_and_slot_b_fixture(tmp_path / "disc")
        fx0["fs_ops"].chown(fx0["root"] / "var/lib/silvasonic", 450, 450)
        step7.run_step7(
            root=fx0["root"],
            disk_path=fx0["disk_img"],
            boot_b_part_path=fx0["boot_b_dev"],
            root_b_part_path=fx0["root_b_dev"],
            bundle_path=fx0["bundle_path"],
            keyring_path=fx0["cert_path"],
            state_dir=fx0["state_dir"],
            persistence_path=PERSISTENCE_TSV,
            slot_b_root_dir=fx0["slot_b_root"],
            chown_fn=fx0["fs_ops"].chown,
            owner_fn=fx0["fs_ops"].get_owner,
            allow_unweighted_io=True,
            apply=True,
        )
        rb_pts: list[str] = []
        step7.run_step7_rollback(
            root=fx0["root"],
            disk_path=fx0["disk_img"],
            state_dir=fx0["state_dir"],
            apply=True,
            hook=rb_pts.append,
        )
        assert len(rb_pts) >= 4

        shared = (fx0["disk_img"], fx0["bundle_path"], fx0["key_path"], fx0["cert_path"])
        for idx, pt in enumerate(rb_pts):
            fx = _make_station_and_slot_b_fixture(tmp_path / f"rb_{idx}", shared_readonly=shared)
            fx["fs_ops"].chown(fx["root"] / "var/lib/silvasonic", 450, 450)
            step7.run_step7(
                root=fx["root"],
                disk_path=fx["disk_img"],
                boot_b_part_path=fx["boot_b_dev"],
                root_b_part_path=fx["root_b_dev"],
                bundle_path=fx["bundle_path"],
                keyring_path=fx["cert_path"],
                state_dir=fx["state_dir"],
                persistence_path=PERSISTENCE_TSV,
                slot_b_root_dir=fx["slot_b_root"],
                chown_fn=fx["fs_ops"].chown,
                owner_fn=fx["fs_ops"].get_owner,
                allow_unweighted_io=True,
                apply=True,
            )

            def _kill_rb(target: str) -> Any:
                def _h(point: str) -> None:
                    if point == target:
                        raise common.SimulatedKillError(point)

                return _h

            with pytest.raises(common.SimulatedKillError):
                step7.run_step7_rollback(
                    root=fx["root"],
                    disk_path=fx["disk_img"],
                    state_dir=fx["state_dir"],
                    apply=True,
                    hook=_kill_rb(pt),
                )
            res = step7.run_step7_rollback(
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                apply=True,
            )
            assert res["status"] == "rolled_back", pt
            assert not (fx["root"] / "silvasonic").exists(), pt
            assert not (fx["root"] / "identity").exists(), pt
            assert not (fx["root"] / "host").exists(), pt
            assert not (fx["root"] / "update").exists(), pt
            # Real directories in today's system MUST STILL EXIST!
            assert (fx["root"] / "var/lib/silvasonic/database/silvasonic.db").is_file()
            assert (fx["root"] / "etc/silvasonic/credentials/encryption-key").is_file()
