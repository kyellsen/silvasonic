"""Unit tests for the rootless A/B slot rehearsal module (ADR-0044 §5, AB3b).

Exercises the entire disk assembly, data partition seeding, VM slot image
patching, overlay creation, host-side fault injection, bundle signing/tampering,
Case 1 / Case 2 / R12 evaluators, and R9 worker calculation on small fabricated
ext4 and FAT32 images without root, Podman, or network access.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_vm import (
    CASE1_REQUIRED_ENABLED_UNITS,
    DEFAULT_MACHINE_ID,
    DEFAULT_SLOT_DISK_LAYOUT,
    FIXED_GIDS,
    FIXED_UIDS,
    GPT_TYPE_BASIC_DATA,
    GPT_TYPE_LINUX_FS,
    USB_MIC_UNIT,
    VM_SLOT_REHEARSAL_DIR_ENV,
    VM_SLOT_WORKERS_ENV,
    SlotDiskLayout,
    SlotImageMeta,
    VmError,
    assemble_ab_slot_disk,
    build_data_partition_image,
    compute_parallel_vm_workers,
    create_case_disk,
    detect_disk_format,
    diff_disk_sectors,
    ensure_ephemeral_signing_cert,
    ensure_ssh_keypair,
    evaluate_case1_guest_report,
    evaluate_case2_persistence,
    evaluate_recording_after_boot,
    find_prepared_slot_rehearsal,
    inject_root_files,
    make_tampered_slot_bundle,
    make_unsigned_slot_bundle,
    mutate_boot_cmdline,
    mutate_root_fstab_remove_bind,
    prepare_vm_slot_image,
    read_ext4_file,
    read_fat_file,
    read_partition_table,
    render_autoboot_txt,
    render_vm_reboot_wrapper,
    render_vm_slot_unit_dropin,
    resolve_boot_plan,
    validate_persistence_table_coverage,
    write_bootsel_autoboot,
)

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PERSISTENCE_TSV = _REPO_ROOT / "deploy" / "image" / "persistence.tsv"
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
_SLOT_LIB_DIR = _REPO_ROOT / "deploy" / "slot" / "usr" / "local" / "libexec"


def _make_small_boot_fat(path: Path, *, kernel_bytes: bytes = b"TEST_KERNEL") -> Path:
    """Build a small 2 MiB FAT12 boot.img matching deploy/image/boot/config.txt."""
    with path.open("wb") as fh:
        fh.truncate(2 * 1024 * 1024)
    subprocess.run(["mkfs.vfat", "-F", "12", "-n", "BOOT", str(path)], check=True)
    stage = path.parent / f".boot-src-{path.stem}"
    stage.mkdir(exist_ok=True)
    (stage / "config.txt").write_text(
        "[all]\n"
        "kernel=vmlinuz\n"
        "initramfs initrd.img followkernel\n"
        "kernel_watchdog_timeout=15\n"
        "[boot_partition=3]\n"
        "cmdline=cmdline-a.txt\n"
        "[boot_partition=4]\n"
        "cmdline=cmdline-b.txt\n",
        encoding="utf-8",
    )
    (stage / "vmlinuz").write_bytes(kernel_bytes)
    (stage / "initrd.img").write_bytes(b"TEST_INITRD")
    (stage / "cmdline-a.txt").write_text(
        "console=ttyS0,115200 root=PARTLABEL=root-a ro rootwait fsck.repair=yes "
        "panic=10 watchdog.open_timeout=120 cgroup_enable=memory silvasonic.slot=a\n",
        encoding="utf-8",
    )
    (stage / "cmdline-b.txt").write_text(
        "console=ttyS0,115200 root=PARTLABEL=root-b ro rootwait fsck.repair=yes "
        "panic=10 watchdog.open_timeout=120 cgroup_enable=memory silvasonic.slot=b\n",
        encoding="utf-8",
    )
    for item in sorted(stage.iterdir()):
        subprocess.run(["mcopy", "-i", str(path), str(item), "::/"], check=True)
    return path


def _make_small_root_ext4(path: Path, *, size_mib: int = 8) -> Path:
    """Build a small fabricated ext4 root.img with deploy/slot units and derived fstab."""
    stage = path.parent / f".root-src-{path.stem}"
    (stage / "etc" / "systemd" / "system" / "multi-user.target.wants").mkdir(parents=True)
    (stage / "etc" / "systemd" / "system" / "timers.target.wants").mkdir(parents=True)
    (stage / "etc" / "systemd" / "system" / "sysinit.target.wants").mkdir(parents=True)
    (stage / "etc" / "ssh" / "sshd_config.d").mkdir(parents=True)
    (stage / "usr" / "local" / "sbin").mkdir(parents=True)
    (stage / "var" / "lib" / "dbus").mkdir(parents=True)
    (stage / "etc" / "machine-id").write_bytes(b"")
    (stage / "etc" / "fstab").write_text(
        "PARTLABEL=data /data ext4 rw,noatime,nofail,x-systemd.before=local-fs.target 0 2\n"
        "/data/host/caddy /var/lib/caddy none bind,nofail,x-systemd.before=local-fs.target 0 0\n"
        "/data/host/home /home none bind,nofail,x-systemd.before=local-fs.target 0 0\n",
        encoding="utf-8",
    )

    # Copy real deploy/slot units and enablement symlinks so validate_slot_root_units can check it.
    slot_sys = _REPO_ROOT / "deploy" / "slot" / "etc" / "systemd" / "system"
    for f in slot_sys.glob("silvasonic-slot-*"):
        if f.is_file():
            (stage / "etc" / "systemd" / "system" / f.name).write_bytes(f.read_bytes())
    for wants in ("multi-user.target.wants", "timers.target.wants", "sysinit.target.wants"):
        src_w = slot_sys / wants
        if src_w.is_dir():
            for link in src_w.iterdir():
                dst = stage / "etc" / "systemd" / "system" / wants / link.name
                dst.symlink_to(link.readlink())

    subprocess.run(
        [
            "mke2fs",
            "-q",
            "-F",
            "-t",
            "ext4",
            "-E",
            "root_owner=0:0",
            "-L",
            "root",
            "-d",
            str(stage),
            str(path),
            f"{size_mib}M",
        ],
        check=True,
    )
    return path


def _stat_ext4_inode(ext4_img: Path, guest_path: str) -> dict[str, int]:
    """Read numeric uid, gid, and octal mode of ``guest_path`` via ``debugfs -R stat``."""
    out = subprocess.run(
        ["debugfs", "-R", f"stat {guest_path}", str(ext4_img)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    info: dict[str, int] = {}
    for line in out.splitlines():
        if "Mode:" in line:
            mode_str = line.split("Mode:", 1)[1].strip().split()[0]
            info["mode"] = int(mode_str, 8)
        if "User:" in line and "Group:" in line:
            parts = line.split()
            info["uid"] = int(parts[parts.index("User:") + 1])
            info["gid"] = int(parts[parts.index("Group:") + 1])
    return info


def _meta_for(boot_img: Path, root_img: Path, *, release: str, schema_head: int) -> SlotImageMeta:
    return SlotImageMeta(
        boot_img=boot_img,
        root_img=root_img,
        release=release,
        platform="vm-amd64",
        schema_head=schema_head,
        built_at="2026-12-23T12:00:00Z",
        boot_size_bytes=boot_img.stat().st_size,
        boot_sha256=hashlib.sha256(boot_img.read_bytes()).hexdigest(),
        root_size_bytes=root_img.stat().st_size,
        root_sha256=hashlib.sha256(root_img.read_bytes()).hexdigest(),
    )


class TestLayoutAccountsAndSigning:
    """R1, R2, R9: §5.2 layout, fixed accounts parity, ephemeral cert, parallel workers."""

    def test_default_layout_matches_adr_0044_section_5_2(self) -> None:
        parts = DEFAULT_SLOT_DISK_LAYOUT.partitions()
        assert [(idx, lbl, sz, tguid) for idx, lbl, sz, tguid in parts] == [
            (1, "bootsel", 512, GPT_TYPE_BASIC_DATA),
            (2, "data", 3072, GPT_TYPE_BASIC_DATA),
            (3, "boot-a", 512, GPT_TYPE_BASIC_DATA),
            (4, "boot-b", 512, GPT_TYPE_BASIC_DATA),
            (5, "root-a", 12288, GPT_TYPE_LINUX_FS),
            (6, "root-b", 12288, GPT_TYPE_LINUX_FS),
        ]

    def test_fixed_accounts_match_build_image_single_source(self) -> None:
        if str(_SCRIPTS_DIR) not in sys.path:
            sys.path.insert(0, str(_SCRIPTS_DIR))
        import build_image

        assert FIXED_UIDS == build_image.FIXED_UIDS
        assert FIXED_GIDS == build_image.FIXED_GIDS

    def test_ephemeral_signing_cert_generated_at_runtime_and_never_committed(
        self, tmp_path: Path
    ) -> None:
        # The one committed certificate is the stations' trust anchor (ADR-0044 §5, decision on the
        # first signing key); a test certificate beside it or in its place is never committed.
        committed_pems = list((_REPO_ROOT / "deploy" / "image" / "keyring").glob("*.pem"))
        assert [p.name for p in committed_pems] == ["slot-keyring.pem"]
        subject = subprocess.run(
            ["openssl", "x509", "-in", str(committed_pems[0]), "-noout", "-subject"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "Silvasonic slot signing" in subject

        pair1 = ensure_ephemeral_signing_cert(tmp_path / "keys")
        assert pair1.key_path.is_file()
        assert pair1.cert_path.is_file()
        assert (pair1.key_path.stat().st_mode & 0o777) == 0o600
        assert "BEGIN CERTIFICATE" in pair1.cert_path.read_text(encoding="utf-8")

        # Second call reuses existing ephemeral cert.
        pair2 = ensure_ephemeral_signing_cert(tmp_path / "keys")
        assert pair2.cert_sha256 == pair1.cert_sha256

    def test_parallel_worker_calculation_bounds_by_ram_and_four_guests(self) -> None:
        gib = 1024 * 1024 * 1024
        assert compute_parallel_vm_workers(available_ram_bytes=4 * gib, env={}) == 1
        assert compute_parallel_vm_workers(available_ram_bytes=8 * gib, env={}) == 3
        assert compute_parallel_vm_workers(available_ram_bytes=12 * gib, env={}) == 4
        assert compute_parallel_vm_workers(available_ram_bytes=64 * gib, env={}) == 4
        assert (
            compute_parallel_vm_workers(
                available_ram_bytes=64 * gib, env={VM_SLOT_WORKERS_ENV: "2"}
            )
            == 2
        )
        assert (
            compute_parallel_vm_workers(
                available_ram_bytes=64 * gib, env={VM_SLOT_WORKERS_ENV: "9"}
            )
            == 4
        )


class TestRootlessDataImageAndDiskAssembly:
    """R1, R2, R12: rootless data.img, debugfs VM root prep, 6-partition GPT disk & overlays."""

    def test_build_data_partition_sets_exact_numeric_ownership_without_root(
        self, tmp_path: Path
    ) -> None:
        _priv, pub = ensure_ssh_keypair(tmp_path / "ssh")
        boot_a = _make_small_boot_fat(tmp_path / "boot-a.img")
        root_a = _make_small_root_ext4(tmp_path / "root-a.img")
        meta_a = _meta_for(boot_a, root_a, release="0.9.5+11111111", schema_head=9)

        data_img = build_data_partition_image(
            tmp_path / "data.img",
            size_mib=16,
            persistence_path=_PERSISTENCE_TSV,
            ssh_login_pub=pub,
            host_keys_dir=tmp_path / "host-keys",
            slot_a_meta=meta_a,
            machine_id=DEFAULT_MACHINE_ID,
            hostname="silvasonic-test",
            wifi_country="DE",
        )
        assert data_img.is_file()

        assert _stat_ext4_inode(data_img, "/silvasonic") == {"uid": 450, "gid": 450, "mode": 0o755}
        assert _stat_ext4_inode(data_img, "/host/caddy") == {"uid": 451, "gid": 451, "mode": 0o750}
        assert _stat_ext4_inode(data_img, "/host/timesync") == {
            "uid": 452,
            "gid": 452,
            "mode": 0o755,
        }
        assert _stat_ext4_inode(data_img, "/host/journal") == {
            "uid": 0,
            "gid": 453,
            "mode": 0o2755,
        }
        assert _stat_ext4_inode(data_img, "/host/home/station") == {
            "uid": 1000,
            "gid": 1000,
            "mode": 0o750,
        }
        assert _stat_ext4_inode(data_img, "/identity/gateway.env") == {
            "uid": 0,
            "gid": 0,
            "mode": 0o600,
        }
        assert _stat_ext4_inode(data_img, "/identity/credentials/encryption-key") == {
            "uid": 0,
            "gid": 0,
            "mode": 0o600,
        }
        assert _stat_ext4_inode(data_img, "/host/ssh/ssh_host_ed25519_key") == {
            "uid": 0,
            "gid": 0,
            "mode": 0o600,
        }
        assert _stat_ext4_inode(data_img, "/host/ssh/authorized_keys/root") == {
            "uid": 0,
            "gid": 0,
            "mode": 0o644,
        }
        assert _stat_ext4_inode(data_img, "/host/machine-id") == {
            "uid": 0,
            "gid": 0,
            "mode": 0o444,
        }
        assert _stat_ext4_inode(data_img, "/update/state.json") == {
            "uid": 0,
            "gid": 0,
            "mode": 0o600,
        }

        # Verify state.json holds Slot A confirmed with boot/root hashes.
        dumped_state = tmp_path / "state.json"
        subprocess.run(
            ["debugfs", "-R", f"dump /update/state.json {dumped_state}", str(data_img)],
            check=True,
            capture_output=True,
        )
        state = json.loads(dumped_state.read_text(encoding="utf-8"))
        assert state["confirmed_slot"] == "a"
        assert state["slots"]["a"]["status"] == "confirmed"
        assert state["slots"]["a"]["confirmed_once"] is True
        assert state["slots"]["a"]["boot_sha256"] == meta_a.boot_sha256
        assert state["slots"]["a"]["boot_size_bytes"] == meta_a.boot_size_bytes

    def test_prepare_vm_slot_image_installs_channel_dropins_mic_and_machine_id(
        self, tmp_path: Path
    ) -> None:
        # Wrapper script syntax check.
        sh_chk = subprocess.run(
            ["sh", "-n"],
            input=render_vm_reboot_wrapper(),
            text=True,
            capture_output=True,
            check=False,
        )
        assert sh_chk.returncode == 0, sh_chk.stderr

        # Confirm drop-in contains DT override + ExecCondition on amd64.
        conf_amd64 = render_vm_slot_unit_dropin(
            arch="amd64", platform="vm-amd64", is_confirm_unit=True
        )
        assert "SILVASONIC_SLOT_DT_ROOT=/run/silvasonic-dt" in conf_amd64
        assert "SILVASONIC_SLOT_PLATFORM=vm-amd64" in conf_amd64
        assert "chosen/bootloader/tryboot" in conf_amd64

        raw_root = _make_small_root_ext4(tmp_path / "raw-root.img")
        vm_a = prepare_vm_slot_image(
            raw_root,
            tmp_path / "vm-a-root.img",
            arch="amd64",
            platform="vm-amd64",
            machine_id=DEFAULT_MACHINE_ID,
        )
        vm_b = prepare_vm_slot_image(
            raw_root,
            tmp_path / "vm-b-root.img",
            arch="amd64",
            platform="vm-amd64",
            machine_id=None,
        )

        # Verify files & modes inside vm-a-root.img.
        assert _stat_ext4_inode(vm_a, "/usr/local/sbin/reboot")["mode"] == 0o755
        assert (
            _stat_ext4_inode(vm_a, "/usr/local/lib/silvasonic-vm/vm_boot_channel.py")["mode"]
            == 0o755
        )
        assert _stat_ext4_inode(vm_a, f"/etc/systemd/system/{USB_MIC_UNIT}")["mode"] == 0o644
        assert _stat_ext4_inode(vm_a, "/etc/machine-id")["mode"] == 0o444

        # Slot A has seeded machine-id; Slot B (for bundles) keeps empty machine-id.
        mid_a = tmp_path / "mid-a"
        mid_b = tmp_path / "mid-b"
        subprocess.run(
            ["debugfs", "-R", f"dump /etc/machine-id {mid_a}", str(vm_a)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["debugfs", "-R", f"dump /etc/machine-id {mid_b}", str(vm_b)],
            check=True,
            capture_output=True,
        )
        assert mid_a.read_text(encoding="ascii").strip() == DEFAULT_MACHINE_ID
        assert mid_b.read_bytes() == b""

        # Extract the VM-patched systemd directory and verify validate_slot_root_units passes!
        if str(_SLOT_LIB_DIR) not in sys.path:
            sys.path.insert(0, str(_SLOT_LIB_DIR))
        from silvasonic_slot.units import validate_slot_root_units

        extracted_root = tmp_path / "extracted-slot-b"
        systemd_parent = extracted_root / "etc" / "systemd"
        systemd_parent.mkdir(parents=True)
        subprocess.run(
            [
                "debugfs",
                "-R",
                f"rdump /etc/systemd/system {systemd_parent}",
                str(vm_b),
            ],
            check=True,
            capture_output=True,
        )
        assert validate_slot_root_units(extracted_root) == []

    def test_assemble_six_partition_disk_overlays_and_host_fault_injection(
        self, tmp_path: Path
    ) -> None:
        compact = SlotDiskLayout(bootsel_mib=4, data_mib=16, boot_mib=4, root_mib=12)
        _priv, pub = ensure_ssh_keypair(tmp_path / "ssh")
        boot_a = _make_small_boot_fat(tmp_path / "boot-a.img", kernel_bytes=b"KERNEL_A")
        boot_b = _make_small_boot_fat(tmp_path / "boot-b.img", kernel_bytes=b"KERNEL_B")
        raw_root = _make_small_root_ext4(tmp_path / "raw-root.img")
        root_a = prepare_vm_slot_image(
            raw_root,
            tmp_path / "root-a.img",
            arch="amd64",
            platform="vm-amd64",
            machine_id=DEFAULT_MACHINE_ID,
        )
        root_b = prepare_vm_slot_image(
            raw_root,
            tmp_path / "root-b.img",
            arch="amd64",
            platform="vm-amd64",
            machine_id=DEFAULT_MACHINE_ID,
        )
        meta_a = _meta_for(boot_a, root_a, release="0.9.5+11111111", schema_head=9)
        data_img = build_data_partition_image(
            tmp_path / "data.img",
            size_mib=compact.data_mib,
            persistence_path=_PERSISTENCE_TSV,
            ssh_login_pub=pub,
            host_keys_dir=tmp_path / "host-keys",
            slot_a_meta=meta_a,
        )

        base_disk = assemble_ab_slot_disk(
            tmp_path / "base.raw",
            boot_a_img=boot_a,
            root_a_img=root_a,
            data_img=data_img,
            boot_b_img=boot_b,
            root_b_img=root_b,
            layout=compact,
        )
        table = read_partition_table(base_disk)
        assert table.scheme == "gpt"
        assert [p.label for p in table.partitions] == [
            "bootsel",
            "data",
            "boot-a",
            "boot-b",
            "root-a",
            "root-b",
        ]
        assert read_fat_file(base_disk, "bootsel", "autoboot.txt") == render_autoboot_txt(3, 4)

        # QCOW2 overlay starts cleanly and resolves both plain (A) and tryboot (B).
        qcow_case = create_case_disk(base_disk, tmp_path / "case.qcow2", writable_raw=False)
        assert detect_disk_format(qcow_case) == "qcow2"
        plan_a = resolve_boot_plan(qcow_case, tryboot=False)
        plan_b = resolve_boot_plan(qcow_case, tryboot=True)
        assert (plan_a.partition_index, plan_a.kernel_bytes) == (3, b"KERNEL_A")
        assert (plan_b.partition_index, plan_b.kernel_bytes) == (4, b"KERNEL_B")

        # Raw CoW/sparse copy supports rootless host-side fault injection + sector diff.
        raw_case = create_case_disk(base_disk, tmp_path / "case.raw", writable_raw=True)
        assert detect_disk_format(raw_case) == "raw"

        # 1. Inject a file + remove a bind line in root-a.
        inject_root_files(
            raw_case,
            "root-a",
            files={"/var/lib/silvasonic-install/leaked.json": b"{}\n"},
        )
        assert (
            read_ext4_file(raw_case, "root-a", "/var/lib/silvasonic-install/leaked.json") == b"{}\n"
        )
        mutate_root_fstab_remove_bind(raw_case, "root-a", "/var/lib/caddy")
        fstab_after = read_ext4_file(raw_case, "root-a", "/etc/fstab").decode("utf-8")
        assert "/var/lib/caddy" not in fstab_after
        assert "/home" in fstab_after

        # 2. Mutate cmdline-a.txt (Case 1 cgroup_disable=memory control).
        mutate_boot_cmdline(
            raw_case, "boot-a", "cmdline-a.txt", append_tokens=("cgroup_disable=memory",)
        )
        assert "cgroup_disable=memory" in resolve_boot_plan(raw_case, tryboot=False).cmdline

        # 3. Corrupt / delete autoboot.txt -> partition walk with preference 4 lands on B!
        write_bootsel_autoboot(raw_case, b"garbage-bytes")
        walk_b = resolve_boot_plan(raw_case, tryboot=False, walk_preferred_partition=4)
        assert (walk_b.partition_index, walk_b.selection_source) == (4, "partition_walk")

        write_bootsel_autoboot(raw_case, None)
        walk_missing = resolve_boot_plan(raw_case, tryboot=False, walk_preferred_partition=4)
        assert (walk_missing.partition_index, walk_missing.selection_source) == (
            4,
            "partition_walk",
        )

        # Sector diff detects mutations in bootsel, boot-a, root-a while boot-b/root-b stay clean.
        diff = diff_disk_sectors(base_disk, raw_case)
        grouped = diff.sectors_by_partition()
        assert {"bootsel", "boot-a", "root-a"}.issubset(grouped.keys())
        assert "boot-b" not in grouped
        assert "root-b" not in grouped


class TestNegativeBundlesAndEvaluators:
    """R3, R4, R6, R12: Case 7 negative bundles and pure evaluators with every control failing."""

    def test_case7_unsigned_foreign_and_tampered_bundles_refused_and_control_accepts(
        self, tmp_path: Path
    ) -> None:
        if str(_SCRIPTS_DIR) not in sys.path:
            sys.path.insert(0, str(_SCRIPTS_DIR))
        if str(_SLOT_LIB_DIR) not in sys.path:
            sys.path.insert(0, str(_SLOT_LIB_DIR))
        import build_slot_bundle
        from silvasonic_slot.bundle import (
            BundleVerificationError,
            verify_and_read_bundle,
            verify_bundle_images,
        )

        trusted = ensure_ephemeral_signing_cert(tmp_path / "trusted")
        foreign = ensure_ephemeral_signing_cert(tmp_path / "foreign", common_name="Foreign")
        boot_img = tmp_path / "boot.img"
        root_img = tmp_path / "root.img"
        boot_img.write_bytes(b"BOOT_IMAGE_BYTES" * 1024)
        root_img.write_bytes(b"ROOT_IMAGE_BYTES" * 1024)

        good = tmp_path / "good.slot"
        build_slot_bundle.build_slot_bundle(
            boot_image=boot_img,
            root_image=root_img,
            release="0.9.5+22222222",
            platform="vm-amd64",
            schema_head=9,
            key_path=trusted.key_path,
            cert_path=trusted.cert_path,
            output_path=good,
        )
        unsigned = make_unsigned_slot_bundle(good, tmp_path / "unsigned.slot")
        tampered = make_tampered_slot_bundle(
            good, tmp_path / "tampered.slot", target_member="root.img.zst"
        )
        foreign_bundle = tmp_path / "foreign.slot"
        build_slot_bundle.build_slot_bundle(
            boot_image=boot_img,
            root_image=root_img,
            release="0.9.5+22222222",
            platform="vm-amd64",
            schema_head=9,
            key_path=foreign.key_path,
            cert_path=foreign.cert_path,
            output_path=foreign_bundle,
        )

        # Valid bundle passes signature + image verification.
        manifest = verify_and_read_bundle(good, keyring_path=trusted.cert_path)
        verify_bundle_images(good, manifest)

        # 1. Unsigned refused.
        with pytest.raises(BundleVerificationError) as e_unsigned:
            verify_and_read_bundle(unsigned, keyring_path=trusted.cert_path)
        assert e_unsigned.value.code == "signature_missing"

        # 2. Foreign signature refused against trusted keyring.
        with pytest.raises(BundleVerificationError) as e_foreign:
            verify_and_read_bundle(foreign_bundle, keyring_path=trusted.cert_path)
        assert e_foreign.value.code in ("certificate_untrusted", "signature_invalid")

        # 3. Tampered image passes manifest signature but fails image SHA-256 verification.
        m_tamp = verify_and_read_bundle(tampered, keyring_path=trusted.cert_path)
        with pytest.raises(BundleVerificationError) as e_tamp:
            verify_bundle_images(tampered, m_tamp)
        assert e_tamp.value.code == "image_hash_mismatch"

        # Control: verifying foreign bundle with the foreign keyring succeeds.
        m_ctrl = verify_and_read_bundle(foreign_bundle, keyring_path=foreign.cert_path)
        verify_bundle_images(foreign_bundle, m_ctrl)

    def test_case1_evaluator_passes_clean_and_catches_all_four_controls(self) -> None:
        clean: dict[str, Any] = {
            "root_mount_options": "ro,noatime",
            "failed_units": [],
            "readonly_fs_journal_lines": [],
            "cgroup_controllers": "cpuset cpu io memory hugetlb pids",
            "accept_resources_ok": True,
            "accounts": {
                name: {"uid": uid, "gid": FIXED_GIDS[name]} for name, uid in FIXED_UIDS.items()
            },
            "groups": dict(FIXED_GIDS),
            "installer_records_exist": [],
            "underlying_mountpoints": {
                "/etc/silvasonic": [],
                "/var/lib/silvasonic": [],
            },
            "enabled_links": dict.fromkeys(CASE1_REQUIRED_ENABLED_UNITS, True),
        }
        assert evaluate_case1_guest_report(clean) == []

        # Control 1: unit writes into /etc -> Read-only file system journal line + failed unit.
        c1 = {
            **clean,
            "failed_units": ["ro-probe.service"],
            "readonly_fs_journal_lines": ["cannot create /etc/ro-probe: Read-only file system"],
        }
        f1 = evaluate_case1_guest_report(c1)
        assert any("Read-only file system" in m for m in f1)
        assert any("failed systemd units" in m for m in f1)

        # Control 2: cleanup skipped -> installer records + leaked secret under /etc/silvasonic.
        c2 = {
            **clean,
            "installer_records_exist": ["/var/lib/silvasonic-install"],
            "underlying_mountpoints": {
                "/etc/silvasonic": ["credentials"],
                "/var/lib/silvasonic": [],
            },
        }
        f2 = evaluate_case1_guest_report(c2)
        assert any("installer records" in m for m in f2)
        assert any("/etc/silvasonic" in m for m in f2)

        # Control 3: cgroup_disable=memory -> memory controller missing + resource check fails.
        c3 = {
            **clean,
            "cgroup_controllers": "cpuset cpu io pids",
            "accept_resources_ok": False,
            "accept_resources_detail": "memory controller disabled",
        }
        f3 = evaluate_case1_guest_report(c3)
        assert any("memory controller" in m for m in f3)
        assert any("accept_station.py resource check" in m for m in f3)

        # Control 4: unit exits with error -> failed_units non-empty.
        c4 = {**clean, "failed_units": ["failing-probe.service"]}
        assert any("failing-probe.service" in m for m in evaluate_case1_guest_report(c4))

    def test_case2_persistence_table_coverage_fails_on_unknown_row_and_missing_bind(
        self, tmp_path: Path
    ) -> None:
        # Real persistence.tsv has full coverage (17 non-image/non-absent rows).
        active = validate_persistence_table_coverage(_PERSISTENCE_TSV)
        assert len(active) == 17

        # Seeded unknown row in persistence.tsv MUST fail loudly!
        mutated_tsv = tmp_path / "persistence.tsv"
        mutated_tsv.write_text(
            _PERSISTENCE_TSV.read_text(encoding="utf-8")
            + "Mystery state\tbind\thost/mystery\t/var/lib/mystery\troot\troot\t0755\t\tUnknown\n",
            encoding="utf-8",
        )
        with pytest.raises(VmError, match="does not know how to verify"):
            validate_persistence_table_coverage(mutated_tsv)

        # Complete Slot A & Slot B observations pass.
        obs_a: dict[str, Any] = {
            "station_id": "11111111-2222-3333-4444-555555555555",
            "data_root_marker": "data-ok",
            "update_marker": "upd-ok",
            "wifi_profile": "case2-wifi.nmconnection",
            "nm_state_marker": "nm-ok",
            "rfkill_marker": "rf-ok",
            "wifi_country": "DE",
            "wifi_country_effective": "DE",
            "ssh_served_host_keys": {"ssh-ed25519": "ssh-ed25519 AAAA123"},
            "home_marker": "home-ok",
            "hostname": "silvasonic-case2",
            "timezone_file": "Europe/Berlin",
            "machine_id": DEFAULT_MACHINE_ID,
            "boot_id": "boot-id-slot-a",
            "timesync_marker": "ts-ok",
            "caddy_marker": "caddy-ok",
            "identity_marker": "id-ok",
        }
        obs_b: dict[str, Any] = {
            **obs_a,
            "wifi_country_unit_ok": True,
            "ssh_pinned_login_ok": True,
            "station_ssh_login_ok": True,
            "station_sudo_ok": True,
            "old_station_key_refused": True,
            "journal_boot_ids": ["boot-id-slot-a", "boot-id-slot-b"],
            "journal_marker_found": True,
            "swap_has_file_in_slot": False,
        }
        assert evaluate_case2_persistence(obs_a, obs_b, persistence_path=_PERSISTENCE_TSV) == []

        # Control: one bind line taken out (e.g. /var/lib/caddy) -> fails loudly!
        broken_b = {**obs_b, "caddy_marker": None}
        findings = evaluate_case2_persistence(obs_a, broken_b, persistence_path=_PERSISTENCE_TSV)
        assert any("/var/lib/caddy" in m for m in findings)

    def test_r12_recording_after_boot_evaluator_and_missing_rehearsal_fails_loudly(
        self, tmp_path: Path
    ) -> None:
        good = {
            "boot_wall_s": 1000.0,
            "boot_id": "boot-1",
            "mic_unit": USB_MIC_UNIT,
            "mic_unit_active": True,
            "recorder_unit_active": True,
            "segments": [{"path": "/x/seg.flac", "mtime": 1025.0, "size": 4096, "flac_ok": True}],
        }
        assert evaluate_recording_after_boot(good) == []

        # Segment older than boot_wall_s is rejected.
        stale = {
            **good,
            "segments": [{"path": "/x/old.flac", "mtime": 999.0, "size": 4096, "flac_ok": True}],
        }
        assert evaluate_recording_after_boot(stale)

        # Unit named silvasonic-* is rejected.
        bad_name = {**good, "mic_unit": "silvasonic-vm-mic.service"}
        assert any("silvasonic-" in m for m in evaluate_recording_after_boot(bad_name))

        # find_prepared_slot_rehearsal fails loudly without building anything.
        with pytest.raises(VmError, match="just build-vm-slots"):
            find_prepared_slot_rehearsal(
                tmp_path, arch="amd64", env={VM_SLOT_REHEARSAL_DIR_ENV: str(tmp_path / "missing")}
            )

    def test_l4_content_key_changes_when_audio_or_vm_assets_change(self, tmp_path: Path) -> None:
        """L4: cached slot images include audio.py and VM guest assets; edits must bust the key."""
        from silvasonic.test_utils.station_vm.slot_rehearsal import compute_slot_rehearsal_key

        vm_pkg = (
            tmp_path
            / "packages"
            / "test-utils"
            / "src"
            / "silvasonic"
            / "test_utils"
            / "station_vm"
        )
        assets = vm_pkg / "assets"
        assets.mkdir(parents=True)
        tracked = [
            vm_pkg / "audio.py",
            assets / "vm_boot_channel.py",
            assets / "vm_usb_mic.py",
            assets / "vm_audio_verify.py",
        ]
        for idx, path in enumerate(tracked):
            path.write_text(f"# initial {idx}\n", encoding="utf-8")

        base_key = compute_slot_rehearsal_key(
            tmp_path, arch="amd64", bundle_key="b" * 16, cert_sha256="c" * 64
        )
        for path in tracked:
            original = path.read_text(encoding="utf-8")
            path.write_text(original + "# changed\n", encoding="utf-8")
            changed_key = compute_slot_rehearsal_key(
                tmp_path, arch="amd64", bundle_key="b" * 16, cert_sha256="c" * 64
            )
            assert changed_key != base_key, f"editing {path.name} did not change rehearsal key"
            path.write_text(original, encoding="utf-8")

    def test_m2_l3_case2_host_keys_wifi_regdom_machine_id_and_sshd_policy(self) -> None:
        """M2 & L3: served host keys, iw reg get domain, non-default machine-id, 50-silvasonic."""
        from silvasonic.test_utils.station_vm.slot_rehearsal import (
            evaluate_sshd_effective_policy,
            parse_iw_reg_country,
            render_vm_sshd_dropin,
        )

        # L3: 10-vm.conf must NOT shadow AuthorizedKeysFile or HostKey from 50-silvasonic.conf.
        vm_ssh_conf = render_vm_sshd_dropin()
        assert "AuthorizedKeysFile" not in vm_ssh_conf
        assert "HostKey" not in vm_ssh_conf

        # L3: effective sshd -T check catches missing image HostKey or AuthorizedKeysFile.
        good_sshd_t = (
            "hostkey /data/host/ssh/ssh_host_ed25519_key\n"
            "hostkey /data/host/ssh/ssh_host_ecdsa_key\n"
            "hostkey /data/host/ssh/ssh_host_rsa_key\n"
            "authorizedkeysfile /data/host/ssh/authorized_keys/%u\n"
        )
        assert evaluate_sshd_effective_policy(good_sshd_t) == []
        bad_sshd_t = (
            "hostkey /etc/ssh/ssh_host_ed25519_key\nauthorizedkeysfile .ssh/authorized_keys\n"
        )
        sshd_findings = evaluate_sshd_effective_policy(bad_sshd_t)
        assert any("HostKey" in f for f in sshd_findings)
        assert any("AuthorizedKeysFile" in f for f in sshd_findings)

        # M2: iw reg get parser extracts global regulatory domain.
        assert parse_iw_reg_country("global\ncountry DE: DFS-ETSI\n\t(2400 - 2483 @ 40)\n") == "DE"
        assert parse_iw_reg_country("global\ncountry 00: DFS-UNSET\n") == "00"
        assert parse_iw_reg_country("no regdom here\n") is None

        non_default_mid = "fedcba9876543210fedcba9876543210"
        default_keys = {"ssh-ed25519": "ssh-ed25519 AAAADEFAULT"}
        slot_a_keys = {"ssh-ed25519": "ssh-ed25519 AAAACASE2NEW"}
        obs_a: dict[str, Any] = {
            "station_id": "11111111-2222-3333-4444-555555555555",
            "data_root_marker": "data-ok",
            "update_marker": "upd-ok",
            "wifi_profile": "case2-wifi.nmconnection",
            "nm_state_marker": "nm-ok",
            "rfkill_marker": "rf-ok",
            "wifi_country": "DE",
            "wifi_country_default": "00",
            "wifi_country_effective": "DE",
            "ssh_default_host_keys": default_keys,
            "ssh_served_host_keys": slot_a_keys,
            "home_marker": "home-ok",
            "hostname": "silvasonic-case2",
            "timezone_file": "Europe/Berlin",
            "default_machine_id": DEFAULT_MACHINE_ID,
            "machine_id": non_default_mid,
            "boot_id": "boot-id-slot-a",
            "timesync_marker": "ts-ok",
            "caddy_marker": "caddy-ok",
            "identity_marker": "id-ok",
        }
        obs_b: dict[str, Any] = {
            **obs_a,
            "wifi_country_unit_ok": True,
            "ssh_pinned_login_ok": True,
            "station_ssh_login_ok": True,
            "station_sudo_ok": True,
            "old_station_key_refused": True,
            "journal_boot_ids": ["boot-id-slot-a", "boot-id-slot-b"],
            "journal_marker_found": True,
            "swap_has_file_in_slot": False,
        }
        assert evaluate_case2_persistence(obs_a, obs_b, persistence_path=_PERSISTENCE_TSV) == []

        # M2: Slot B serves freshly generated /etc/ssh keys -> MUST fail even if /data matches.
        b_wrong_key = {**obs_b, "ssh_served_host_keys": {"ssh-ed25519": "ssh-ed25519 AAAAFRESH"}}
        assert any(
            "host key" in m.lower()
            for m in evaluate_case2_persistence(
                obs_a, b_wrong_key, persistence_path=_PERSISTENCE_TSV
            )
        )

        # M2: Slot A reused default prep host keys without changing them -> MUST fail.
        a_default_key = {**obs_a, "ssh_served_host_keys": default_keys}
        b_default_key = {**obs_b, "ssh_served_host_keys": default_keys}
        assert any(
            "default" in m.lower()
            for m in evaluate_case2_persistence(
                a_default_key, b_default_key, persistence_path=_PERSISTENCE_TSV
            )
        )

        # M2: pinned SSH login failed in Slot B -> MUST fail.
        b_unpinned = {**obs_b, "ssh_pinned_login_ok": False}
        assert any(
            "pinned" in m.lower()
            for m in evaluate_case2_persistence(
                obs_a, b_unpinned, persistence_path=_PERSISTENCE_TSV
            )
        )

        # M2: iw reg get in Slot B still shows 00 while /data/host/wifi-country has DE -> MUST fail.
        b_wrong_reg = {**obs_b, "wifi_country_effective": "00"}
        assert any(
            "regulatory domain" in m.lower()
            for m in evaluate_case2_persistence(
                obs_a, b_wrong_reg, persistence_path=_PERSISTENCE_TSV
            )
        )

        # M2: machine-id was not changed from default -> MUST fail.
        a_def_mid = {**obs_a, "machine_id": DEFAULT_MACHINE_ID}
        b_def_mid = {**obs_b, "machine_id": DEFAULT_MACHINE_ID}
        assert any(
            "machine-id" in m.lower() and "default" in m.lower()
            for m in evaluate_case2_persistence(
                a_def_mid, b_def_mid, persistence_path=_PERSISTENCE_TSV
            )
        )

    def test_l2_sqlite_snapshot_catches_wal_only_mutation(self, tmp_path: Path) -> None:
        """L2: snapshot_sqlite_files captures .db, -wal, and -shm so WAL-only writes fail."""
        from silvasonic.test_utils.station_vm.slot_rehearsal import snapshot_sqlite_files

        compact = SlotDiskLayout(bootsel_mib=4, data_mib=16, boot_mib=4, root_mib=12)
        _priv, pub = ensure_ssh_keypair(tmp_path / "ssh")
        boot_a = _make_small_boot_fat(tmp_path / "boot-a.img", kernel_bytes=b"K")
        root_a = _make_small_root_ext4(tmp_path / "root-a.img")
        data_img = build_data_partition_image(
            tmp_path / "data.img",
            size_mib=compact.data_mib,
            persistence_path=_PERSISTENCE_TSV,
            ssh_login_pub=pub,
            host_keys_dir=tmp_path / "host-keys",
            slot_a_meta=_meta_for(boot_a, root_a, release="0.9.5+11111111", schema_head=9),
        )
        disk = assemble_ab_slot_disk(
            tmp_path / "disk.raw",
            boot_a_img=boot_a,
            root_a_img=root_a,
            data_img=data_img,
            layout=compact,
        )
        inject_root_files(
            disk,
            "data",
            files={"/silvasonic/database/silvasonic.db": b"MAIN_DB_BYTES"},
        )
        snap_before = snapshot_sqlite_files(disk)
        assert snap_before["silvasonic.db"] == b"MAIN_DB_BYTES"
        assert snap_before["silvasonic.db-wal"] is None
        assert "silvasonic.db-shm" not in snap_before

        # A WAL-only write leaves silvasonic.db identical but MUST change the snapshot.
        inject_root_files(
            disk,
            "data",
            files={"/silvasonic/database/silvasonic.db-wal": b"WAL_DELTA_BYTES"},
        )
        snap_after = snapshot_sqlite_files(disk)
        assert snap_after["silvasonic.db"] == snap_before["silvasonic.db"]
        assert snap_after != snap_before
        assert snap_after["silvasonic.db-wal"] == b"WAL_DELTA_BYTES"

    def test_l6_case3_pruning_evaluator_rejects_seeded_survivor(self) -> None:
        """L6: Case 3 pruning must fail if the newest seeded set-aside survives."""
        from silvasonic.test_utils.station_vm.slot_rehearsal import (
            evaluate_case3_pruned_set_asides,
        )

        seeded = ("20260101T000001Z", "20260101T000002Z", "20260101T000003Z")
        # Zero survivors or one strictly newer migration survivor -> pass.
        assert evaluate_case3_pruned_set_asides([], seeded_timestamps=seeded) == []
        assert (
            evaluate_case3_pruned_set_asides(
                ["/var/lib/silvasonic/database/silvasonic.db.rollback-20261223T120000Z"],
                seeded_timestamps=seeded,
            )
            == []
        )
        # Seeded 000003Z surviving alone MUST fail!
        bad_seeded = evaluate_case3_pruned_set_asides(
            ["/var/lib/silvasonic/database/silvasonic.db.rollback-20260101T000003Z"],
            seeded_timestamps=seeded,
        )
        assert any("20260101T000003Z" in m for m in bad_seeded), bad_seeded
        # Two newer files surviving MUST fail!
        bad_count = evaluate_case3_pruned_set_asides(
            [
                "/var/lib/silvasonic/database/silvasonic.db.rollback-20261223T120000Z",
                "/var/lib/silvasonic/database/silvasonic.db.rollback-20261223T120001Z",
            ],
            seeded_timestamps=seeded,
        )
        assert any("at most 1" in m for m in bad_count), bad_count

    def test_f1_r12_probe_runs_without_flac_binary_and_verifies_flac_framing(
        self, tmp_path: Path
    ) -> None:
        """F1: R12 guest probe must not call `flac` (absent from deploy/image/packages.lock)."""
        import os
        import struct

        from silvasonic.test_utils.station_vm import SlotRehearsalVm, VmCommandResult

        # Fake guest filesystem paths in tmp_path.
        fake_stat = tmp_path / "proc_stat"
        fake_stat.write_text("cpu  0 0 0 0\nbtime 1000\n", encoding="utf-8")
        fake_boot_id = tmp_path / "boot_id"
        fake_boot_id.write_text("11111111-2222-3333-4444-555555555555\n", encoding="utf-8")
        rec_dir = tmp_path / "recorder" / "ultramic-384-evo-0001" / "data" / "raw" / "2026"
        rec_dir.mkdir(parents=True)

        # Build a valid minimal finalized FLAC (fLaC + STREAMINFO + valid frame sync 0xFFF8).
        sr, ch, bps, total_samples = 48000, 1, 16, 480
        packed_info = (
            ((sr & 0xFFFFF) << 44)
            | (((ch - 1) & 0x7) << 41)
            | (((bps - 1) & 0x1F) << 36)
            | (total_samples & 0xFFFFFFFFF)
        )
        streaminfo = (
            struct.pack(">HH", 4096, 4096)
            + b"\x00\x00\x10"
            + b"\x00\x00\x40"
            + packed_info.to_bytes(8, "big")
            + hashlib.md5(b"pcm-samples").digest()
        )
        assert len(streaminfo) == 34
        valid_flac = (
            b"fLaC"
            + bytes([0x80, 0x00, 0x00, 34])
            + streaminfo
            + b"\xff\xf8\x69\x08\x00\x00\x00\x00"
        )
        seg = rec_dir / "seg_after_boot.flac"
        seg.write_bytes(valid_flac)
        os.utime(seg, (2000.0, 2000.0))

        # Stripped PATH containing ONLY a stub `systemctl` — NO `flac` binary!
        stub_bin = tmp_path / "bin"
        stub_bin.mkdir()
        systemctl_stub = stub_bin / "systemctl"
        systemctl_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        systemctl_stub.chmod(0o755)
        stripped_env = {"PATH": str(stub_bin)}

        from collections.abc import Mapping, Sequence

        class _FakeVm(SlotRehearsalVm):
            def __init__(self, rec_root: Path) -> None:
                self.case_name = "test-f1"
                self._rec_root = rec_root

            def exec(
                self,
                cmd: Sequence[str],
                *,
                env: Mapping[str, str] | None = None,
                timeout: float = 120.0,
                check: bool = False,
                input_text: str | None = None,
            ) -> VmCommandResult:
                del env, input_text
                cmd_list = list(cmd)
                assert cmd_list[:4] == ["python3", "-I", "-B", "-c"], cmd_list
                script = (
                    cmd_list[4]
                    .replace("/proc/stat", str(fake_stat))
                    .replace("/proc/sys/kernel/random/boot_id", str(fake_boot_id))
                    .replace("/var/lib/silvasonic/recorder", str(self._rec_root))
                )
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", script],
                    env=stripped_env,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
                return VmCommandResult(
                    args=tuple(cmd_list),
                    returncode=proc.returncode,
                    stdout=proc.stdout,
                    stderr=proc.stderr,
                )

        # 1. Valid FLAC passes without `flac` on PATH!
        vm_ok = _FakeVm(tmp_path / "recorder")
        report = vm_ok.wait_for_recorder_segment_after_boot(timeout=3.0)
        assert report["segments"][0]["flac_ok"] is True

        # 2. Corrupt / truncated FLAC is rejected (flac_ok=False).
        bad_root = tmp_path / "bad_recorder"
        bad_dir = bad_root / "mic" / "data" / "raw" / "2026"
        bad_dir.mkdir(parents=True)
        bad_seg = bad_dir / "corrupt.flac"
        bad_seg.write_bytes(b"NOT_A_FLAC_FILE")
        os.utime(bad_seg, (2000.0, 2000.0))
        vm_bad = _FakeVm(bad_root)
        with pytest.raises(VmError, match="no valid promoted FLAC segment"):
            vm_bad.wait_for_recorder_segment_after_boot(timeout=0.5)

        # 3. Also assert deploy/image/packages.lock lacks `flac` so probe never calls it.
        lock = json.loads(
            (_REPO_ROOT / "deploy" / "image" / "packages.lock").read_text(encoding="utf-8")
        )
        amd64_pkgs = {p["name"] for p in lock["architectures"]["amd64"]["packages"]}
        assert "flac" not in amd64_pkgs

    def test_lv1_debugfs_mkdir_skips_existing_dirs_and_keeps_e2fsck_clean(
        self, tmp_path: Path
    ) -> None:
        """LV1: prepare_vm_slot_image and inject_root_files skip existing dirs (e2fsck clean)."""
        stage = tmp_path / "root-stage"
        for rel in (
            "etc/ssh/sshd_config.d",
            "etc/systemd/system/multi-user.target.wants",
            "usr/local/sbin",
            "usr/local/lib/silvasonic-vm",
            "var/lib/dbus",
        ):
            (stage / rel).mkdir(parents=True, exist_ok=True)
        (stage / "etc" / "machine-id").write_bytes(b"")
        (stage / "etc" / "fstab").write_text("PARTLABEL=root-a / ext4 ro 0 1\n", encoding="utf-8")
        (stage / "var" / "lib" / "dbus" / "machine-id").write_text("old\n", encoding="utf-8")

        raw_root = tmp_path / "raw-root.img"
        subprocess.run(
            [
                "mke2fs",
                "-q",
                "-F",
                "-t",
                "ext4",
                "-E",
                "root_owner=0:0",
                "-d",
                str(stage),
                str(raw_root),
                "12M",
            ],
            check=True,
        )

        # 1. prepare_vm_slot_image runs e2fsck -fn internally; must pass with 0 unconnected inodes.
        vm_root = prepare_vm_slot_image(
            raw_root,
            tmp_path / "vm-root.img",
            arch="amd64",
            platform="vm-amd64",
            machine_id=DEFAULT_MACHINE_ID,
        )
        fsck1 = subprocess.run(
            ["e2fsck", "-fn", str(vm_root)], capture_output=True, text=True, check=False
        )
        assert fsck1.returncode == 0, fsck1.stdout + fsck1.stderr

        # 2. inject_root_files into an assembled disk's existing dir must also leave e2fsck clean.
        compact = SlotDiskLayout(bootsel_mib=4, data_mib=16, boot_mib=4, root_mib=12)
        _priv, pub = ensure_ssh_keypair(tmp_path / "ssh")
        boot_a = _make_small_boot_fat(tmp_path / "boot-a.img", kernel_bytes=b"K")
        data_img = build_data_partition_image(
            tmp_path / "data.img",
            size_mib=compact.data_mib,
            persistence_path=_PERSISTENCE_TSV,
            ssh_login_pub=pub,
            host_keys_dir=tmp_path / "host-keys",
            slot_a_meta=_meta_for(boot_a, vm_root, release="0.9.5+11111111", schema_head=9),
        )
        disk = assemble_ab_slot_disk(
            tmp_path / "disk.raw",
            boot_a_img=boot_a,
            root_a_img=vm_root,
            data_img=data_img,
            layout=compact,
        )
        inject_root_files(
            disk,
            "root-a",
            files={"/etc/systemd/system/multi-user.target.wants/extra.conf": b"ok\n"},
        )
        # Extract root-a partition and verify e2fsck -fn == 0.
        part = read_partition_table(disk).find_partition("root-a")
        extracted = tmp_path / "root-a-after-inject.img"
        with disk.open("rb") as src, extracted.open("wb") as dst:
            src.seek(part.start_bytes)
            dst.write(src.read(part.size_bytes))
        fsck2 = subprocess.run(
            ["e2fsck", "-fn", str(extracted)], capture_output=True, text=True, check=False
        )
        assert fsck2.returncode == 0, fsck2.stdout + fsck2.stderr

    def test_r3_m1_expired_or_near_expiry_signing_cert_is_regenerated_and_busts_cache_key(
        self, tmp_path: Path
    ) -> None:
        """Review 3 M1: expired or <7d-left cert is regenerated and changes the rehearsal key."""
        from silvasonic.test_utils.station_vm.slot_rehearsal import compute_slot_rehearsal_key

        key_dir = tmp_path / "keys"
        # Seed a 1-day cert (valid now, but <7 days remaining; also catches 0-day / expired certs).
        short_pair = ensure_ephemeral_signing_cert(key_dir, days=1)
        old_key = compute_slot_rehearsal_key(
            tmp_path, arch="amd64", bundle_key="b" * 16, cert_sha256=short_pair.cert_sha256
        )

        # Default call (days=30, min_remaining_days=7) must NOT reuse the expiring cert.
        renewed = ensure_ephemeral_signing_cert(key_dir)
        assert renewed.cert_sha256 != short_pair.cert_sha256
        chk = subprocess.run(
            ["openssl", "x509", "-in", str(renewed.cert_path), "-noout", "-checkend", "604800"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert chk.returncode == 0, chk.stdout + chk.stderr

        new_key = compute_slot_rehearsal_key(
            tmp_path, arch="amd64", bundle_key="b" * 16, cert_sha256=renewed.cert_sha256
        )
        assert new_key != old_key

        # Immediate second call reuses the healthy 30-day cert.
        reused = ensure_ephemeral_signing_cert(key_dir)
        assert reused.cert_sha256 == renewed.cert_sha256

    def test_lv3_parse_accept_station_resources_uses_issues_and_flags_errors_or_empty_checks(
        self,
    ) -> None:
        """LV3: accept_station.py has no --json, reports 'issues', and empty checks/errors fail."""
        from silvasonic.test_utils.station_vm.slot_rehearsal import (
            parse_accept_station_resources,
        )

        # Healthy accept_station.py document.
        ok, detail = parse_accept_station_resources(
            json.dumps({"ok": True, "checks": [{"name": "resources", "ok": True, "issues": []}]}),
            returncode=0,
        )
        assert ok is True
        assert detail == ""

        # Failing resources check carries issues list, not detail.
        ok_bad, detail_bad = parse_accept_station_resources(
            json.dumps(
                {
                    "ok": False,
                    "checks": [
                        {"name": "resources", "ok": False, "issues": ["cgroup memory disabled"]}
                    ],
                }
            ),
            returncode=1,
        )
        assert ok_bad is False
        assert "cgroup memory disabled" in detail_bad

        # UsageError document with error + empty checks (like passing removed --json flag).
        ok_err, detail_err = parse_accept_station_resources(
            json.dumps({"ok": False, "error": "unrecognized arguments: --json", "checks": []}),
            returncode=2,
        )
        assert ok_err is False
        assert "unrecognized arguments" in detail_err

        # Empty checks without error still fails loudly.
        ok_empty, detail_empty = parse_accept_station_resources(
            json.dumps({"ok": True, "checks": []}),
            returncode=0,
        )
        assert ok_empty is False
        assert "empty" in detail_empty.lower()

    def test_lv4_scan_vm_ssh_host_keys_demands_all_three_algorithms_and_retries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """LV4: ssh-keyscan retries on partial output and raises VmError if still incomplete."""
        from silvasonic.test_utils.station_vm import slot_rehearsal as sr

        calls: list[list[str]] = []
        outputs = iter(
            [
                # Attempt 1 misses ssh-ed25519 (under host load).
                "127.0.0.1 ssh-rsa AAAARSA\n127.0.0.1 ecdsa-sha2-nistp256 AAAAECDSA\n",
                # Attempt 2 returns all three.
                (
                    "127.0.0.1 ssh-rsa AAAARSA\n"
                    "127.0.0.1 ecdsa-sha2-nistp256 AAAAECDSA\n"
                    "127.0.0.1 ssh-ed25519 AAAAED25519\n"
                ),
            ]
        )

        def _fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, next(outputs), "")

        monkeypatch.setattr(sr, "_run_tool", _fake_run)
        monkeypatch.setattr(sr, "_require_tool", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(sr.time, "sleep", lambda _s: None)

        keys = sr.scan_vm_ssh_host_keys(2222)
        assert set(keys.keys()) == {"ssh-rsa", "ecdsa-sha2-nistp256", "ssh-ed25519"}
        assert len(calls) == 2
        assert "-t" in calls[0] and "rsa,ecdsa,ed25519" in calls[0]

        # If ed25519 never arrives across all retries, raise VmError (never return partial dict).
        def _always_partial(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                "127.0.0.1 ssh-rsa AAAARSA\n127.0.0.1 ecdsa-sha2-nistp256 AAAAECDSA\n",
                "",
            )

        monkeypatch.setattr(sr, "_run_tool", _always_partial)
        with pytest.raises(VmError, match="ssh-ed25519"):
            sr.scan_vm_ssh_host_keys(2222, attempts=2)

    def test_lv5_lv8_r3_l1_case2_boot_id_formats_preinstall_mid_and_old_login_key_refused(
        self,
    ) -> None:
        """LV5, LV8 & Review 3 L1: dashed/dashless boot_id, empty preinstall mid, old key check."""
        obs_a: dict[str, Any] = {
            "station_id": "11111111-2222-3333-4444-555555555555",
            "data_root_marker": "data-ok",
            "update_marker": "upd-ok",
            "wifi_profile": "case2-wifi.nmconnection",
            "nm_state_marker": "nm-ok",
            "rfkill_marker": "rf-ok",
            "wifi_country": "DE",
            "wifi_country_default": "00",
            "wifi_country_effective": "DE",
            "ssh_default_host_keys": {"ssh-ed25519": "ssh-ed25519 AAAADEFAULT"},
            "ssh_served_host_keys": {"ssh-ed25519": "ssh-ed25519 AAAAROTATED"},
            "home_marker": "home-ok",
            "hostname": "silvasonic-case2",
            "timezone_file": "Europe/Berlin",
            "expected_machine_id": DEFAULT_MACHINE_ID,
            "slot_b_preinstall_machine_id": "",
            "machine_id": DEFAULT_MACHINE_ID,
            # LV8: /proc/sys/kernel/random/boot_id has dashes.
            "boot_id": "12345678-9abc-def0-1234-56789abcdef0",
            "timesync_marker": "ts-ok",
            "caddy_marker": "caddy-ok",
            "identity_marker": "id-ok",
        }
        obs_b: dict[str, Any] = {
            **obs_a,
            "wifi_country_unit_ok": True,
            "ssh_pinned_login_ok": True,
            "station_ssh_login_ok": True,
            "station_sudo_ok": True,
            "old_station_key_refused": True,
            # LV8: journalctl --list-boots prints 32 hex without dashes.
            "journal_boot_ids": ["123456789abcdef0123456789abcdef0", "a" * 32],
            "journal_marker_found": True,
            "swap_has_file_in_slot": False,
        }
        assert evaluate_case2_persistence(obs_a, obs_b, persistence_path=_PERSISTENCE_TSV) == []

        # LV8 reverse form: dashless boot_id vs dashed journal entry also matches.
        obs_a_no_dash = {**obs_a, "boot_id": "123456789abcdef0123456789abcdef0"}
        obs_b_dash = {
            **obs_b,
            "journal_boot_ids": ["12345678-9abc-def0-1234-56789abcdef0"],
        }
        assert (
            evaluate_case2_persistence(obs_a_no_dash, obs_b_dash, persistence_path=_PERSISTENCE_TSV)
            == []
        )

        # LV5: non-empty pre-install machine-id in slot B's bundle root MUST fail.
        a_bad_pre = {**obs_a, "slot_b_preinstall_machine_id": DEFAULT_MACHINE_ID}
        assert any(
            "pre-install" in m.lower()
            for m in evaluate_case2_persistence(a_bad_pre, obs_b, persistence_path=_PERSISTENCE_TSV)
        )

        # Review 3 L1: old prep SSH login key still accepted in Slot B MUST fail.
        b_old_accepted = {**obs_b, "old_station_key_refused": False}
        assert any(
            "old" in m.lower() and "key" in m.lower()
            for m in evaluate_case2_persistence(
                obs_a, b_old_accepted, persistence_path=_PERSISTENCE_TSV
            )
        )

    def test_lv6_sqlite_snapshot_excludes_shm_cache_and_keeps_db_and_wal(
        self, tmp_path: Path
    ) -> None:
        """LV6: -shm is rebuilt on reboot; snapshot_sqlite_files compares .db and -wal only."""
        from silvasonic.test_utils.station_vm.slot_rehearsal import snapshot_sqlite_files

        compact = SlotDiskLayout(bootsel_mib=4, data_mib=16, boot_mib=4, root_mib=12)
        _priv, pub = ensure_ssh_keypair(tmp_path / "ssh")
        boot_a = _make_small_boot_fat(tmp_path / "boot-a.img", kernel_bytes=b"K")
        root_a = _make_small_root_ext4(tmp_path / "root-a.img")
        data_img = build_data_partition_image(
            tmp_path / "data.img",
            size_mib=compact.data_mib,
            persistence_path=_PERSISTENCE_TSV,
            ssh_login_pub=pub,
            host_keys_dir=tmp_path / "host-keys",
            slot_a_meta=_meta_for(boot_a, root_a, release="0.9.5+11111111", schema_head=9),
        )
        disk = assemble_ab_slot_disk(
            tmp_path / "disk.raw",
            boot_a_img=boot_a,
            root_a_img=root_a,
            data_img=data_img,
            layout=compact,
        )
        inject_root_files(
            disk,
            "data",
            files={
                "/silvasonic/database/silvasonic.db": b"MAIN_DB_BYTES",
                "/silvasonic/database/silvasonic.db-shm": b"SHM_V1",
            },
        )
        snap1 = snapshot_sqlite_files(disk)
        assert set(snap1.keys()) == {"silvasonic.db", "silvasonic.db-wal"}

        # Changing ONLY -shm does NOT change the snapshot.
        inject_root_files(
            disk,
            "data",
            files={"/silvasonic/database/silvasonic.db-shm": b"SHM_V2_REBUILT"},
        )
        assert snapshot_sqlite_files(disk) == snap1

    def test_l3_create_case_disk_supports_nested_qcow2_overlays_and_sector_diff(
        self, tmp_path: Path
    ) -> None:
        """L3: create_case_disk must detect qcow2 backing format so Case 7 uses instant overlays."""
        compact = SlotDiskLayout(bootsel_mib=4, data_mib=16, boot_mib=4, root_mib=12)
        _priv, pub = ensure_ssh_keypair(tmp_path / "ssh")
        boot_a = _make_small_boot_fat(tmp_path / "boot-a.img", kernel_bytes=b"K")
        root_a = _make_small_root_ext4(tmp_path / "root-a.img")
        data_img = build_data_partition_image(
            tmp_path / "data.img",
            size_mib=compact.data_mib,
            persistence_path=_PERSISTENCE_TSV,
            ssh_login_pub=pub,
            host_keys_dir=tmp_path / "host-keys",
            slot_a_meta=_meta_for(boot_a, root_a, release="0.9.5+11111111", schema_head=9),
        )
        base_disk = assemble_ab_slot_disk(
            tmp_path / "base.raw",
            boot_a_img=boot_a,
            root_a_img=root_a,
            data_img=data_img,
            layout=compact,
        )
        ov1 = create_case_disk(base_disk, tmp_path / "ov1.qcow2")
        ov2 = create_case_disk(ov1, tmp_path / "ov2.qcow2")
        assert detect_disk_format(ov2) == "qcow2"
        table = read_partition_table(ov2)
        assert [p.label for p in table.partitions] == [
            "bootsel",
            "data",
            "boot-a",
            "boot-b",
            "root-a",
            "root-b",
        ]
        assert diff_disk_sectors(ov1, ov2).sectors_by_partition() == {}
