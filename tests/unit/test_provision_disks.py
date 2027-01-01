"""Unit tests for disk discovery, safety refusals (N5), size figures, and rpiboot (R1, R9)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
PROVISION_DIR = REPO_ROOT / "deploy" / "provision"
LAYOUT_DIR = REPO_ROOT / "deploy" / "layout"
for _p in (PROVISION_DIR, LAYOUT_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _make_sparse_file(path: Path, size_bytes: int, *, fill_prefix: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        if fill_prefix:
            fh.write(fill_prefix)
        fh.truncate(size_bytes)
    return path


def _disk_digest(path: Path) -> str:
    """Exact byte-for-byte digest of a sparse file via ``SEEK_DATA`` / ``SEEK_HOLE`` (L1)."""
    import errno
    import os

    st = path.stat()
    size = st.st_size
    h = hashlib.sha256(f"size={size};".encode("ascii"))
    fd = os.open(str(path), os.O_RDONLY)
    try:
        pos = 0
        while pos < size:
            try:
                data_start = os.lseek(fd, pos, os.SEEK_DATA)
            except OSError as exc:
                if exc.errno == errno.ENXIO:
                    break
                raise
            if data_start >= size:
                break
            data_end = min(size, os.lseek(fd, data_start, os.SEEK_HOLE))
            h.update(f"extent={data_start}:{data_end};".encode("ascii"))
            cur = data_start
            while cur < data_end:
                chunk = os.pread(fd, min(4 * 1024 * 1024, data_end - cur), cur)
                if not chunk:
                    break
                h.update(chunk)
                cur += len(chunk)
            pos = data_end
    finally:
        os.close(fd)
    return h.hexdigest()


def _make_disk_info(
    path: Path,
    *,
    name: str = "sdb",
    size_bytes: int = 64 * 1000**3,
    tran: str = "usb",
    removable: bool = True,
    disk_type: str = "disk",
    model: str = "Test USB Reader",
    serial: str = "SER-0001",
    mountpoints: tuple[str, ...] = (),
    fstype: str = "",
    is_swap: bool = False,
    children: tuple[Any, ...] = (),
    is_symlink: bool = False,
    real_path: Path | None = None,
    is_block_device: bool = False,
    is_regular_file: bool = True,
) -> Any:
    from _provision import disks

    rp = real_path if real_path is not None else path.resolve()
    st = rp.stat() if rp.exists() else None
    return disks.DiskInfo(
        name=name,
        path=str(path),
        real_path=str(rp),
        size_bytes=size_bytes,
        tran=tran,
        removable=removable,
        disk_type=disk_type,
        model=model,
        serial=serial,
        mountpoints=mountpoints,
        fstype=fstype,
        is_swap=is_swap,
        children=children,
        is_symlink=is_symlink,
        st_rdev=st.st_rdev if st is not None else 0,
        st_ino=st.st_ino if st is not None else 0,
        is_block_device=is_block_device,
        is_regular_file=is_regular_file,
    )


def _create_station_gpt_disk(
    path: Path,
    *,
    station_id: str | None = None,
    recording_file: tuple[str, bytes] | None = None,
    corrupt_data_fs: bool = False,
) -> Path:
    """Create a 64 GB sparse file with the 6 Silvasonic GPT labels and an ext4 data partition."""
    from silvasonic_layout import filesystems, table

    size_bytes = 64 * 1000**3
    _make_sparse_file(path, size_bytes)
    layout = table.compute_layout(size_bytes)
    data_part = layout.partition_by_label("data")

    if corrupt_data_fs:
        with path.open("r+b") as fh:
            fh.seek(data_part.offset_bytes())
            fh.write(b"\xff" * 8192)
    else:
        src = path.parent / f"src_{path.stem}"
        src.mkdir(parents=True, exist_ok=True)
        if station_id is not None:
            (src / "identity").mkdir(parents=True, exist_ok=True)
            (src / "identity" / "station-id").write_text(f"{station_id}\n", encoding="utf-8")
        if recording_file is not None:
            rel, content = recording_file
            dst = src / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(content)
        # Format only a 16 MiB ext4 at data's offset (fast, valid ext4 readable by debugfs)
        args = filesystems.mke2fs_data_args(
            path,
            source_dir=src,
            offset_bytes=data_part.offset_bytes(),
            size_bytes=16 * 1024 * 1024,
        )
        subprocess.run(args, check=True, capture_output=True)

    table.write_gpt(path, layout, table.generate_gpt_identifiers())
    return path


class TestLsblkParsingAndDiscovery:
    """Parsing lsblk JSON, discovering newly appeared disks, never opening real devices."""

    def test_parse_lsblk_disks_extracts_all_fields_and_children(self) -> None:
        from _provision import disks

        sample = json.dumps(
            {
                "blockdevices": [
                    {
                        "name": "nvme0n1",
                        "path": "/dev/nvme0n1",
                        "size": 1000204886016,
                        "tran": "nvme",
                        "rm": False,
                        "type": "disk",
                        "model": "Host System SSD  ",
                        "serial": "HOST-001",
                        "mountpoints": [None],
                        "fstype": None,
                        "children": [
                            {
                                "name": "nvme0n1p1",
                                "path": "/dev/nvme0n1p1",
                                "type": "part",
                                "fstype": "crypto_LUKS",
                                "mountpoints": [None],
                                "children": [
                                    {
                                        "name": "luks-root",
                                        "path": "/dev/mapper/luks-root",
                                        "type": "crypt",
                                        "fstype": "btrfs",
                                        "mountpoints": ["/"],
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "name": "sdb",
                        "path": "/dev/sdb",
                        "size": 64000000000,
                        "tran": "usb",
                        "rm": True,
                        "type": "disk",
                        "model": "Card Reader",
                        "serial": "CARD-999",
                        "mountpoints": [None],
                        "fstype": None,
                        "children": [
                            {
                                "name": "sdb1",
                                "path": "/dev/sdb1",
                                "type": "part",
                                "fstype": "vfat",
                                "mountpoints": ["/run/media/op/BOOTSEL"],
                            }
                        ],
                    },
                ]
            }
        )
        parsed = disks.parse_lsblk_disks(sample, swaps={"/dev/nvme0n1p2"})
        by_name = {d.name: d for d in parsed}
        assert set(by_name) == {"nvme0n1", "sdb"}
        assert by_name["nvme0n1"].has_dm_crypt_lvm_holder() is True
        assert by_name["nvme0n1"].system_mountpoints() == ("/",)
        assert by_name["sdb"].tran == "usb"
        assert by_name["sdb"].removable is True
        assert by_name["sdb"].model == "Card Reader"
        assert by_name["sdb"].serial == "CARD-999"
        assert by_name["sdb"].desktop_mountpoints() == ("/run/media/op/BOOTSEL",)
        assert by_name["sdb"].system_mountpoints() == ()

    def test_find_new_disks_returns_only_newly_appeared_disks(self, tmp_path: Path) -> None:
        from _provision import disks

        d1 = _make_disk_info(
            _make_sparse_file(tmp_path / "sda.img", 64 * 1000**3),
            name="sda",
            serial="S1",
        )
        d2 = _make_disk_info(
            _make_sparse_file(tmp_path / "sdb.img", 64 * 1000**3),
            name="sdb",
            serial="S2",
        )
        appeared = disks.find_new_disks([d1], [d1, d2])
        assert [d.name for d in appeared] == ["sdb"]


class TestDiskSafetyRefusalsN5:
    """R1 & chief_1: every refusal row is its own check with one test and skip-check proof (N5)."""

    def test_refuses_system_disk_mounted_swap_and_crypt_lvm(self, tmp_path: Path) -> None:
        from _provision import disks

        for case_name, child in (
            (
                "system_mount",
                disks.DiskChild(
                    path="/dev/sda1",
                    name="sda1",
                    node_type="part",
                    fstype="ext4",
                    mountpoints=("/",),
                    is_swap=False,
                ),
            ),
            (
                "swap",
                disks.DiskChild(
                    path="/dev/sda2",
                    name="sda2",
                    node_type="part",
                    fstype="swap",
                    mountpoints=("[SWAP]",),
                    is_swap=True,
                ),
            ),
            (
                "crypt_lvm",
                disks.DiskChild(
                    path="/dev/sda3",
                    name="sda3",
                    node_type="part",
                    fstype="crypto_LUKS",
                    mountpoints=(),
                    is_swap=False,
                    children=(
                        disks.DiskChild(
                            path="/dev/mapper/root",
                            name="root",
                            node_type="crypt",
                            fstype="ext4",
                            mountpoints=(),
                            is_swap=False,
                        ),
                    ),
                ),
            ),
        ):
            img = _make_sparse_file(tmp_path / f"{case_name}.img", 64 * 1000**3)
            before = _disk_digest(img)
            disk = _make_disk_info(img, children=(child,))
            with pytest.raises(disks.DiskRefusalError) as exc_info:
                disks.validate_target_disk(disk, [disk], _allow_sparse_file_for_tests=True)
            assert exc_info.value.rule == disks.RULE_SYSTEM_DISK
            assert _disk_digest(img) == before

            # N5 proof: skipping this single check (+ mounted for system_mount) lets validation pass
            skip = (
                frozenset({disks.RULE_SYSTEM_DISK, disks.RULE_MOUNTED})
                if case_name == "system_mount"
                else frozenset({disks.RULE_SYSTEM_DISK})
            )
            disks.validate_target_disk(
                disk, [disk], _allow_sparse_file_for_tests=True, _skip_checks_for_tests=skip
            )

    def test_refuses_fixed_disk_unless_explicit_device_with_serial(self, tmp_path: Path) -> None:
        from _provision import disks

        img = _make_sparse_file(tmp_path / "fixed.img", 64 * 1000**3)
        before = _disk_digest(img)
        disk = _make_disk_info(img, tran="sata", removable=False, serial="FIXED-SN-42")

        with pytest.raises(disks.DiskRefusalError) as exc_info:
            disks.validate_target_disk(disk, [disk], _allow_sparse_file_for_tests=True)
        assert exc_info.value.rule == disks.RULE_FIXED_DISK
        assert _disk_digest(img) == before

        # --device alone (without typed serial) still refuses.
        with pytest.raises(disks.DiskRefusalError) as exc_info2:
            disks.validate_target_disk(
                disk, [disk], explicit_device=True, _allow_sparse_file_for_tests=True
            )
        assert exc_info2.value.rule == disks.RULE_FIXED_DISK

        # Wrong serial still refuses.
        with pytest.raises(disks.DiskRefusalError) as exc_info3:
            disks.validate_target_disk(
                disk,
                [disk],
                explicit_device=True,
                confirmed_serial="WRONG",
                _allow_sparse_file_for_tests=True,
            )
        assert exc_info3.value.rule == disks.RULE_FIXED_DISK

        # --device + matching serial overrides fixed_disk only.
        disks.validate_target_disk(
            disk,
            [disk],
            explicit_device=True,
            confirmed_serial="FIXED-SN-42",
            _allow_sparse_file_for_tests=True,
        )

        # N5 proof: skipping fixed_disk passes without override.
        disks.validate_target_disk(
            disk,
            [disk],
            _allow_sparse_file_for_tests=True,
            _skip_checks_for_tests=frozenset({disks.RULE_FIXED_DISK}),
        )

    def test_refuses_mounted_disk(self, tmp_path: Path) -> None:
        from _provision import disks

        img = _make_sparse_file(tmp_path / "mounted.img", 64 * 1000**3)
        before = _disk_digest(img)
        child = disks.DiskChild(
            path="/dev/sdb1",
            name="sdb1",
            node_type="part",
            fstype="vfat",
            mountpoints=("/run/media/op/CARD",),
            is_swap=False,
        )
        disk = _make_disk_info(img, children=(child,))

        with pytest.raises(disks.DiskRefusalError) as exc_info:
            disks.validate_target_disk(disk, [disk], _allow_sparse_file_for_tests=True)
        assert exc_info.value.rule == disks.RULE_MOUNTED
        assert _disk_digest(img) == before

        # N5 proof: skipping mounted passes.
        disks.validate_target_disk(
            disk,
            [disk],
            _allow_sparse_file_for_tests=True,
            _skip_checks_for_tests=frozenset({disks.RULE_MOUNTED}),
        )

    def test_refuses_too_small_32gb_disk(self, tmp_path: Path) -> None:
        from _provision import disks

        img = _make_sparse_file(tmp_path / "small32.img", 32 * 1000**3)
        before = _disk_digest(img)
        disk = _make_disk_info(img, size_bytes=32 * 1000**3)

        with pytest.raises(disks.DiskRefusalError) as exc_info:
            disks.validate_target_disk(disk, [disk], _allow_sparse_file_for_tests=True)
        assert exc_info.value.rule == disks.RULE_MIN_SIZE
        assert _disk_digest(img) == before

        # N5 proof: skipping min_size passes validation.
        disks.validate_target_disk(
            disk,
            [disk],
            _allow_sparse_file_for_tests=True,
            _skip_checks_for_tests=frozenset({disks.RULE_MIN_SIZE}),
        )

    def test_refuses_existing_station_with_station_id_or_recordings_unless_wipe_and_serial(
        self, tmp_path: Path
    ) -> None:
        from _provision import disks

        sid = str(uuid.uuid4())
        disk_id_path = _create_station_gpt_disk(tmp_path / "st_id.img", station_id=sid)
        before_id = _disk_digest(disk_id_path)
        disk_id = _make_disk_info(disk_id_path, serial="CARD-ID-1")

        with pytest.raises(disks.DiskRefusalError) as exc_id:
            disks.validate_target_disk(disk_id, [disk_id], _allow_sparse_file_for_tests=True)
        assert exc_id.value.rule == disks.RULE_STATION_DATA
        assert _disk_digest(disk_id_path) == before_id

        # --wipe without matching serial still refuses.
        with pytest.raises(disks.DiskRefusalError) as exc_no_ser:
            disks.validate_target_disk(
                disk_id, [disk_id], wipe=True, _allow_sparse_file_for_tests=True
            )
        assert exc_no_ser.value.rule == disks.RULE_STATION_DATA

        # --wipe + matching serial accepts.
        disks.validate_target_disk(
            disk_id,
            [disk_id],
            wipe=True,
            confirmed_wipe_serial="CARD-ID-1",
            _allow_sparse_file_for_tests=True,
        )

        # Recordings alone (without station-id) also refused!
        disk_rec_path = _create_station_gpt_disk(
            tmp_path / "st_rec.img",
            recording_file=("silvasonic/recorder/mic0/2026-12-25.flac", b"fLaC-fake-audio"),
        )
        before_rec = _disk_digest(disk_rec_path)
        disk_rec = _make_disk_info(disk_rec_path, serial="CARD-REC-1")
        with pytest.raises(disks.DiskRefusalError) as exc_rec:
            disks.validate_target_disk(disk_rec, [disk_rec], _allow_sparse_file_for_tests=True)
        assert exc_rec.value.rule == disks.RULE_STATION_DATA
        assert _disk_digest(disk_rec_path) == before_rec

        # N5 proof: skipping station_data passes.
        disks.validate_target_disk(
            disk_rec,
            [disk_rec],
            _allow_sparse_file_for_tests=True,
            _skip_checks_for_tests=frozenset({disks.RULE_STATION_DATA}),
        )

        # M1c: resume with same station_id is STILL refused if recordings exist!
        disk_both_path = _create_station_gpt_disk(
            tmp_path / "st_both.img",
            station_id=sid,
            recording_file=("silvasonic/recorder/mic0/2026-12-25.flac", b"fLaC-audio"),
        )
        disk_both = _make_disk_info(disk_both_path, serial="CARD-BOTH-1")
        with pytest.raises(disks.DiskRefusalError) as exc_resume_rec:
            disks.validate_target_disk(
                disk_both,
                [disk_both],
                allow_resume_station_id=sid,
                _allow_sparse_file_for_tests=True,
            )
        assert exc_resume_rec.value.rule == disks.RULE_STATION_DATA

        # M1c: six-label disk whose data ext4 cannot be inspected is refused fail-closed!
        disk_corrupt_path = _create_station_gpt_disk(
            tmp_path / "st_corrupt.img",
            corrupt_data_fs=True,
        )
        disk_corrupt = _make_disk_info(disk_corrupt_path, serial="CARD-CORR-1")
        with pytest.raises(disks.DiskRefusalError) as exc_corrupt:
            disks.validate_target_disk(
                disk_corrupt, [disk_corrupt], _allow_sparse_file_for_tests=True
            )
        assert exc_corrupt.value.rule == disks.RULE_STATION_DATA
        # --wipe + matching serial accepts overwriting the corrupt 6-label disk.
        disks.validate_target_disk(
            disk_corrupt,
            [disk_corrupt],
            wipe=True,
            confirmed_wipe_serial="CARD-CORR-1",
            _allow_sparse_file_for_tests=True,
        )

    def test_m2_unreadable_device_and_io_error_probe_fail_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2 & L4 (D17b): EACCES or EIO in probe_existing_station_data fails closed."""
        import errno
        import os

        from _provision import disks
        from silvasonic_layout import table

        if os.geteuid() == 0:
            pytest.skip("requires unprivileged user for chmod(0) permission test")

        unreadable_path = _create_station_gpt_disk(
            tmp_path / "unreadable.img",
            station_id=str(uuid.uuid4()),
            recording_file=("silvasonic/recorder/mic0/seg.flac", b"fLaC"),
        )
        disk = _make_disk_info(unreadable_path, serial="CARD-UNREAD-1")
        unreadable_path.chmod(0)
        try:
            probe = disks.probe_existing_station_data(unreadable_path)
            assert probe.probe_error is not None
            with pytest.raises(disks.DiskRefusalError) as exc_perm:
                disks.validate_target_disk(disk, [disk], _allow_sparse_file_for_tests=True)
            assert exc_perm.value.rule == disks.RULE_STATION_DATA
        finally:
            unreadable_path.chmod(0o600)

        # D17b: real probe_existing_station_data catching OSError(EIO) must set
        # unreadable_io_error=True (never pass as blank) and refuse even with wipe=True.
        def _raise_eio(*_a: Any, **_kw: Any) -> Any:
            raise OSError(errno.EIO, "Input/output error")

        monkeypatch.setattr(table, "parse_gpt", _raise_eio)
        eio_probe = disks.probe_existing_station_data(unreadable_path)
        assert eio_probe.has_six_labels is False
        assert eio_probe.unreadable_io_error is True
        assert eio_probe.permission_denied is False
        assert eio_probe.probe_error is not None
        with pytest.raises(disks.DiskRefusalError) as exc_real_eio:
            disks.check_no_existing_station_data(
                disk,
                wipe=True,
                confirmed_wipe_serial="CARD-UNREAD-1",
                probe_fn=disks.probe_existing_station_data,
            )
        assert exc_real_eio.value.rule == disks.RULE_STATION_DATA

        # A probe raising OSError(EIO) directly must also refuse even when wipe=True + serial.
        def _eio_probe(_p: Path) -> Any:
            raise OSError(5, "Input/output error")

        with pytest.raises(disks.DiskRefusalError) as exc_eio:
            disks.check_no_existing_station_data(
                disk,
                wipe=True,
                confirmed_wipe_serial="CARD-UNREAD-1",
                probe_fn=_eio_probe,
            )
        assert exc_eio.value.rule == disks.RULE_STATION_DATA

    def test_l4_probe_finds_recording_nested_under_recorder_data_raw(self, tmp_path: Path) -> None:
        """Review 4 L4 (D21): probe recurses to silvasonic/recorder/<mic>/data/raw/."""
        from _provision import disks

        disk_path = _create_station_gpt_disk(
            tmp_path / "st_deep_rec.img",
            station_id=None,
            recording_file=("silvasonic/recorder/mic0/data/raw/seg.flac", b"fLaC"),
        )
        disk = _make_disk_info(disk_path, serial="CARD-DEEP-1")
        probe = disks.probe_existing_station_data(disk_path)
        assert probe.has_six_labels is True
        assert probe.station_id is None
        assert probe.has_recordings is True
        assert any(p.endswith("/mic0/data/raw/seg.flac") for p in probe.recording_samples)
        with pytest.raises(disks.DiskRefusalError) as exc_deep:
            disks.validate_target_disk(disk, [disk], _allow_sparse_file_for_tests=True)
        assert exc_deep.value.rule == disks.RULE_STATION_DATA

    def test_refuses_empty_or_duplicate_serial_unless_device_and_size_model_confirmed(
        self, tmp_path: Path
    ) -> None:
        from _provision import disks

        img1 = _make_sparse_file(tmp_path / "noser.img", 64 * 1000**3)
        disk_empty = _make_disk_info(img1, model="Generic Reader", serial="")

        with pytest.raises(disks.DiskRefusalError) as exc_empty:
            disks.validate_target_disk(disk_empty, [disk_empty], _allow_sparse_file_for_tests=True)
        assert exc_empty.value.rule == disks.RULE_SERIAL

        # D05b, D06b: wrong size + right model OR right size + wrong model must both refuse.
        with pytest.raises(disks.DiskRefusalError) as exc_bad_size:
            disks.validate_target_disk(
                disk_empty,
                [disk_empty],
                explicit_device=True,
                confirmed_model="Generic Reader",
                confirmed_size_gib="128.0",
                _allow_sparse_file_for_tests=True,
            )
        assert exc_bad_size.value.rule == disks.RULE_SERIAL

        with pytest.raises(disks.DiskRefusalError) as exc_bad_model:
            disks.validate_target_disk(
                disk_empty,
                [disk_empty],
                explicit_device=True,
                confirmed_model="Wrong Reader",
                confirmed_size_gib="59.6",
                _allow_sparse_file_for_tests=True,
            )
        assert exc_bad_model.value.rule == disks.RULE_SERIAL

        # --device + typed size & model accepts.
        disks.validate_target_disk(
            disk_empty,
            [disk_empty],
            explicit_device=True,
            confirmed_model="Generic Reader",
            confirmed_size_gib="59.6",
            _allow_sparse_file_for_tests=True,
        )

        # Duplicate serial across two present disks also refused unless --device + size & model.
        img2 = _make_sparse_file(tmp_path / "dup1.img", 64 * 1000**3)
        img3 = _make_sparse_file(tmp_path / "dup2.img", 64 * 1000**3)
        d_a = _make_disk_info(img2, name="sdb", model="Dual Reader", serial="SAME-SER")
        d_b = _make_disk_info(img3, name="sdc", model="Dual Reader", serial="SAME-SER")
        with pytest.raises(disks.DiskRefusalError) as exc_dup:
            disks.validate_target_disk(d_a, [d_a, d_b], _allow_sparse_file_for_tests=True)
        assert exc_dup.value.rule == disks.RULE_SERIAL

        disks.validate_target_disk(
            d_a,
            [d_a, d_b],
            explicit_device=True,
            confirmed_model="Dual Reader",
            confirmed_size_gib="59.6",
            _allow_sparse_file_for_tests=True,
        )

        # N5 proof: skipping RULE_SERIAL alone passes without size/model override.
        disks.validate_target_disk(
            disk_empty,
            [disk_empty],
            _allow_sparse_file_for_tests=True,
            _skip_checks_for_tests=frozenset({disks.RULE_SERIAL}),
        )

    def test_refuses_partition_loop_dm_and_symlink_swap_one_each(self, tmp_path: Path) -> None:
        from _provision import disks

        img = _make_sparse_file(tmp_path / "target.img", 64 * 1000**3)

        # 1. Partition node
        part = _make_disk_info(img, name="sdb1", disk_type="part")
        with pytest.raises(disks.DiskRefusalError) as e_part:
            disks.validate_target_disk(part, [part], _allow_sparse_file_for_tests=True)
        assert e_part.value.rule == disks.RULE_NODE_TYPE

        # 2. Loop device (refused outside tests' sparse switch; also refused as loop type!)
        loop = _make_disk_info(img, name="loop0", disk_type="loop")
        with pytest.raises(disks.DiskRefusalError) as e_loop:
            disks.validate_target_disk(loop, [loop], _allow_sparse_file_for_tests=False)
        assert e_loop.value.rule == disks.RULE_NODE_TYPE
        with pytest.raises(disks.DiskRefusalError) as e_loop2:
            disks.validate_target_disk(loop, [loop], _allow_sparse_file_for_tests=True)
        assert e_loop2.value.rule == disks.RULE_NODE_TYPE

        # 3. Device-mapper node
        dm = _make_disk_info(img, name="dm-0", disk_type="dm")
        with pytest.raises(disks.DiskRefusalError) as e_dm:
            disks.validate_target_disk(dm, [dm], _allow_sparse_file_for_tests=True)
        assert e_dm.value.rule == disks.RULE_NODE_TYPE

        # 4. Regular sparse file refused when _allow_sparse_file_for_tests=False
        reg = _make_disk_info(img, name="sdb", disk_type="disk", is_block_device=False)
        with pytest.raises(disks.DiskRefusalError) as e_reg:
            disks.validate_target_disk(reg, [reg], _allow_sparse_file_for_tests=False)
        assert e_reg.value.rule == disks.RULE_NODE_TYPE

        # 5. Symlink changing target between check and open
        other = _make_sparse_file(tmp_path / "other.img", 64 * 1000**3)
        link = tmp_path / "dev-link"
        link.symlink_to(img)
        disk_link = _make_disk_info(link, real_path=img, is_symlink=True)
        # Swap symlink to point to a different file!
        link.unlink()
        link.symlink_to(other)
        with pytest.raises(disks.DiskRefusalError) as e_sym:
            disks.verify_symlink_unchanged(
                link, expected_real_path=str(img.resolve()), expected_st_ino=img.stat().st_ino
            )
        assert e_sym.value.rule == disks.RULE_NODE_TYPE
        assert disk_link.is_symlink is True

        # 6. Realistic lsblk partition child resolved via resolve_device_disk -> refused (M1c).
        part_child = disks.DiskChild(
            path="/dev/sdb1",
            name="sdb1",
            node_type="part",
            fstype="vfat",
            mountpoints=(),
            is_swap=False,
        )
        parent_disk = _make_disk_info(img, name="sdb", children=(part_child,))
        with pytest.raises(disks.DiskRefusalError) as e_child_part:
            disks.resolve_device_disk(Path("/dev/sdb1"), [parent_disk])
        assert e_child_part.value.rule == disks.RULE_NODE_TYPE

        # N5 proof: skipping RULE_NODE_TYPE alone passes validation for a partition node.
        disks.validate_target_disk(
            part,
            [part],
            _allow_sparse_file_for_tests=True,
            _skip_checks_for_tests=frozenset({disks.RULE_NODE_TYPE}),
        )


