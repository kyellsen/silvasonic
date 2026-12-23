"""Unit tests for R5 legacy station builder, unwritten-extent fill, trivial slots, and R8 docs.

Covers ab3a R5, R7 (pure helpers), R8, and guest asset Python 3.13 compatibility:
- R5: ``LegacyStationSpec`` validation (including 1 TiB MBR disk and > 2 TiB rejection),
  ``PARTUUID`` cmdline and fstab rendering, loop-backed swap unit, NetworkManager wired
  keyfile, fixed SSH host key generator, and pure-Python unwritten-extent fill planner
  plus real ``fallocate``/``FIEMAP`` check on a scratch file.
- R7: 6-partition ADR-0044 §5.2 GPT layout, byte-identical ``boot-a``/``boot-b`` config
  with ``[boot_partition=3]``/``[boot_partition=4]`` and no ``cmdline.txt``.
- R8: ``docs/development/testing.md`` documents both the GRUB attempt-counter rig and
  the Pi 5 firmware stand-in rig; ``vm_provision_base.sh`` installs ``network-manager``
  disabled by default so existing ``test_station_vm.py`` cases are unaffected; every
  new guest Python script parses cleanly on Debian 13's Python 3.13.
"""

from __future__ import annotations

import ast
import errno
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.test_utils.station_vm.assets import vm_extent_fill
from silvasonic.test_utils.station_vm.assets.vm_extent_fill import (
    ChunkExtents,
    FiemapExtent,
    fallocate_unwritten,
    fill_filesystem_unwritten,
    read_fiemap_extents,
    select_chunks_for_fill,
)
from silvasonic.test_utils.station_vm.errors import VM_ASSETS_DIR, VmError
from silvasonic.test_utils.station_vm.legacy_station import (
    LegacyStationSpec,
    build_legacy_station_disk,
    ensure_fixed_ssh_host_keys,
    render_legacy_cmdline,
    render_legacy_config_txt,
    render_legacy_fstab,
    render_loop_swap_service,
    render_nm_wired_connection,
)
from silvasonic.test_utils.station_vm.trivial_slots import (
    build_ab_gpt_layout,
    render_trivial_config_txt,
    render_trivial_slot_cmdline,
    render_trivial_slot_fstab,
    render_trivial_watchdog_conf,
)

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[4]


def _mounts_text() -> str:
    return Path("/proc/self/mounts").read_text(encoding="utf-8")


def _fstype_for_path(path: Path) -> str | None:
    resolved = str(path.resolve())
    best_len = -1
    best_fstype: str | None = None
    for line in _mounts_text().splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        mnt = (
            parts[1]
            .replace("\\040", " ")
            .replace("\\011", "\t")
            .replace("\\012", "\n")
            .replace("\\134", "\\")
        )
        fstype = parts[2]
        if (
            resolved == mnt
            or (mnt == "/" and resolved.startswith("/"))
            or resolved.startswith(mnt.rstrip("/") + "/")
        ) and len(mnt) > best_len:
            best_len = len(mnt)
            best_fstype = fstype
    return best_fstype


