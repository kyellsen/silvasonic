"""Unit tests for slot boot interface, autoboot.txt, guard table, and systemd units.

Covers ADR-0044 §5.2, §5.4, §5.5 and brief requirements R4, R5, R7.
"""

from __future__ import annotations

import itertools
import os
import shutil
import struct
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SLOT_ROOT = ROOT / "deploy" / "slot"
SLOT_LIB = SLOT_ROOT / "usr" / "local" / "libexec"
SLOT_UNITS_DIR = SLOT_ROOT / "etc" / "systemd" / "system"
NATIVE_SYSTEMD_DIR = ROOT / "deploy" / "native" / "systemd"
STAGE2_SYSTEMD_DIR = ROOT / "deploy" / "native" / "stage2" / "systemd"

if str(SLOT_LIB) not in sys.path:
    sys.path.insert(0, str(SLOT_LIB))


def _load_slot_pkg() -> Any:
    import silvasonic_slot

    return silvasonic_slot


def _parse_unit_text(text: str) -> dict[str, dict[str, list[str]]]:
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            sec_name = line[1:-1].strip()
            current = sections.setdefault(sec_name, {})
            continue
        if current is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        current.setdefault(key.strip(), []).append(value.strip())
    return sections


def _tokens(parsed: dict[str, dict[str, list[str]]], section: str, key: str) -> list[str]:
    out: list[str] = []
    for val in parsed.get(section, {}).get(key, ()):
        out.extend(val.split())
    return out


def _assert_no_switcher_unit_before_recorder(unit_dirs: tuple[Path, ...]) -> None:
    """Prove no switcher unit is ordered before or required by a Recorder (ADR-0056 rule 3)."""
    unit_files: list[tuple[str, Path]] = []
    for directory in unit_dirs:
        if not directory.is_dir():
            continue
        for entry in sorted(directory.iterdir()):
            if entry.is_file() and entry.suffix in (".service", ".timer", ".target", ".slice"):
                unit_files.append((entry.name, entry))
            elif entry.is_dir() and entry.name.endswith(".d"):
                base_name = entry.name[:-2]
                for conf in sorted(entry.glob("*.conf")):
                    unit_files.append((base_name, conf))

    # Build graph of "X starts after or depends on Y" (edge X -> Y).
    depends_or_after: dict[str, set[str]] = defaultdict(set)
    forward_keys = (
        "After",
        "Requires",
        "Requisite",
        "Wants",
        "BindsTo",
        "PartOf",
        "Upholds",
        "OnFailure",
    )
    for name, path in unit_files:
        parsed = _parse_unit_text(path.read_text(encoding="utf-8"))
        for key in forward_keys:
            for target in _tokens(parsed, "Unit", key):
                depends_or_after[name].add(target)
        for target in _tokens(parsed, "Service", "Slice"):
            depends_or_after[name].add(target)
        for target in _tokens(parsed, "Unit", "Before"):
            depends_or_after[target].add(name)
        for key in ("RequiredBy", "WantedBy", "UpheldBy"):
            for target in _tokens(parsed, "Install", key):
                depends_or_after[target].add(name)

    def _reachable(start: str) -> set[str]:
        seen: set[str] = set()
        stack = [start]
        while stack:
            cur = stack.pop()
            for nxt in depends_or_after.get(cur, ()):
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return seen

    switcher_units = {
        "silvasonic-slot-guard.service",
        "silvasonic-slot-confirm.service",
        "silvasonic-slot-deadline.timer",
        "silvasonic-slot-deadline.service",
        "silvasonic-slot-outer-deadline.timer",
        "silvasonic-slot-outer-deadline.service",
    }
    loaded_names = {name for name, _ in unit_files}
    missing = sorted(switcher_units - loaded_names)
    assert not missing, f"Switcher units missing from proof inputs: {missing}"

    for rec_root in ("silvasonic-recorder@.service", "silvasonic-capture.slice"):
        chain = _reachable(rec_root)
        overlap = sorted(chain & switcher_units)
        assert not overlap, f"{rec_root} depends on or is ordered after switcher units: {overlap}"


def _make_fat32_image_with_autoboot(tmp_path: Path, content: bytes) -> Path:
    """Create a real 33 MiB FAT32 image with ``mkfs.vfat`` and write ``autoboot.txt``."""
    img = tmp_path / "bootsel.fat32.img"
    # FAT32 requires >= 65525 clusters (~33 MiB at 512 B sectors).
    with img.open("wb") as fh:
        fh.truncate(33 * 1024 * 1024)
    subprocess.run(
        ["mkfs.vfat", "-F", "32", "-n", "BOOTSEL", str(img)],
        check=True,
        capture_output=True,
    )
    src = tmp_path / "autoboot.txt.init"
    src.write_bytes(content)
    subprocess.run(
        ["mcopy", "-i", str(img), str(src), "::/autoboot.txt"],
        check=True,
        capture_output=True,
    )
    return img