class TestSizeFiguresAndRpiboot:
    """ADR-0057 §2.4 real size figures and R9 rpiboot call."""

    def test_size_figures_match_adr_0057_table(self) -> None:
        from _provision import disks

        # 64 GB, 128 GB, 256 GB, 1 TB nominal sizes: every column of ADR-0057 §2.4 (L3).
        expected = [
            (
                64 * 1000**3,
                59.6,
                34.1,
                33.5,
                (2.5, 3.4),
                (1.3, 1.7),
                (0.3, 0.4),
                (0.2, 0.3),
            ),
            (
                128 * 1000**3,
                119.2,
                93.7,
                92.8,
                (7.9, 10.3),
                (3.9, 5.1),
                (0.9, 1.1),
                (0.7, 0.9),
            ),
            (
                256 * 1000**3,
                238.4,
                212.9,
                211.0,
                (18.6, 24.1),
                (9.3, 12.0),
                (2.1, 2.7),
                (1.7, 2.2),
            ),
            (
                1000 * 1000**3,
                931.3,
                905.8,
                901.1,
                (81.1, 104.4),
                (40.5, 52.2),
                (9.0, 11.6),
                (7.4, 9.5),
            ),
        ]
        for size_bytes, med, data_g, writ, mono, stereo, ultra, ultra_st in expected:
            figs = disks.compute_size_figures(size_bytes)
            assert figs.medium_gib == med
            assert figs.data_gib == data_g
            assert figs.writable_gib == writ
            assert (figs.mono_48k.days_70, figs.mono_48k.days_90) == mono
            assert (figs.stereo_48k.days_70, figs.stereo_48k.days_90) == stereo
            assert (figs.ultrasonic.days_70, figs.ultrasonic.days_90) == ultra
            assert (
                figs.ultrasonic_and_stereo.days_70,
                figs.ultrasonic_and_stereo.days_90,
            ) == ultra_st
            rendered = disks.format_size_figures_table(figs)
            assert "48 kHz mono" in rendered
            assert "Ultrasonic" in rendered

    def test_rpiboot_gadget_discovery_and_invocation(self, tmp_path: Path) -> None:
        from _provision import disks

        fake_bin = tmp_path / "prefix" / "bin" / "rpiboot"
        fake_bin.parent.mkdir(parents=True)
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        gadget = tmp_path / "prefix" / "share" / "rpiboot" / disks.RPIBOOT_GADGET
        gadget.mkdir(parents=True)

        assert disks.find_rpiboot_gadget(fake_bin) == gadget

        # Missing gadget raises RpibootError
        missing_bin = tmp_path / "empty" / "bin" / "rpiboot"
        missing_bin.parent.mkdir(parents=True)
        missing_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        with pytest.raises(disks.RpibootError):
            disks.find_rpiboot_gadget(missing_bin)

        # Successful invocation passes exact sudo timeout rpiboot -d <gadget>
        seen_cmds: list[list[str]] = []

        def _ok_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            seen_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        disks.boot_rpiboot_usb_disk_mode(str(fake_bin), gadget, timeout_s=90, runner=_ok_runner)
        assert seen_cmds == [["sudo", "timeout", "90", str(fake_bin), "-v", "-d", str(gadget)]]

        # Timeout (exit 124) raises clear RpibootError
        def _timeout_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 124, b"", b"")

        with pytest.raises(disks.RpibootError, match=r"USB-C|did not finish"):
            disks.boot_rpiboot_usb_disk_mode(
                str(fake_bin), gadget, timeout_s=90, runner=_timeout_runner
            )

        # Non-zero exit raises RpibootError
        def _fail_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 2, b"", b"boom")

        with pytest.raises(disks.RpibootError, match="exit code 2"):
            disks.boot_rpiboot_usb_disk_mode(
                str(fake_bin), gadget, timeout_s=90, runner=_fail_runner
            )

    def test_r3_l4_non_512_logical_sector_disk_refused_in_parent_and_child(
        self, tmp_path: Path
    ) -> None:
        """Review 3 L4: parse lsblk LOG-SEC and refuse 4096-byte logical sectors in parent/child."""
        from _provision import disks, writer_child

        payload = json.dumps(
            {
                "blockdevices": [
                    {
                        "name": "/dev/sdb",
                        "path": "/dev/sdb",
                        "size": 256 * 10**9,
                        "tran": "usb",
                        "rm": True,
                        "type": "disk",
                        "model": "NVMe 4Kn Enclosure",
                        "serial": "NVME-4KN-1",
                        "mountpoints": [],
                        "fstype": None,
                        "log-sec": 4096,
                    }
                ]
            }
        )
        parsed = disks.parse_lsblk_disks(payload)
        assert len(parsed) == 1
        assert parsed[0].logical_sector_size == 4096

        # Parent validation refuses 4096-byte logical sectors.
        with pytest.raises(disks.DiskRefusalError, match="4096") as exc_parent:
            disks.validate_target_disk(parsed[0], parsed)
        assert exc_parent.value.rule == disks.RULE_NODE_TYPE

        # Child independently refuses a 4096-byte logical sector disk (leaving sparse file intact).
        sparse = _make_sparse_file(tmp_path / "disk_4kn.raw", 64 * 10**9)
        before_fp = _disk_digest(sparse)
        st = sparse.stat()
        disk_4kn = disks.DiskInfo(
            name="sdb",
            path=str(sparse),
            real_path=str(sparse.resolve()),
            size_bytes=st.st_size,
            tran="usb",
            removable=True,
            disk_type="disk",
            model="NVMe 4Kn Enclosure",
            serial="NVME-4KN-1",
            st_rdev=st.st_rdev,
            st_ino=st.st_ino,
            is_block_device=False,
            is_regular_file=True,
            logical_sector_size=4096,
        )
        plan = writer_child.WritePlan(
            device_path=str(sparse),
            expected_real_path=str(sparse.resolve()),
            expected_model=disk_4kn.model,
            expected_serial=disk_4kn.serial,
            expected_size_bytes=disk_4kn.size_bytes,
            expected_st_rdev=disk_4kn.st_rdev,
            expected_st_ino=disk_4kn.st_ino,
            boot_img_path=str(tmp_path / "boot.img"),
            boot_size_bytes=4096,
            boot_sha256="0" * 64,
            root_img_path=str(tmp_path / "root.img"),
            root_size_bytes=4096,
            root_sha256="0" * 64,
            bootsel_dir=str(tmp_path),
            data_dir=str(tmp_path),
            data_manifest=(),
            readback_files=(),
        )
        with pytest.raises(disks.DiskRefusalError, match="4096") as exc_child:
            writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [disk_4kn],
                _allow_sparse_file_for_tests=True,
            )
        assert exc_child.value.rule == disks.RULE_NODE_TYPE
        assert _disk_digest(sparse) == before_fp
        sparse.unlink(missing_ok=True)

    def test_p2_card_put_into_an_attached_empty_reader_is_a_new_disk(self) -> None:
        """Review 4 L1 (Probe P2) & D15: size-0 reader ignored in before and after."""
        from _provision import disks

        def _reader(size: int) -> disks.DiskInfo:
            return disks.DiskInfo(
                name="/dev/sdb",
                path="/dev/sdb",
                real_path="/dev/sdb",
                size_bytes=size,
                tran="usb",
                removable=True,
                disk_type="disk",
                model="Card Reader",
                serial="READER-0001",
            )

        found = disks.find_new_disks([_reader(0)], [_reader(64 * 1000**3)])
        assert [d.path for d in found] == ["/dev/sdb"]
        # D15: an empty size-0 disk appearing in after is NOT a usable medium.
        assert disks.find_new_disks([], [_reader(0)]) == []

    def test_m1_wait_for_new_disk_returns_latest_poll_after_settle(self) -> None:
        """Review 4 M1 & D24: wait_for_new_disk settles and returns latest poll DiskInfo."""
        from _provision import disks

        first_sighting = disks.DiskInfo(
            name="/dev/sdb",
            path="/dev/sdb",
            real_path="/dev/sdb",
            size_bytes=64 * 1000**3,
            tran="usb",
            removable=True,
            disk_type="disk",
            model="Card Reader",
            serial="READER-0002",
        )
        mounted_later = disks.DiskInfo(
            name="/dev/sdb",
            path="/dev/sdb",
            real_path="/dev/sdb",
            size_bytes=64 * 1000**3,
            tran="usb",
            removable=True,
            disk_type="disk",
            model="Card Reader",
            serial="READER-0002",
            children=(
                disks.DiskChild(
                    path="/dev/sdb1",
                    name="sdb1",
                    node_type="part",
                    fstype="exfat",
                    mountpoints=("/run/media/op/SDCARD",),
                    is_swap=False,
                ),
            ),
        )
        clock = {"t": 0.0}
        reads = {"n": 0}

        def _facts() -> list[disks.DiskInfo]:
            reads["n"] += 1
            return [first_sighting] if reads["n"] == 1 else [mounted_later]

        def _sleep(dt: float) -> None:
            clock["t"] += dt

        result = disks.wait_for_new_disk(
            [],
            facts_reader=_facts,
            timeout_s=10.0,
            settle_s=3.0,
            poll_interval_s=0.5,
            monotonic=lambda: clock["t"],
            sleep_fn=_sleep,
        )
        assert len(result) == 1
        assert result[0].desktop_mountpoints() == ("/run/media/op/SDCARD",)
        assert clock["t"] >= 3.0


