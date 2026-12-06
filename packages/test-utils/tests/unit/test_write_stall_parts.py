"""Unit tests: how the write stall finds its disk and cgroup, and that it always resets."""

import subprocess
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from silvasonic.test_utils import write_stall as ws


def _sys_dev_block(tmp_path: Path) -> Path:
    """A /sys/dev/block with an NVMe disk 259:0, its partition 259:3 and dm-0 252:0."""
    disk = tmp_path / "devices" / "nvme0n1"
    (disk / "nvme0n1p3").mkdir(parents=True)
    (disk / "dev").write_text("259:0\n")
    (disk / "nvme0n1p3" / "dev").write_text("259:3\n")
    (disk / "nvme0n1p3" / "partition").write_text("3\n")
    (tmp_path / "devices" / "dm-0").mkdir()
    block = tmp_path / "dev" / "block"
    block.mkdir(parents=True)
    (block / "259:0").symlink_to(disk)
    (block / "259:3").symlink_to(disk / "nvme0n1p3")
    (block / "252:0").symlink_to(tmp_path / "devices" / "dm-0")
    return block


@pytest.mark.unit
class TestWholeDisk:
    """io.max takes whole disks only."""

    def test_a_partition_becomes_its_disk(self, tmp_path: Path) -> None:
        """259:3 is a partition of 259:0."""
        assert ws.whole_disk(259, 3, _sys_dev_block(tmp_path)) == "259:0"

    def test_a_disk_stays(self, tmp_path: Path) -> None:
        """The disk itself."""
        assert ws.whole_disk(259, 0, _sys_dev_block(tmp_path)) == "259:0"

    def test_a_device_mapper_device_stays(self, tmp_path: Path) -> None:
        """dm-crypt under btrfs: the device the stall was measured on."""
        assert ws.whole_disk(252, 0, _sys_dev_block(tmp_path)) == "252:0"


@pytest.mark.unit
class TestDiskOf:
    """A directory without a disk under it cannot be stalled."""

    def test_takes_the_device_findmnt_reports(self, tmp_path: Path) -> None:
        """ext4 on a partition, as on a cloud runner whose /dev/root is no node."""
        found = subprocess.CompletedProcess(args=[], returncode=0, stdout="259:3 /dev/root\n")
        with patch.object(ws.subprocess, "run", return_value=found):
            assert ws.disk_of(Path("/var/tmp"), _sys_dev_block(tmp_path)) == "259:0"

    def test_refuses_a_file_system_without_a_block_device(self) -> None:
        """/proc has no disk; the message says where to stall instead."""
        with pytest.raises(ws.WriteStallUnavailableError, match=r"no block device.*/var/tmp"):
            ws.disk_of(Path("/proc"))


@pytest.mark.unit
class TestIoMaxOf:
    """Without the io controller there is no io.max: fail with the step, never skip."""

    def test_names_the_missing_delegation(self, tmp_path: Path) -> None:
        """A cgroup with memory and pids only, as on a session without io delegation."""
        (tmp_path / "cgroup.controllers").write_text("memory pids\n")
        with pytest.raises(ws.WriteStallUnavailableError) as raised:
            ws.io_max_of(tmp_path)
        message = str(raised.value)
        assert "memory pids" in message
        assert "Delegate=cpu cpuset io memory pids" in message
        assert "user@.service.d" in message

    def test_returns_a_writable_io_max(self, tmp_path: Path) -> None:
        """The delegated case."""
        (tmp_path / "io.max").write_text("")
        assert ws.io_max_of(tmp_path) == tmp_path / "io.max"


@pytest.fixture
def io_max(tmp_path: Path) -> Iterator[Path]:
    """A stand-in io.max; disk and cgroup lookups point at it."""
    io_max = tmp_path / "io.max"
    io_max.write_text("")
    with (
        patch.object(ws, "disk_of", return_value="252:0"),
        patch.object(ws, "cgroup_of", return_value=tmp_path),
    ):
        yield io_max


@pytest.mark.unit
class TestWriteStall:
    """Set on entry, reset on every way out."""

    def test_sets_the_limits_for_the_disk(self, io_max: Path, tmp_path: Path) -> None:
        """One write operation and 4 KiB per second on 252:0."""
        with ws.write_stall("c", tmp_path) as device:
            assert device == "252:0"
            assert io_max.read_text() == "252:0 wbps=4096 wiops=1\n"
        assert io_max.read_text() == "252:0 wbps=max wiops=max\n"

    def test_resets_when_the_body_raises(self, io_max: Path, tmp_path: Path) -> None:
        """A failing test must not leave the container held."""
        with pytest.raises(ValueError, match="boom"), ws.write_stall("c", tmp_path):
            raise ValueError("boom")
        assert io_max.read_text() == "252:0 wbps=max wiops=max\n"

    def test_fails_when_the_limits_do_not_hold(self, io_max: Path, tmp_path: Path) -> None:
        """A write the kernel takes but does not keep is no stall."""
        with (
            patch.object(ws, "_limits", return_value={}),
            pytest.raises(ws.WriteStallUnavailableError, match="holds no limits"),
            ws.write_stall("c", tmp_path),
        ):
            pass  # pragma: no cover - never entered