def _diff_sectors(before: bytes, after: bytes, *, sector_size: int = 512) -> list[int]:
    assert len(before) == len(after)
    assert len(before) % sector_size == 0
    changed: list[int] = []
    for idx in range(0, len(before), sector_size):
        if before[idx : idx + sector_size] != after[idx : idx + sector_size]:
            changed.append(idx // sector_size)
    return changed


@pytest.mark.unit
class TestAutobootInPlace:
    """R4: autoboot.txt equal lengths, in-place write, and single-sector FAT32 proof."""

    def test_both_contents_have_equal_length_and_parse_roundtrip(self) -> None:
        pkg = _load_slot_pkg()
        content_a = pkg.autoboot.autoboot_content_for_slot("a")
        content_b = pkg.autoboot.autoboot_content_for_slot("b")
        assert len(content_a) == len(content_b)
        assert len(content_a) <= 512
        assert content_a == (
            b"[all]\ntryboot_a_b=1\nboot_partition=3\n[tryboot]\nboot_partition=4\n"
        )
        assert content_b == (
            b"[all]\ntryboot_a_b=1\nboot_partition=4\n[tryboot]\nboot_partition=3\n"
        )
        assert pkg.autoboot.parse_autoboot_bytes(content_a) == "a"
        assert pkg.autoboot.parse_autoboot_bytes(content_b) == "b"
        assert pkg.autoboot.parse_autoboot_bytes(b"") is None
        assert pkg.autoboot.parse_autoboot_bytes(b"garbage") is None
        assert pkg.autoboot.parse_autoboot_bytes(content_a + b"\n") is None

    def test_in_place_file_write_preserves_inode_size_and_creates_no_temp_file(
        self, tmp_path: Path
    ) -> None:
        pkg = _load_slot_pkg()
        target = tmp_path / "autoboot.txt"
        target.write_bytes(pkg.autoboot.autoboot_content_for_slot("a"))
        before_st = os.lstat(target)

        pkg.autoboot.write_autoboot_in_place(target, "b")

        after_st = os.lstat(target)
        assert after_st.st_ino == before_st.st_ino
        assert after_st.st_size == before_st.st_size
        assert target.read_bytes() == pkg.autoboot.autoboot_content_for_slot("b")
        assert sorted(p.name for p in tmp_path.iterdir()) == ["autoboot.txt"]

    def test_commit_changes_exactly_one_sector_on_real_mkfs_vfat_image(
        self, tmp_path: Path
    ) -> None:
        pkg = _load_slot_pkg()
        content_a = pkg.autoboot.autoboot_content_for_slot("a")
        content_b = pkg.autoboot.autoboot_content_for_slot("b")
        img = _make_fat32_image_with_autoboot(tmp_path, content_a)

        before_bytes = img.read_bytes()
        pkg.autoboot.write_autoboot_fat_image_in_place(img, "b")
        after_bytes = img.read_bytes()

        changed_sectors = _diff_sectors(before_bytes, after_bytes)
        assert len(changed_sectors) == 1, (
            f"Expected exactly 1 changed 512-byte sector, got {len(changed_sectors)}: "
            f"{changed_sectors}"
        )

        # Read back with mcopy and validate filesystem integrity with fsck.vfat.
        read_back = subprocess.run(
            ["mcopy", "-i", str(img), "::/autoboot.txt", "-"],
            check=True,
            capture_output=True,
        ).stdout
        assert read_back == content_b

        fsck = subprocess.run(
            ["fsck.vfat", "-n", str(img)],
            capture_output=True,
            check=False,
        )
        assert fsck.returncode == 0, fsck.stdout.decode("utf-8", "replace")

        # Round-trip back to slot a changes the exact same single sector.
        before_rt = after_bytes
        pkg.autoboot.write_autoboot_fat_image_in_place(img, "a")
        after_rt = img.read_bytes()
        assert _diff_sectors(before_rt, after_rt) == changed_sectors
        assert after_rt == before_bytes

    def test_f9_pi5_firmware_backend_commit_changes_exactly_one_sector_on_real_fat32(
        self, tmp_path: Path
    ) -> None:
        """F9: real Pi5FirmwareBootBackend.commit() changes exactly 1 sector on a FAT32 image."""
        pkg = _load_slot_pkg()
        content_a = pkg.autoboot.autoboot_content_for_slot("a")
        content_b = pkg.autoboot.autoboot_content_for_slot("b")
        fat_img = _make_fat32_image_with_autoboot(tmp_path, content_a)

        dt_root = tmp_path / "dt"
        dt_boot = dt_root / "chosen" / "bootloader"
        dt_boot.mkdir(parents=True)
        (dt_boot / "partition").write_bytes(struct.pack(">I", 4))
        (dt_boot / "tryboot").write_bytes(struct.pack(">I", 0))

        backend = pkg.boot.Pi5FirmwareBootBackend(
            device_tree_root=dt_root,
            bootsel_device=fat_img,
            mountpoint=tmp_path / "unused-mnt",
            manage_mounts=True,
        )
        assert backend.default_slot() == "a"

        # Non-trial boot: commit MUST refuse and touch 0 sectors.
        before = fat_img.read_bytes()
        with pytest.raises(pkg.boot.BootBackendError):
            backend.commit("b")
        assert fat_img.read_bytes() == before

        # Trial boot on slot b: real Pi5FirmwareBootBackend.commit("b") touches exactly 1 sector.
        (dt_boot / "tryboot").write_bytes(struct.pack(">I", 1))
        backend.commit("b")
        after = fat_img.read_bytes()

        changed = _diff_sectors(before, after)
        assert len(changed) == 1, f"Pi5FirmwareBootBackend.commit changed {len(changed)} sectors"
        assert backend.default_slot() == "b"

        read_back = subprocess.run(
            ["mcopy", "-i", str(fat_img), "::/autoboot.txt", "-"],
            check=True,
            capture_output=True,
        ).stdout
        assert read_back == content_b
        fsck = subprocess.run(["fsck.vfat", "-n", str(fat_img)], capture_output=True, check=False)
        assert fsck.returncode == 0, fsck.stdout.decode("utf-8", "replace")

    def test_r3_f1_pi5_commit_follows_udev_by_partlabel_symlink(self, tmp_path: Path) -> None:
        """Review 3 F1: commit must follow udev /dev/disk/by-partlabel/bootsel symlink."""
        pkg = _load_slot_pkg()
        content_a = pkg.autoboot.autoboot_content_for_slot("a")
        content_b = pkg.autoboot.autoboot_content_for_slot("b")
        fat_img = _make_fat32_image_with_autoboot(tmp_path, content_a)

        by_partlabel = tmp_path / "by-partlabel"
        by_partlabel.mkdir()
        bootsel_link = by_partlabel / "bootsel"
        bootsel_link.symlink_to(fat_img)

        dt_root = tmp_path / "dt"
        dt_boot = dt_root / "chosen" / "bootloader"
        dt_boot.mkdir(parents=True)
        (dt_boot / "partition").write_bytes(struct.pack(">I", 4))
        (dt_boot / "tryboot").write_bytes(struct.pack(">I", 1))

        backend = pkg.boot.Pi5FirmwareBootBackend(
            device_tree_root=dt_root,
            bootsel_device=bootsel_link,
            mountpoint=tmp_path / "unused-mnt",
            manage_mounts=True,
        )
        assert backend.default_slot() == "a"
        before = fat_img.read_bytes()
        backend.commit("b")
        after = fat_img.read_bytes()
        assert len(_diff_sectors(before, after)) == 1
        assert backend.default_slot() == "b"
        read_back = subprocess.run(
            ["mcopy", "-i", str(fat_img), "::/autoboot.txt", "-"],
            check=True,
            capture_output=True,
        ).stdout
        assert read_back == content_b

    def test_seeded_fault_non_in_place_fat_write_changes_more_than_one_sector(
        self, tmp_path: Path
    ) -> None:
        """Negative control: replacing via mcopy -o mutates directory/FAT beyond 1 sector."""
        pkg = _load_slot_pkg()
        img = _make_fat32_image_with_autoboot(tmp_path, pkg.autoboot.autoboot_content_for_slot("a"))
        before_bytes = img.read_bytes()

        # Simulate a non-in-place delete + create (what atomic temp+rename does on FAT).
        new_file = tmp_path / "autoboot.new"
        new_file.write_bytes(pkg.autoboot.autoboot_content_for_slot("b"))
        subprocess.run(["mdel", "-i", str(img), "::/autoboot.txt"], check=True, capture_output=True)
        subprocess.run(
            ["mcopy", "-i", str(img), str(new_file), "::/autoboot.txt"],
            check=True,
            capture_output=True,
        )
        after_bytes = img.read_bytes()

        changed_sectors = _diff_sectors(before_bytes, after_bytes)
        assert len(changed_sectors) > 1


@pytest.mark.unit
class TestBootBackend:
    """R7 & R4: big-endian DT binary parsing, Pi5 firmware backend, and FakeBootBackend."""

    @pytest.mark.parametrize(
        ("partition_num", "tryboot_num", "expected_slot", "expected_trial"),
        [
            (3, 0, "a", False),
            (3, 1, "a", True),
            (4, 0, "b", False),
            (4, 1, "b", True),
        ],
    )
    def test_device_tree_reads_big_endian_binary_u32(
        self,
        tmp_path: Path,
        partition_num: int,
        tryboot_num: int,
        expected_slot: str,
        expected_trial: bool,
    ) -> None:
        pkg = _load_slot_pkg()
        dt_boot = tmp_path / "chosen" / "bootloader"
        dt_boot.mkdir(parents=True)
        (dt_boot / "partition").write_bytes(struct.pack(">I", partition_num))
        (dt_boot / "tryboot").write_bytes(struct.pack(">I", tryboot_num))

        info = pkg.boot.read_device_tree_booted(tmp_path)
        assert info.slot == expected_slot
        assert info.partition == partition_num
        assert info.is_trial is expected_trial

    @pytest.mark.parametrize(
        ("part_bytes", "try_bytes"),
        [
            (struct.pack("<I", 3), struct.pack(">I", 0)),  # little-endian rejected
            (b"3\n", struct.pack(">I", 0)),  # ASCII rejected
            (b"\x00\x03", struct.pack(">I", 0)),  # 2-byte truncated rejected
            (struct.pack(">I", 1), struct.pack(">I", 0)),  # partition 1 not a slot
            (struct.pack(">I", 3), struct.pack(">I", 2)),  # invalid tryboot value
            (struct.pack(">I", 3), b"1\n"),  # ASCII tryboot rejected
        ],
    )
    def test_device_tree_rejects_malformed_or_non_big_endian_values(
        self, tmp_path: Path, part_bytes: bytes, try_bytes: bytes
    ) -> None:
        pkg = _load_slot_pkg()
        dt_boot = tmp_path / "chosen" / "bootloader"
        dt_boot.mkdir(parents=True)
        (dt_boot / "partition").write_bytes(part_bytes)
        (dt_boot / "tryboot").write_bytes(try_bytes)

        with pytest.raises(pkg.boot.BootBackendError):
            pkg.boot.read_device_tree_booted(tmp_path)

    def test_fake_boot_backend_never_commits_non_trial_or_wrong_slot(self, tmp_path: Path) -> None:
        """R4: nothing ever lets [all] name a slot that has not booted as a trial and passed."""
        pkg = _load_slot_pkg()
        bootsel = tmp_path / "bootsel"
        bootsel.mkdir()
        (bootsel / "autoboot.txt").write_bytes(pkg.autoboot.autoboot_content_for_slot("a"))

        backend = pkg.boot.FakeBootBackend(
            bootsel_dir=bootsel,
            booted_slot="a",
            is_trial=False,
        )
        assert backend.default_slot() == "a"

        # Refuses commit when not in a trial boot.
        with pytest.raises(pkg.boot.BootBackendError):
            backend.commit("b")
        assert backend.default_slot() == "a"

        # Arm trial for b -> still does NOT modify autoboot.txt [all].
        backend.arm("b")
        assert backend.default_slot() == "a"

        # Simulate firmware boot -> enters slot b as trial and clears flag.
        backend.simulate_boot()
        booted = backend.booted_slot()
        assert booted.slot == "b"
        assert booted.partition == 4
        assert booted.is_trial is True

        # Refuses commit to wrong slot ("a") while booted in trial "b".
        with pytest.raises(pkg.boot.BootBackendError):
            backend.commit("a")
        assert backend.default_slot() == "a"

        # Commit to booted trial slot "b" succeeds in place.
        backend.commit("b")
        assert backend.default_slot() == "b"

        # Subsequent plain boot stays on committed slot "b" with is_trial=False.
        backend.simulate_boot()
        assert backend.booted_slot().slot == "b"
        assert backend.booted_slot().is_trial is False

    def test_pi5_backend_arm_invokes_reboot_0_tryboot_and_never_touches_autoboot(
        self, tmp_path: Path
    ) -> None:
        pkg = _load_slot_pkg()
        dt_root = tmp_path / "dt"
        dt_boot = dt_root / "chosen" / "bootloader"
        dt_boot.mkdir(parents=True)
        (dt_boot / "partition").write_bytes(struct.pack(">I", 3))
        (dt_boot / "tryboot").write_bytes(struct.pack(">I", 0))

        bootsel_mount = tmp_path / "mnt-bootsel"
        bootsel_mount.mkdir()
        autoboot_file = bootsel_mount / "autoboot.txt"
        autoboot_file.write_bytes(pkg.autoboot.autoboot_content_for_slot("a"))

        calls: list[list[str]] = []

        def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        backend = pkg.boot.Pi5FirmwareBootBackend(
            device_tree_root=dt_root,
            bootsel_device=Path("/dev/disk/by-partlabel/bootsel"),
            mountpoint=bootsel_mount,
            runner=fake_runner,
            manage_mounts=False,
        )
        assert backend.booted_slot().slot == "a"
        assert backend.default_slot() == "a"

        backend.arm("b")
        assert calls == [["reboot", "0 tryboot"]]
        assert autoboot_file.read_bytes() == pkg.autoboot.autoboot_content_for_slot("a")

    def test_r13_f5_uncached_autoboot_readback_bypasses_page_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R13 (F5): Pi5FirmwareBootBackend.inspect_autoboot_uncached bypasses page cache."""
        import errno

        pkg = _load_slot_pkg()
        content_a = pkg.autoboot.autoboot_content_for_slot("a")
        content_b = pkg.autoboot.autoboot_content_for_slot("b")
        fat_img = _make_fat32_image_with_autoboot(tmp_path, content_a)

        dt_root = tmp_path / "dt"
        dt_boot = dt_root / "chosen" / "bootloader"
        dt_boot.mkdir(parents=True)
        (dt_boot / "partition").write_bytes(struct.pack(">I", 3))
        (dt_boot / "tryboot").write_bytes(struct.pack(">I", 0))

        backend = pkg.boot.Pi5FirmwareBootBackend(
            device_tree_root=dt_root,
            bootsel_device=fat_img,
            mountpoint=tmp_path / "unused-mnt",
            manage_mounts=True,
        )

        # Instrument os.open, _drop_page_cache, and _pread_direct so a silent cached-read
        # regression fails this test (L5).
        open_flags: list[int] = []
        drop_calls: list[int] = []
        direct_reads: list[tuple[int, int]] = []
        real_open = os.open
        real_drop = pkg.autoboot._drop_page_cache
        real_pread_direct = pkg.autoboot._pread_direct

        def _spy_open(path: str | bytes | os.PathLike[str], flags: int, mode: int = 0o777) -> int:
            open_flags.append(flags)
            return real_open(path, flags, mode)

        def _spy_drop(fd: int) -> None:
            drop_calls.append(fd)
            real_drop(fd)

        def _spy_pread_direct(fd: int, length: int, offset: int) -> bytes:
            direct_reads.append((length, offset))
            return real_pread_direct(fd, length, offset)

        monkeypatch.setattr(pkg.autoboot.os, "open", _spy_open)
        monkeypatch.setattr(pkg.autoboot, "_drop_page_cache", _spy_drop)
        monkeypatch.setattr(pkg.autoboot, "_pread_direct", _spy_pread_direct)

        assert backend.inspect_autoboot_uncached() == "valid_a"
        o_direct = getattr(os, "O_DIRECT", 0)
        if o_direct:
            assert any(f & o_direct for f in open_flags), f"expected O_DIRECT open: {open_flags}"
        assert len(drop_calls) >= 1, "expected _drop_page_cache call on uncached read"
        if direct_reads:
            assert all(length > 0 for length, _off in direct_reads)

        # Verify fallback when O_DIRECT returns EINVAL: must still call _drop_page_cache
        # (POSIX_FADV_DONTNEED on regular files) and read accurately.
        fadvise_calls: list[int] = []
        real_fadvise = getattr(os, "posix_fadvise", None)
        if real_fadvise is not None:

            def _spy_fadvise(fd: int, offset: int, length: int, advice: int) -> None:
                fadvise_calls.append(advice)
                real_fadvise(fd, offset, length, advice)

            monkeypatch.setattr(pkg.autoboot.os, "posix_fadvise", _spy_fadvise)

        def _einval_on_direct(
            path: str | bytes | os.PathLike[str], flags: int, mode: int = 0o777
        ) -> int:
            if o_direct and (flags & o_direct):
                raise OSError(errno.EINVAL, "O_DIRECT unsupported")
            return real_open(path, flags, mode)

        monkeypatch.setattr(pkg.autoboot.os, "open", _einval_on_direct)
        drop_before = len(drop_calls)
        assert pkg.autoboot.inspect_autoboot_fat_image(fat_img, bypass_page_cache=True) == "valid_a"
        assert len(drop_calls) == drop_before + 1
        if real_fadvise is not None:
            assert os.POSIX_FADV_DONTNEED in fadvise_calls

        monkeypatch.undo()

        pkg.autoboot.write_autoboot_fat_image_in_place(fat_img, "b")
        assert backend.inspect_autoboot_uncached() == "valid_b"

        # Corrupt AUTOBOOT.TXT -> uncached read-back sees garbage.
        bad_file = tmp_path / "bad.txt"
        bad_file.write_bytes(b"X" * 64)
        subprocess.run(
            ["mcopy", "-o", "-i", str(fat_img), str(bad_file), "::/autoboot.txt"],
            check=True,
            capture_output=True,
        )
        assert backend.inspect_autoboot_uncached() == "garbage"

        # Delete AUTOBOOT.TXT -> uncached read-back sees missing.
        subprocess.run(
            ["mdel", "-i", str(fat_img), "::/autoboot.txt"],
            check=True,
            capture_output=True,
        )
        assert backend.inspect_autoboot_uncached() == "missing"

        # Non-managed mountpoint fallback also supports bypass_page_cache=True.
        mnt = tmp_path / "mnt"
        mnt.mkdir()
        (mnt / "autoboot.txt").write_bytes(content_b)
        backend_file = pkg.boot.Pi5FirmwareBootBackend(
            device_tree_root=dt_root,
            bootsel_device=fat_img,
            mountpoint=mnt,
            manage_mounts=False,
        )
        assert backend_file.inspect_autoboot_uncached() == "valid_b"

    def test_r13_l2_eio_during_uncached_fat_readback_raises_boot_backend_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2: EIO during uncached FAT read-back must raise AutobootError/BootBackendError."""
        import errno

        pkg = _load_slot_pkg()
        fat_img = _make_fat32_image_with_autoboot(
            tmp_path, pkg.autoboot.autoboot_content_for_slot("a")
        )
        dt_root = tmp_path / "dt"
        dt_boot = dt_root / "chosen" / "bootloader"
        dt_boot.mkdir(parents=True)
        (dt_boot / "partition").write_bytes(struct.pack(">I", 3))
        (dt_boot / "tryboot").write_bytes(struct.pack(">I", 0))

        backend = pkg.boot.Pi5FirmwareBootBackend(
            device_tree_root=dt_root,
            bootsel_device=fat_img,
            mountpoint=tmp_path / "unused-mnt",
            manage_mounts=True,
        )

        def _raise_eio(*_args: object, **_kwargs: object) -> bytes:
            raise OSError(errno.EIO, "Input/output error")

        monkeypatch.setattr(pkg.autoboot, "_pread_direct", _raise_eio)
        monkeypatch.setattr(pkg.autoboot.os, "pread", _raise_eio)

        with pytest.raises(pkg.autoboot.AutobootError):
            pkg.autoboot.inspect_autoboot_fat_image(fat_img, bypass_page_cache=True)

        with pytest.raises(pkg.boot.BootBackendError):
            backend.inspect_autoboot_uncached()


@pytest.mark.unit
class TestGuardDecisionTable:
    """R5: pure guard decision function, every row tested, at-most-once reboot proof."""

    def test_key_guard_scenarios(self) -> None:
        pkg = _load_slot_pkg()
        gi = pkg.guard.GuardInput
        decide = pkg.guard.decide_guard

        # 1. Steady confirmed boot.
        d = decide(
            gi(
                booted_slot="a",
                is_trial=False,
                data_mounted=True,
                autoboot_state="valid_a",
                state_confirmed_slot="a",
                pending_trial_status="none",
                pending_trial_target=None,
            )
        )
        assert d.action == "steady"
        assert d.reboot is False
        assert d.repair_autoboot is None

        # 2. Valid autoboot.txt names booted slot while state names other slot (no pending trial).
        d = decide(
            gi(
                booted_slot="b",
                is_trial=False,
                data_mounted=True,
                autoboot_state="valid_b",
                state_confirmed_slot="a",
                pending_trial_status="none",
                pending_trial_target=None,
            )
        )
        assert d.action == "state_followed_autoboot"
        assert d.new_confirmed_slot == "b"
        assert d.reboot is False
        assert d.repair_autoboot is None

        # 3. Valid autoboot.txt names booted slot after power cut between step 9 and step 10.
        d = decide(
            gi(
                booted_slot="b",
                is_trial=False,
                data_mounted=True,
                autoboot_state="valid_b",
                state_confirmed_slot="a",
                pending_trial_status="started",
                pending_trial_target="b",
            )
        )
        assert d.action == "commit_completed_by_guard"
        assert d.new_confirmed_slot == "b"
        assert d.prune_set_aside is True
        assert d.reboot is False

        # 4. Valid autoboot.txt whose [all] names the slot that did NOT boot (outside trial).
        d = decide(
            gi(
                booted_slot="b",
                is_trial=False,
                data_mounted=True,
                autoboot_state="valid_a",
                state_confirmed_slot="a",
                pending_trial_status="none",
                pending_trial_target=None,
            )
        )
        assert d.action == "autoboot_mismatch_no_change"
        assert d.new_confirmed_slot is None
        assert d.repair_autoboot is None
        assert d.reboot is False
        assert d.update_state is False

        # 5. Missing/garbage autoboot.txt on partition-walk boot into wrong slot -> repair & reboot.
        for bad_state in ("missing", "garbage"):
            d = decide(
                gi(
                    booted_slot="b",
                    is_trial=False,
                    data_mounted=True,
                    autoboot_state=bad_state,
                    state_confirmed_slot="a",
                    pending_trial_status="none",
                    pending_trial_target=None,
                    repair_possible=True,
                )
            )
            assert d.repair_autoboot == "a"
            assert d.reboot is True

        # 6. Missing/garbage autoboot.txt when booted slot IS confirmed -> repair, NO reboot.
        for bad_state in ("missing", "garbage"):
            d = decide(
                gi(
                    booted_slot="a",
                    is_trial=False,
                    data_mounted=True,
                    autoboot_state=bad_state,
                    state_confirmed_slot="a",
                    pending_trial_status="none",
                    pending_trial_target=None,
                    repair_possible=True,
                )
            )
            assert d.repair_autoboot == "a"
            assert d.reboot is False

        # 7. Unrepairable autoboot.txt -> changes nothing, NO reboot.
        d = decide(
            gi(
                booted_slot="b",
                is_trial=False,
                data_mounted=True,
                autoboot_state="garbage",
                state_confirmed_slot="a",
                pending_trial_status="none",
                pending_trial_target=None,
                repair_possible=False,
            )
        )
        assert d.repair_autoboot is None
        assert d.reboot is False
        assert d.update_state is False

        # 8. Armed trial that never started (power cut before tryboot flag set).
        d = decide(
            gi(
                booted_slot="a",
                is_trial=False,
                data_mounted=True,
                autoboot_state="valid_a",
                state_confirmed_slot="a",
                pending_trial_status="armed",
                pending_trial_target="b",
            )
        )
        assert d.action == "trial_never_started"
        assert d.clear_pending_trial is True
        assert d.reboot is False

        # 9. Started trial that fell back to confirmed slot.
        d = decide(
            gi(
                booted_slot="a",
                is_trial=False,
                data_mounted=True,
                autoboot_state="valid_a",
                state_confirmed_slot="a",
                pending_trial_status="started",
                pending_trial_target="b",
            )
        )
        assert d.action == "trial_fallback"
        assert d.clear_pending_trial is True
        assert d.reboot is False

        # 10. Data not mounted -> no writes, no repair, no reboot.
        for is_trial in (False, True):
            d = decide(
                gi(
                    booted_slot="b",
                    is_trial=is_trial,
                    data_mounted=False,
                    autoboot_state="missing",
                    state_confirmed_slot=None,
                    pending_trial_status="none",
                    pending_trial_target=None,
                )
            )
            assert d.update_state is False
            assert d.repair_autoboot is None
            assert d.reboot is False

        # 11. Trial boot with topology conflict -> records refusal reason, no reboot.
        d = decide(
            gi(
                booted_slot="b",
                is_trial=True,
                data_mounted=True,
                autoboot_state="valid_a",
                state_confirmed_slot="a",
                pending_trial_status="armed",
                pending_trial_target="b",
                topology_ok=False,
            )
        )
        assert d.confirm_refused_reason == "topology_conflict"
        assert d.reboot is False

        # 12. F15: trial_started_unrecorded (trial boot with no matching armed trial).
        d = decide(
            gi(
                booted_slot="b",
                is_trial=True,
                data_mounted=True,
                autoboot_state="valid_a",
                state_confirmed_slot="a",
                pending_trial_status="none",
                pending_trial_target=None,
            )
        )
        assert d.action == "trial_started_unrecorded"
        assert d.mark_trial_started is True
        assert d.reboot is False

        # 13. F15: autoboot_corrupt_no_state (missing/garbage autoboot and no confirmed slot).
        for bad_state in ("missing", "garbage"):
            d = decide(
                gi(
                    booted_slot="a",
                    is_trial=False,
                    data_mounted=True,
                    autoboot_state=bad_state,
                    state_confirmed_slot=None,
                    pending_trial_status="none",
                    pending_trial_target=None,
                )
            )
            assert d.action == "autoboot_corrupt_no_state"
            assert d.update_state is False
            assert d.repair_autoboot is None
            assert d.reboot is False

    def _prove_at_most_one_reboot(self, decide_fn: Any) -> int:
        """Exhaustively check every combination in the guard table reboots at most once."""
        pkg = _load_slot_pkg()
        gi = pkg.guard.GuardInput
        rows_checked = 0
        for (
            booted_slot,
            is_trial,
            data_mounted,
            autoboot_state,
            state_confirmed_slot,
            pending_status,
            pending_target,
            repair_possible,
            topology_ok,
        ) in itertools.product(
            ("a", "b"),
            (False, True),
            (False, True),
            ("valid_a", "valid_b", "missing", "garbage"),
            ("a", "b", None),
            ("none", "armed", "started"),
            ("a", "b", None),
            (True, False),
            (True, False),
        ):
            # Enforce coherent data_mounted / pending_trial combinations.
            if not data_mounted and (state_confirmed_slot is not None or pending_status != "none"):
                continue
            if (pending_status == "none") != (pending_target is None):
                continue

            rows_checked += 1
            inp = gi(
                booted_slot=booted_slot,
                is_trial=is_trial,
                data_mounted=data_mounted,
                autoboot_state=autoboot_state,
                state_confirmed_slot=state_confirmed_slot,
                pending_trial_status=pending_status,
                pending_trial_target=pending_target,
                repair_possible=repair_possible,
                topology_ok=topology_ok,
            )
            first = decide_fn(inp)

            if not first.reboot:
                continue

            # Reboot may ONLY happen after repairing missing/garbage autoboot.txt to confirmed slot.
            assert first.repair_autoboot in ("a", "b")
            next_autoboot = f"valid_{first.repair_autoboot}"
            next_confirmed = (
                first.new_confirmed_slot
                if first.new_confirmed_slot is not None
                else state_confirmed_slot
            )
            next_pending_status = "none" if first.clear_pending_trial else pending_status
            next_pending_target = None if first.clear_pending_trial else pending_target

            # On the next plain boot (regardless of which slot the firmware actually boots!),
            # the guard MUST NOT reboot a second time.
            for next_booted in ("a", "b"):
                second = decide_fn(
                    gi(
                        booted_slot=next_booted,
                        is_trial=False,
                        data_mounted=data_mounted,
                        autoboot_state=next_autoboot,
                        state_confirmed_slot=next_confirmed,
                        pending_trial_status=next_pending_status,
                        pending_trial_target=next_pending_target,
                        repair_possible=repair_possible,
                        topology_ok=topology_ok,
                    )
                )
                assert second.reboot is False, (
                    f"Guard rebooted twice! first_in={inp} first_out={first} "
                    f"next_booted={next_booted} second_out={second}"
                )
        return rows_checked

    def test_exhaustive_proof_guard_reboots_at_most_once(self) -> None:
        pkg = _load_slot_pkg()
        checked = self._prove_at_most_one_reboot(pkg.guard.decide_guard)
        assert checked >= 500

    def test_seeded_fault_guard_reboot_on_valid_mismatch_is_caught_by_proof(self) -> None:
        """Negative control: a guard that reboots on valid autoboot mismatch fails the proof."""
        pkg = _load_slot_pkg()
        real_decide = pkg.guard.decide_guard

        def buggy_decide(inp: Any) -> Any:
            dec = real_decide(inp)
            if dec.action == "autoboot_mismatch_no_change":
                return pkg.guard.GuardDecision(
                    action=dec.action,
                    update_state=False,
                    new_confirmed_slot=None,
                    clear_pending_trial=False,
                    mark_trial_started=False,
                    prune_set_aside=False,
                    repair_autoboot=None,
                    reboot=True,
                    confirm_refused_reason=None,
                    reason=dec.reason,
                )
            return dec

        with pytest.raises(AssertionError):
            self._prove_at_most_one_reboot(buggy_decide)


@pytest.mark.unit
class TestSlotUnitsAndRecorderIsolation:
    """R5: unit files, outer DefaultDependencies=no, activate refusal, Recorder isolation."""

    def test_deploy_slot_units_pass_validation_and_outer_pair_contract(self) -> None:
        pkg = _load_slot_pkg()
        issues = pkg.units.validate_slot_root_units(SLOT_ROOT)
        assert issues == []

        # Verify outer timer & service explicitly disable DefaultDependencies and force reboot.
        outer_timer = _parse_unit_text(
            (SLOT_UNITS_DIR / "silvasonic-slot-outer-deadline.timer").read_text(encoding="utf-8")
        )
        outer_svc = _parse_unit_text(
            (SLOT_UNITS_DIR / "silvasonic-slot-outer-deadline.service").read_text(encoding="utf-8")
        )
        assert outer_timer["Unit"]["DefaultDependencies"][-1] == "no"
        assert outer_svc["Unit"]["DefaultDependencies"][-1] == "no"
        assert "3600" in outer_timer["Timer"]["OnBootSec"][-1]
        assert "--mode force" in outer_svc["Service"]["ExecStart"][-1]

        # Verify confirm has FailureAction=reboot and no RequiresMountsFor=.
        confirm_svc = _parse_unit_text(
            (SLOT_UNITS_DIR / "silvasonic-slot-confirm.service").read_text(encoding="utf-8")
        )
        assert confirm_svc["Unit"]["FailureAction"][-1] == "reboot"
        assert "RequiresMountsFor" not in confirm_svc["Unit"]

        # Verify guard runs after local-fs.target, before recover, without RequiresMountsFor=.
        guard_svc = _parse_unit_text(
            (SLOT_UNITS_DIR / "silvasonic-slot-guard.service").read_text(encoding="utf-8")
        )
        assert "local-fs.target" in _tokens(guard_svc, "Unit", "After")
        assert "silvasonic-database-recover.service" in _tokens(guard_svc, "Unit", "Before")
        assert "RequiresMountsFor" not in guard_svc["Unit"]

    @pytest.mark.parametrize(
        "missing_unit",
        [
            "silvasonic-slot-guard.service",
            "silvasonic-slot-confirm.service",
            "silvasonic-slot-deadline.timer",
            "silvasonic-slot-deadline.service",
            "silvasonic-slot-outer-deadline.timer",
            "silvasonic-slot-outer-deadline.service",
        ],
    )
    def test_validate_slot_root_refuses_each_missing_unit(
        self, tmp_path: Path, missing_unit: str
    ) -> None:
        pkg = _load_slot_pkg()
        fake_root = tmp_path / "slot-root"
        shutil.copytree(SLOT_ROOT, fake_root, symlinks=True)
        (fake_root / "etc" / "systemd" / "system" / missing_unit).unlink()

        issues = pkg.units.validate_slot_root_units(fake_root)
        assert any(missing_unit in issue for issue in issues)

    @pytest.mark.parametrize(
        "outer_unit",
        [
            "silvasonic-slot-outer-deadline.timer",
            "silvasonic-slot-outer-deadline.service",
        ],
    )
    def test_validate_slot_root_refuses_outer_unit_with_default_dependencies(
        self, tmp_path: Path, outer_unit: str
    ) -> None:
        pkg = _load_slot_pkg()
        fake_root = tmp_path / "slot-root"
        shutil.copytree(SLOT_ROOT, fake_root, symlinks=True)
        unit_file = fake_root / "etc" / "systemd" / "system" / outer_unit
        unit_file.write_text(
            unit_file.read_text(encoding="utf-8").replace("DefaultDependencies=no\n", ""),
            encoding="utf-8",
        )

        issues = pkg.units.validate_slot_root_units(fake_root)
        assert any("DefaultDependencies=no" in issue and outer_unit in issue for issue in issues)

    def test_no_slot_unit_is_ordered_before_recorder(self) -> None:
        """R5: prove no switcher unit is ordered before silvasonic-recorder@*."""
        _assert_no_switcher_unit_before_recorder(
            (NATIVE_SYSTEMD_DIR, STAGE2_SYSTEMD_DIR, SLOT_UNITS_DIR)
        )

    @pytest.mark.parametrize(
        "seeded_before",
        ["silvasonic-recorder@.service", "local-fs.target"],
    )
    def test_seeded_fault_switcher_before_recorder_is_caught(
        self, tmp_path: Path, seeded_before: str
    ) -> None:
        """Negative control: ordering guard before Recorder or local-fs.target fails proof."""
        slot_copy = tmp_path / "slot_units"
        shutil.copytree(SLOT_UNITS_DIR, slot_copy, symlinks=True)
        guard = slot_copy / "silvasonic-slot-guard.service"
        guard.write_text(
            guard.read_text(encoding="utf-8").replace(
                "[Unit]\n",
                f"[Unit]\nBefore={seeded_before}\n",
                1,
            ),
            encoding="utf-8",
        )
        with pytest.raises(AssertionError):
            _assert_no_switcher_unit_before_recorder(
                (NATIVE_SYSTEMD_DIR, STAGE2_SYSTEMD_DIR, slot_copy)
            )

    def test_f5_confirm_unit_gates_failure_action_reboot_on_trial_boot(
        self, tmp_path: Path
    ) -> None:
        """F5: FailureAction=reboot in confirm unit is gated by ExecCondition on tryboot."""
        pkg = _load_slot_pkg()
        confirm_path = SLOT_UNITS_DIR / "silvasonic-slot-confirm.service"
        confirm_parsed = _parse_unit_text(confirm_path.read_text(encoding="utf-8"))
        exec_conds = confirm_parsed.get("Service", {}).get("ExecCondition", [])
        assert exec_conds, "silvasonic-slot-confirm.service must gate reboot with ExecCondition="
        cond_cmd = exec_conds[0]
        assert "chosen/bootloader/tryboot" in cond_cmd

        # Execute the exact ExecCondition command against fabricated DT files.
        dt_file = tmp_path / "tryboot"
        sh_script = cond_cmd.replace("/proc/device-tree/chosen/bootloader/tryboot", str(dt_file))

        # 1. Missing file -> exit 1 (condition false -> skipped cleanly, NO FailureAction=reboot).
        r_missing = subprocess.run(sh_script, shell=True, check=False)
        assert 1 <= r_missing.returncode <= 254

        # 2. Plain boot (0x00000000) -> exit 1 (skipped cleanly, NO FailureAction=reboot).
        dt_file.write_bytes(struct.pack(">I", 0))
        r_plain = subprocess.run(sh_script, shell=True, check=False)
        assert 1 <= r_plain.returncode <= 254

        # 3. Trial boot (0x00000001) -> exit 0 (unit runs!).
        dt_file.write_bytes(struct.pack(">I", 1))
        r_trial = subprocess.run(sh_script, shell=True, check=False)
        assert r_trial.returncode == 0

        # 4. Validator catches removing ExecCondition= when FailureAction=reboot is set.
        fake_root = tmp_path / "slot-root"
        shutil.copytree(SLOT_ROOT, fake_root, symlinks=True)
        bad_confirm = fake_root / "etc" / "systemd" / "system" / "silvasonic-slot-confirm.service"
        bad_confirm.write_text(
            "\n".join(
                line
                for line in bad_confirm.read_text(encoding="utf-8").splitlines()
                if not line.strip().startswith("ExecCondition=")
            )
            + "\n",
            encoding="utf-8",
        )
        issues = pkg.units.validate_slot_root_units(fake_root)
        assert any("ExecCondition" in issue for issue in issues)

    @pytest.mark.parametrize(
        "wants_rel",
        [
            "etc/systemd/system/multi-user.target.wants/silvasonic-slot-guard.service",
            "etc/systemd/system/multi-user.target.wants/silvasonic-slot-confirm.service",
            "etc/systemd/system/timers.target.wants/silvasonic-slot-deadline.timer",
            "etc/systemd/system/sysinit.target.wants/silvasonic-slot-outer-deadline.timer",
        ],
    )
    def test_r3_f10b_validate_slot_root_refuses_missing_enablement_link(
        self, tmp_path: Path, wants_rel: str
    ) -> None:
        """Review 3 F10b: missing .wants/ enablement symlink must fail root validation."""
        pkg = _load_slot_pkg()
        fake_root = tmp_path / "slot-root"
        shutil.copytree(SLOT_ROOT, fake_root, symlinks=True)
        (fake_root / wants_rel).unlink()

        issues = pkg.units.validate_slot_root_units(fake_root)
        assert any("enabled" in issue or "wants" in issue for issue in issues)

    def test_r4_validate_slot_root_refuses_outer_without_force_and_before_recorder(
        self, tmp_path: Path
    ) -> None:
        """R5 validator proof: outer service without forced reboot and Before=Recorder refused."""
        pkg = _load_slot_pkg()

        # 1. Outer deadline service without forced reboot (--mode normal instead of --mode force).
        root_no_force = tmp_path / "root-no-force"
        shutil.copytree(SLOT_ROOT, root_no_force, symlinks=True)
        outer_svc = (
            root_no_force / "etc" / "systemd" / "system" / "silvasonic-slot-outer-deadline.service"
        )
        outer_svc.write_text(
            outer_svc.read_text(encoding="utf-8").replace("--mode force", "--mode normal"),
            encoding="utf-8",
        )
        issues_force = pkg.units.validate_slot_root_units(root_no_force)
        assert any("forced reboot" in issue for issue in issues_force)

        # 2. Switcher unit ordered Before= a Recorder or silvasonic-capture.slice.
        for forbidden_target in ("silvasonic-recorder@.service", "silvasonic-capture.slice"):
            root_before = tmp_path / f"root-before-{forbidden_target.replace('@', '_')}"
            shutil.copytree(SLOT_ROOT, root_before, symlinks=True)
            guard_svc = root_before / "etc" / "systemd" / "system" / "silvasonic-slot-guard.service"
            guard_svc.write_text(
                guard_svc.read_text(encoding="utf-8").replace(
                    "[Unit]\n", f"[Unit]\nBefore={forbidden_target}\n", 1
                ),
                encoding="utf-8",
            )
            issues_before = pkg.units.validate_slot_root_units(root_before)
            assert any(
                f"Before={forbidden_target}" in issue and "Recorder" in issue
                for issue in issues_before
            ), f"expected Before={forbidden_target} refusal, got {issues_before}"

    def test_r5_g4_enablement_and_unit_symlinks_resolve_inside_slot_root(
        self, tmp_path: Path
    ) -> None:
        """Review 5 G4: absolute symlinks resolve against slot_root, never against the host."""
        pkg = _load_slot_pkg()

        # 1. Host-only absolute link must be refused (test_d3).
        root_host = tmp_path / "root-host-link"
        shutil.copytree(SLOT_ROOT, root_host, symlinks=True)
        link = (
            root_host / "etc/systemd/system/multi-user.target.wants/silvasonic-slot-guard.service"
        )
        link.unlink()
        host_file = tmp_path / "host-only.service"
        host_file.write_text("[Unit]\n", encoding="utf-8")
        os.symlink(str(host_file), link)
        assert not (root_host / str(host_file).lstrip("/")).exists()
        issues_host = pkg.units.validate_slot_root_units(root_host)
        assert any("silvasonic-slot-guard.service" in i and "enabled" in i for i in issues_host), (
            issues_host
        )

        # 2. Valid in-slot absolute link (/etc/systemd/system/...) MUST be accepted even when
        #    absent on the host.
        root_abs = tmp_path / "root-in-slot-abs"
        shutil.copytree(SLOT_ROOT, root_abs, symlinks=True)
        abs_link = (
            root_abs / "etc/systemd/system/multi-user.target.wants/silvasonic-slot-guard.service"
        )
        abs_link.unlink()
        os.symlink("/etc/systemd/system/silvasonic-slot-guard.service", abs_link)
        assert pkg.units.validate_slot_root_units(root_abs) == []

        # 3. Relative symlink escaping slot_root must be refused.
        root_esc = tmp_path / "root-escape"
        shutil.copytree(SLOT_ROOT, root_esc, symlinks=True)
        esc_link = (
            root_esc / "etc/systemd/system/multi-user.target.wants/silvasonic-slot-guard.service"
        )
        esc_link.unlink()
        os.symlink("../../../../../../../../etc/hostname", esc_link)
        issues_esc = pkg.units.validate_slot_root_units(root_esc)
        assert any("silvasonic-slot-guard.service" in i and "enabled" in i for i in issues_esc)

    def test_r5_guard_never_ordered_before_transient_prune_default_dependencies(
        self, tmp_path: Path
    ) -> None:
        """Guard must have no transitive Before= path to targets a transient unit waits on."""
        transient_prereqs = {
            "sysinit.target",
            "basic.target",
            "local-fs.target",
            "slices.target",
            "paths.target",
            "sockets.target",
            "timers.target",
        }

        def _reachable_before(unit_dirs: tuple[Path, ...], start: str) -> set[str]:
            edges: dict[str, set[str]] = {}
            for d in unit_dirs:
                for p in sorted(d.glob("*")):
                    if not p.is_file():
                        continue
                    parsed = _parse_unit_text(p.read_text(encoding="utf-8"))
                    for tok in _tokens(parsed, "Unit", "Before"):
                        edges.setdefault(p.name, set()).add(tok)
                    for tok in _tokens(parsed, "Unit", "After"):
                        edges.setdefault(tok, set()).add(p.name)
                    for tok in _tokens(parsed, "Install", "WantedBy") + _tokens(
                        parsed, "Install", "RequiredBy"
                    ):
                        edges.setdefault(p.name, set()).add(tok)
            seen: set[str] = set()
            stack = [start]
            while stack:
                cur = stack.pop()
                for nxt in edges.get(cur, ()):
                    if nxt not in seen:
                        seen.add(nxt)
                        stack.append(nxt)
            return seen

        dirs = (NATIVE_SYSTEMD_DIR, STAGE2_SYSTEMD_DIR, SLOT_UNITS_DIR)
        reached = _reachable_before(dirs, "silvasonic-slot-guard.service")
        assert reached.isdisjoint(transient_prereqs), (
            f"guard ordered before transient prune prerequisites: {reached & transient_prereqs}"
        )

        # Negative control: adding Before=basic.target to guard must fail the proof.
        slot_copy = tmp_path / "slot_units_deadlock"
        shutil.copytree(SLOT_UNITS_DIR, slot_copy, symlinks=True)
        guard_f = slot_copy / "silvasonic-slot-guard.service"
        guard_f.write_text(
            guard_f.read_text(encoding="utf-8").replace(
                "[Unit]\n", "[Unit]\nBefore=basic.target\n", 1
            ),
            encoding="utf-8",
        )
        reached_bad = _reachable_before(
            (NATIVE_SYSTEMD_DIR, STAGE2_SYSTEMD_DIR, slot_copy),
            "silvasonic-slot-guard.service",
        )
        assert not reached_bad.isdisjoint(transient_prereqs)