class TestProvisionUnitSafetyGuard:
    """R11: autouse fixture blocks real privileged tools and /dev block-device opens."""

    @pytest.mark.parametrize("tool", ["sudo", "umount", "udisksctl", "rpiboot", "blockdev"])
    def test_r11_blocks_real_privileged_tool_calls(self, tool: str) -> None:
        with pytest.raises(AssertionError, match="privileged tool"):
            subprocess.run([f"/nonexistent/r11/{tool}", "--version"], check=False)

    def test_r11_blocks_dev_block_device_opens_and_allows_safe_dev_paths(self) -> None:
        import os

        fake_blk = "/dev/silvasonic-r11-nonexistent"
        with pytest.raises(AssertionError, match="/dev"):
            os.open(fake_blk, os.O_RDONLY)
        with pytest.raises(AssertionError, match="/dev"), open(fake_blk, "rb"):
            pass
        with pytest.raises(AssertionError, match="/dev"), Path(fake_blk).open("rb"):
            pass

        # Non-block safe /dev paths remain usable (e.g. /dev/null and /dev/shm).
        with Path("/dev/null").open("rb") as fh:
            assert fh.read() == b""
        fd = os.open("/dev/null", os.O_RDONLY)
        os.close(fd)


class TestStationProbeFailClosedR2:
    """R2 (M2): only ext2_lookup not-found counts as absent; any other reader error refuses."""

    @staticmethod
    def _corrupt_ext4_dir_block(disk_path: Path, dir_path: str) -> None:
        from silvasonic_layout import table

        data_part = next(p for p in table.parse_gpt(disk_path).partitions if p.label == "data")
        offset = data_part.start_lba * 512
        target = f"{disk_path}?offset={offset}"
        blk_proc = subprocess.run(
            ["debugfs", "-R", f"blocks {dir_path}", target],
            capture_output=True,
            text=True,
            check=True,
        )
        blk = int(blk_proc.stdout.split()[0])
        stats_proc = subprocess.run(
            ["debugfs", "-R", "stats -h", target],
            capture_output=True,
            text=True,
            check=True,
        )
        bs = int(
            next(line for line in stats_proc.stdout.splitlines() if "Block size" in line).split()[
                -1
            ]
        )
        with disk_path.open("r+b") as fh:
            fh.seek(offset + blk * bs)
            fh.write(b"\xff" * bs)

    def test_r2_station_with_damaged_root_directory_is_refused(self, tmp_path: Path) -> None:
        from _provision import disks

        sid = "0197a000-0000-7000-8000-000000000001"
        disk_path = _create_station_gpt_disk(
            tmp_path / "damaged_root.raw",
            station_id=sid,
            recording_file=("silvasonic/recorder/mic0/data/raw/seg.flac", b"fLaC"),
        )
        healthy = disks.probe_existing_station_data(disk_path)
        assert healthy.station_id == sid
        assert healthy.has_recordings is True
        assert healthy.probe_error is None

        self._corrupt_ext4_dir_block(disk_path, "/")
        damaged = disks.probe_existing_station_data(disk_path)
        assert damaged.has_six_labels is True
        assert damaged.probe_error is not None

        disk = _make_disk_info(disk_path)
        summary = disks.summarize_disk_contents(disk, damaged)
        assert "empty data partition" not in summary
        with pytest.raises(disks.DiskRefusalError) as exc_info:
            disks.check_no_existing_station_data(disk)
        assert exc_info.value.rule == disks.RULE_STATION_DATA

    def test_r2_station_with_damaged_identity_directory_is_refused(self, tmp_path: Path) -> None:
        from _provision import disks

        sid = "0197a000-0000-7000-8000-000000000002"
        disk_path = _create_station_gpt_disk(
            tmp_path / "damaged_identity.raw",
            station_id=sid,
        )
        healthy = disks.probe_existing_station_data(disk_path)
        assert healthy.station_id == sid
        assert healthy.probe_error is None

        self._corrupt_ext4_dir_block(disk_path, "/identity")
        damaged = disks.probe_existing_station_data(disk_path)
        assert damaged.has_six_labels is True
        assert damaged.probe_error is not None

        disk = _make_disk_info(disk_path)
        with pytest.raises(disks.DiskRefusalError) as exc_info:
            disks.check_no_existing_station_data(disk)
        assert exc_info.value.rule == disks.RULE_STATION_DATA

    def test_r2_station_probe_refuses_when_reader_fails_to_start(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from _provision import disks

        disk_path = _create_station_gpt_disk(tmp_path / "reader_fail.raw")
        disk = _make_disk_info(disk_path)

        # Healthy empty station partition has no probe_error and is accepted.
        ok_probe = disks.probe_existing_station_data(disk_path)
        assert ok_probe.has_six_labels is True
        assert ok_probe.probe_error is None
        disks.check_no_existing_station_data(disk)

        # Case 1: debugfs missing from PATH -> probe_error and DiskRefusalError without --wipe.
        monkeypatch.setattr(disks.shutil, "which", lambda _name: None)
        missing_probe = disks.probe_existing_station_data(disk_path)
        assert missing_probe.has_six_labels is True
        assert missing_probe.probe_error is not None
        with pytest.raises(disks.DiskRefusalError) as exc_missing:
            disks.check_no_existing_station_data(disk)
        assert exc_missing.value.rule == disks.RULE_STATION_DATA

        # Case 2: debugfs binary exists but fails to start (OSError) -> probe_error + refusal.
        monkeypatch.undo()

        def _boom(*_a: Any, **_kw: Any) -> Any:
            raise OSError("cannot execute debugfs")

        monkeypatch.setattr(disks, "run_clean_subprocess", _boom)
        exec_probe = disks.probe_existing_station_data(disk_path)
        assert exec_probe.has_six_labels is True
        assert exec_probe.probe_error is not None
        with pytest.raises(disks.DiskRefusalError) as exc_exec:
            disks.check_no_existing_station_data(disk)
        assert exc_exec.value.rule == disks.RULE_STATION_DATA

    def test_r1_lsblk_and_sysfs_diskseq_parse_label_size_and_sequence_number(
        self, tmp_path: Path
    ) -> None:
        """R1 (M1): parse_lsblk_disks extracts partition label/size and sysfs diskseq."""
        from _provision import disks

        sys_block = tmp_path / "sys_block"
        (sys_block / "sdb").mkdir(parents=True)
        (sys_block / "sdb" / "diskseq").write_text("42\n", encoding="ascii")
        assert disks.read_sysfs_diskseq("/dev/sdb", sys_block_root=sys_block) == 42
        assert disks.read_sysfs_diskseq("sdb", sys_block_root=sys_block) == 42
        assert disks.read_sysfs_diskseq("sdc", sys_block_root=sys_block) is None

        payload = json.dumps(
            {
                "blockdevices": [
                    {
                        "name": "/dev/sdb",
                        "path": "/dev/sdb",
                        "size": 64 * 1000**3,
                        "tran": "usb",
                        "rm": True,
                        "type": "disk",
                        "model": "USB Card Reader",
                        "serial": "RDR-1",
                        "mountpoints": [],
                        "fstype": None,
                        "log-sec": 512,
                        "children": [
                            {
                                "name": "/dev/sdb1",
                                "path": "/dev/sdb1",
                                "size": 63 * 1000**3,
                                "type": "part",
                                "fstype": "exfat",
                                "label": "HOLIDAY",
                                "partlabel": "Microsoft basic data",
                                "mountpoints": ["/run/media/op/HOLIDAY"],
                            }
                        ],
                    }
                ]
            }
        )
        parsed = disks.parse_lsblk_disks(
            payload,
            diskseq_fn=lambda name: disks.read_sysfs_diskseq(name, sys_block_root=sys_block),
        )
        assert len(parsed) == 1
        d = parsed[0]
        assert d.diskseq == 42
        assert len(d.children) == 1
        c = d.children[0]
        assert c.fstype == "exfat"
        assert c.label == "HOLIDAY"
        assert c.partlabel == "Microsoft basic data"
        assert c.size_bytes == 63 * 1000**3
        assert c.mountpoints == ("/run/media/op/HOLIDAY",)
        # Round-trip through to_dict / from_dict preserves diskseq, label, partlabel, size_bytes.
        rt = disks.DiskInfo.from_dict(d.to_dict())
        assert rt == d

    @pytest.mark.parametrize(
        "dir_path",
        [
            "/silvasonic",
            "/silvasonic/recorder",
            "/silvasonic/recorder/mic0",
            "/silvasonic/recorder/mic0/data",
            "/silvasonic/recorder/mic0/data/raw",
        ],
    )
    def test_pv4t_r4_damaged_recordings_directory_without_station_id_is_refused(
        self, tmp_path: Path, dir_path: str
    ) -> None:
        """R4 (L4, probe p5): damaged directory below recordings without station-id is refused."""
        from _provision import disks

        disk_path = _create_station_gpt_disk(
            tmp_path / "damaged_rec_no_id.raw",
            station_id=None,
            recording_file=("silvasonic/recorder/mic0/data/raw/seg.flac", b"fLaC"),
        )
        healthy = disks.probe_existing_station_data(disk_path)
        assert healthy.station_id is None
        assert healthy.has_recordings is True
        assert healthy.probe_error is None

        self._corrupt_ext4_dir_block(disk_path, dir_path)
        damaged = disks.probe_existing_station_data(disk_path)
        assert damaged.has_six_labels is True
        assert damaged.station_id is None
        assert damaged.probe_error is not None

        with pytest.raises(disks.DiskRefusalError) as exc_info:
            disks.check_no_existing_station_data(_make_disk_info(disk_path))
        assert exc_info.value.rule == disks.RULE_STATION_DATA