class TestLegacyStationSpecAndRenderers:
    """R5: legacy station MBR layout parameters, PARTUUID boot files, loop swap, NM, SSH keys."""

    def test_spec_validates_one_terabyte_and_rejects_invalid_bounds(self) -> None:
        spec_1t = LegacyStationSpec(
            disk_size_gib=1024.0,
            fill_fraction=0.70,
            tail_fill_fraction=0.70,
            tail_size_mib=26112,
        )
        assert spec_1t.root_partuuid == "51a71001-02"
        assert spec_1t.boot_partuuid == "51a71001-01"
        assert spec_1t.disk_size_bytes == 1024 * 1024 * 1024 * 1024

        # MBR cannot address > 2 TiB (32-bit LBA count).
        with pytest.raises(VmError, match="MBR"):
            LegacyStationSpec(disk_size_gib=2500.0)

        with pytest.raises(VmError, match="disk_size_gib"):
            LegacyStationSpec(disk_size_gib=2.0)

        with pytest.raises(VmError, match="fill_fraction"):
            LegacyStationSpec(fill_fraction=0.99)

        with pytest.raises(VmError, match="tail_size_mib"):
            LegacyStationSpec(disk_size_gib=8.0, tail_fill_fraction=0.5, tail_size_mib=26112)

    def test_renders_partuuid_cmdline_fstab_loop_swap_and_network_manager(self) -> None:
        cmdline = render_legacy_cmdline(mbr_disk_id=0xCAFEBABE, arch="amd64", noinit_itable=True)
        assert "root=PARTUUID=cafebabe-02" in cmdline
        assert "console=ttyS0,115200n8" in cmdline
        assert "cgroup_enable=memory" in cmdline
        assert "rootflags=noinit_itable" in cmdline

        cfg = render_legacy_config_txt()
        assert "kernel=vmlinuz" in cfg
        assert "initramfs initrd.img followkernel" in cfg
        assert "cmdline=cmdline.txt" in cfg

        fstab = render_legacy_fstab(mbr_disk_id=0xCAFEBABE, noinit_itable=True)
        assert "PARTUUID=cafebabe-02" in fstab
        assert "PARTUUID=cafebabe-01" in fstab
        assert "/boot/firmware" in fstab
        assert "noinit_itable" in fstab

        swap_unit = render_loop_swap_service("/var/swap")
        assert "losetup" in swap_unit
        assert "swapon" in swap_unit
        assert "/var/swap" in swap_unit

        nm_conn = render_nm_wired_connection()
        assert "type=ethernet" in nm_conn
        assert "method=auto" in nm_conn
        assert "autoconnect=true" in nm_conn

    def test_fixed_ssh_host_keys_are_generated_and_reused_deterministically(
        self, tmp_path: Path
    ) -> None:
        keys1 = ensure_fixed_ssh_host_keys(tmp_path / "host-keys")
        keys2 = ensure_fixed_ssh_host_keys(tmp_path / "host-keys")
        assert set(keys1) == {"ed25519", "ecdsa", "rsa"}
        assert keys1 == keys2
        for algo, (priv, pub) in keys1.items():
            assert "PRIVATE KEY" in priv, algo
            assert pub.startswith(("ssh-ed25519 ", "ecdsa-sha2-", "ssh-rsa ")), algo

    def test_build_legacy_station_disk_parses_indented_multiline_install_py_json(
        self, tmp_path: Path
    ) -> None:
        """Live run 2: install.py emits pretty-printed multi-line JSON; parser must accept it."""
        from silvasonic.test_utils.station_box.bundle import BundleInfo, DerivedBundleSet
        from silvasonic.test_utils.station_vm.bundles import VmBundleSet
        from silvasonic.test_utils.station_vm.vm import VmCommandResult

        tar_a = tmp_path / "silvasonic-0.9.5+11111111-linux-amd64.tar.zst"
        tar_a.write_bytes(b"tar")
        models_cache = tmp_path / "models"
        models_cache.mkdir()
        rel_a = BundleInfo(
            tarball_path=tar_a,
            version="0.9.5",
            commit="1111111122222222333333334444444455555555",
            release_id="0.9.5+11111111",
            min_schema_version=7,
            target_arch="x86_64",
        )
        bundles = VmBundleSet(
            box_bundles=DerivedBundleSet(
                base_bundle=tar_a,
                models_cache=models_cache,
                release_a=rel_a,
                release_b=rel_a,
                release_b_failing=rel_a,
                release_b_schema=rel_a,
                release_prev=None,
            ),
            release_b_slow_schema=rel_a,
        )

        # Real install.py output is indented across multiple lines.
        indented_install_json = (
            json.dumps({"ok": True, "release_id": rel_a.release_id, "action": "install"}, indent=2)
            + "\n"
        )

        class _FakeVm:
            def __init__(self, *_args: Any, **_kwargs: Any) -> None:
                pass

            def start(self, **_kwargs: Any) -> None:
                pass

            def copy_in(self, *_args: Any, **_kwargs: Any) -> None:
                pass

            def write_file(self, *_args: Any, **_kwargs: Any) -> None:
                pass

            def exec(self, cmd: list[str], **_kwargs: Any) -> VmCommandResult:
                if any("caddy" in part for part in cmd):
                    return VmCommandResult(tuple(cmd), 0, "$2a$14$hash\n", "")
                if any("install.py" in part for part in cmd):
                    return VmCommandResult(tuple(cmd), 0, indented_install_json, "")
                return VmCommandResult(tuple(cmd), 0, "", "")

            def shutdown(self, **_kwargs: Any) -> None:
                pass

            def close(self) -> None:
                pass

        with (
            patch("silvasonic.test_utils.station_vm.legacy_station.StationVm", _FakeVm),
            patch("silvasonic.test_utils.station_vm.legacy_station.FirmwareStationVm", _FakeVm),
        ):
            built = build_legacy_station_disk(
                tmp_path / "legacy.raw",
                base_image=tmp_path / "base.qcow2",
                ssh_key=tmp_path / "id_ed25519",
                bundles=bundles,
                work_dir=tmp_path / "work",
                arch="amd64",
                spec=LegacyStationSpec(
                    disk_size_gib=8.0, fill_fraction=0.0, tail_fill_fraction=0.0
                ),
            )
        assert built.release_id == rel_a.release_id


class TestUnwrittenExtentFillPlannerAndFiemap:
    """R5: unwritten-extent fill hits overall fill and tail fill with minimal host blocks."""

    def test_select_chunks_hits_both_overall_and_tail_targets(self) -> None:
        # Simulate a 1000 GiB filesystem (974 GiB body + 26 GiB tail) split into chunks.
        gib = 1024 * 1024 * 1024
        chunks: list[ChunkExtents] = []
        for idx in range(190):
            chunks.append(ChunkExtents(name=f"body-{idx:03d}", body_bytes=5 * gib, tail_bytes=0))
        for idx in range(26):
            chunks.append(ChunkExtents(name=f"tail-{idx:03d}", body_bytes=0, tail_bytes=1 * gib))

        keep, drop = select_chunks_for_fill(
            chunks,
            target_body_bytes=680 * gib,
            target_tail_bytes=18 * gib,
        )
        kept_body = sum(c.body_bytes for c in keep)
        kept_tail = sum(c.tail_bytes for c in keep)
        assert abs(kept_tail - 18 * gib) <= 1 * gib
        assert abs(kept_body - 680 * gib) <= 5 * gib
        assert len(keep) + len(drop) == len(chunks)

    def test_fill_filesystem_unwritten_uses_partition_size_not_statvfs_for_tail(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 3 M2: tail boundary must use block device size, not ext4 statvfs f_blocks."""
        gib = 1024 * 1024 * 1024
        mib = 1024 * 1024
        part_size = 1023 * gib
        # Simulate 17 GiB ext4 metadata overhead so statvfs reports 1006 GiB < 1023 GiB.
        fs_total = 1006 * gib
        fs_free = 1004 * gib
        tail_size = 26112 * mib  # 25.5 GiB
        expected_tail_start = part_size - tail_size

        class _FakeStatVfs:
            f_frsize = 4096
            f_blocks = fs_total // 4096
            f_bfree = fs_free // 4096

        # Assign synthetic physical offsets across the full 1023 GiB partition, including the
        # ~1.7 % per-block-group metadata gap that separates statvfs f_blocks from device size.
        stride_ratio = part_size / fs_total
        cursor = [2 * gib]
        chunk_extents: dict[str, list[FiemapExtent]] = {}

        def fake_fallocate(path: Path, size_bytes: int) -> None:
            path.write_bytes(b"")
            phys = min(cursor[0], max(0, part_size - size_bytes))
            cursor[0] = min(part_size, phys + int(size_bytes * stride_ratio))
            chunk_extents[path.name] = [
                FiemapExtent(logical=0, physical=phys, length=size_bytes, flags=1)
            ]

        def fake_fiemap(path: Path, **_kwargs: Any) -> list[FiemapExtent]:
            return chunk_extents[path.name]

        monkeypatch.setattr(vm_extent_fill.os, "statvfs", lambda _p: _FakeStatVfs())
        monkeypatch.setattr(vm_extent_fill.os, "sync", lambda: None)
        monkeypatch.setattr(
            vm_extent_fill,
            "get_block_device_size_bytes",
            lambda _p: part_size,
            raising=False,
        )
        monkeypatch.setattr(vm_extent_fill, "fallocate_unwritten", fake_fallocate)
        monkeypatch.setattr(vm_extent_fill, "read_fiemap_extents", fake_fiemap)

        fill_dir = tmp_path / "vm-fill"
        report = fill_filesystem_unwritten(
            fill_dir,
            fill_fraction=0.70,
            tail_fill_fraction=0.70,
            tail_size_bytes=tail_size,
        )
        assert report["partition_size_bytes"] == part_size
        assert report["tail_start_bytes"] == expected_tail_start

        # Verify actual kept files' physical extents inside the TRUE last 25.5 GiB meet target.
        kept_names = {p.name for p in fill_dir.glob("chunk-*.bin")}
        true_tail_bytes = 0
        for name in kept_names:
            for ext in chunk_extents[name]:
                s = max(ext.physical, expected_tail_start)
                e = ext.physical + ext.length
                if e > s:
                    true_tail_bytes += e - s
        assert true_tail_bytes == report["tail_used_bytes"]
        assert true_tail_bytes / tail_size >= 0.60

    def test_fallocate_unwritten_and_fiemap_on_scratch_file(self, tmp_path: Path) -> None:
        probe = tmp_path / "unwritten.bin"
        size = 2 * 1024 * 1024
        try:
            fallocate_unwritten(probe, size)
            assert probe.stat().st_size == size
            extents = read_fiemap_extents(probe)
        except OSError as exc:
            if exc.errno == errno.EOPNOTSUPP and _fstype_for_path(tmp_path) == "tmpfs":
                pytest.skip("fallocate/FS_IOC_FIEMAP is not supported on tmpfs")
            raise
        assert extents, "expected at least one extent reported by FS_IOC_FIEMAP"
        assert sum(ext.length for ext in extents) >= size

    def test_fiemap_test_skips_on_tmpfs_eopnotsupp_and_raises_on_ext4_or_btrfs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Live run 3: EOPNOTSUPP skips only on tmpfs, never on ext4 or btrfs."""
        eopnotsupp = OSError(errno.EOPNOTSUPP, "Operation not supported")
        resolved_dir = str(tmp_path.resolve())
        mod = sys.modules[__name__]

        monkeypatch.setattr(
            mod, "read_fiemap_extents", lambda *_a, **_kw: (_ for _ in ()).throw(eopnotsupp)
        )
        monkeypatch.setattr(
            mod,
            "_mounts_text",
            lambda: f"tmpfs {resolved_dir} tmpfs rw,nosuid,nodev 0 0\n",
            raising=False,
        )
        with pytest.raises(pytest.skip.Exception, match="tmpfs"):
            self.test_fallocate_unwritten_and_fiemap_on_scratch_file(tmp_path)

        for fs_type in ("ext4", "btrfs"):
            monkeypatch.setattr(
                mod,
                "_mounts_text",
                lambda ft=fs_type: f"/dev/nvme0n1p2 {resolved_dir} {ft} rw 0 0\n",
                raising=False,
            )
            with pytest.raises(OSError) as exc_info:
                self.test_fallocate_unwritten_and_fiemap_on_scratch_file(tmp_path)
            assert exc_info.value.errno == errno.EOPNOTSUPP


class TestTrivialSlotsLayoutAndDocsAndAssets:
    """R7 & R8: ADR-0044 §5.2 6-partition layout, docs comparison, NM in base, py313 syntax."""

    def test_ab_gpt_layout_matches_adr_0044_section_5_2(self) -> None:
        layout = build_ab_gpt_layout()
        assert [(p.index, p.label, p.filesystem) for p in layout] == [
            (1, "bootsel", "vfat"),
            (2, "data", "ext4"),
            (3, "boot-a", "vfat"),
            (4, "boot-b", "vfat"),
            (5, "root-a", "ext4"),
            (6, "root-b", "ext4"),
        ]
        cfg = render_trivial_config_txt()
        assert "[boot_partition=3]" in cfg and "cmdline=cmdline-a.txt" in cfg
        assert "[boot_partition=4]" in cfg and "cmdline=cmdline-b.txt" in cfg
        assert "kernel_watchdog_timeout=15" in cfg

        cmd_a = render_trivial_slot_cmdline(slot="a", arch="amd64", panic_s=2, open_timeout_s=60)
        cmd_b = render_trivial_slot_cmdline(slot="b", arch="arm64", panic_s=2, open_timeout_s=60)
        assert "root=PARTLABEL=root-a" in cmd_a and "silvasonic.slot=a" in cmd_a
        assert "root=PARTLABEL=root-b" in cmd_b and "silvasonic.slot=b" in cmd_b
        assert "panic=2" in cmd_a and "watchdog.open_timeout=60" in cmd_a
        assert "console=ttyS0,115200n8" in cmd_a
        assert "console=ttyAMA0,115200n8" in cmd_b

        fstab_a = render_trivial_slot_fstab(slot="a")
        assert "PARTLABEL=root-a" in fstab_a and "PARTLABEL=data" in fstab_a

        # Review 2 H1: trivial slots preload i6300esb and configure systemd RuntimeWatchdogSec.
        wd_conf = render_trivial_watchdog_conf(runtime_watchdog_s=15)
        assert "[Manager]" in wd_conf
        assert "RuntimeWatchdogSec=15s" in wd_conf
        builder_src = (VM_ASSETS_DIR / "build_trivial_slots_disk.py").read_text(encoding="utf-8")
        assert "modules-load.d" in builder_src and "i6300esb" in builder_src
        assert "10-watchdog.conf" in builder_src

    def test_firmware_slot_rig_vm_tests_use_sparse_copy_panic_reset_and_hang_control(self) -> None:
        """Review 2 H1/M1/M2/M3/L4: verify VM rig test covers controls and sparse snapshots."""
        src = (_REPO_ROOT / "tests" / "vm" / "test_firmware_slot_rig.py").read_text(
            encoding="utf-8"
        )
        # M3: never shutil.copyfile a 1 TiB sparse image (densifies on ext4).
        assert "shutil.copyfile" not in src
        assert "copy_sparse_file" in src
        # M1: positive panic asserts guest_reset (not pvpanic stop) + panic=0 control.
        assert "panic_exit.guest_reset is True" in src
        assert "panic=0" in src
        # M2: watchdog-disabled control runs the hang program too and waits past 2x timeout.
        tree = ast.parse(src)
        trivial_fn = next(
            n
            for n in tree.body
            if isinstance(n, ast.FunctionDef)
            and n.name == "test_firmware_slot_rig_two_trivial_slots"
        )
        fn_text = ast.unparse(trivial_fn)
        assert fn_text.count("_HANG_WATCHDOG_PY") >= 2
        # L4: commit diff checks bootsel count and zero changes in boot-a / boot-b.
        assert "boot-a" in fn_text and "boot-b" in fn_text

    def test_base_provision_installs_network_manager_disabled_by_default(self) -> None:
        script = (VM_ASSETS_DIR / "vm_provision_base.sh").read_text(encoding="utf-8")
        assert "network-manager" in script
        assert "systemctl disable NetworkManager.service" in script

    def test_testing_md_documents_both_grub_rig_and_firmware_standin_rig(self) -> None:
        doc = (_REPO_ROOT / "docs" / "development" / "testing.md").read_text(encoding="utf-8")
        assert "GRUB" in doc and "grubenv" in doc
        assert "autoboot.txt" in doc
        assert "tryboot" in doc
        assert "i6300esb" in doc
        assert "AB3b" in doc

    def test_all_guest_python_assets_parse_on_debian13_python313(self) -> None:
        py_files = sorted(VM_ASSETS_DIR.glob("*.py"))
        names = {p.name for p in py_files}
        assert {
            "vm_boot_channel.py",
            "vm_extent_fill.py",
            "build_legacy_station_disk.py",
            "build_trivial_slots_disk.py",
        } <= names
        for py_file in py_files:
            ast.parse(
                py_file.read_text(encoding="utf-8"), filename=str(py_file), feature_version=(3, 13)
            )
