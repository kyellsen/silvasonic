"""Unit tests for what the first rehearsal on a booted stand-in station showed (ADR-0044 §5.6)."""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

CONVERT_DIR = Path(__file__).resolve().parents[2] / "deploy" / "convert"


def _module(name: str) -> Any:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    return importlib.import_module(f"_convert.{name}")


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class TestMemorySystemFromWholePackages:
    """A list of files kept by hand missed a library systemd loads by name."""

    def test_dependencies_alternatives_and_virtual_packages_are_followed(
        self, tmp_path: Path
    ) -> None:
        memroot = _module("memroot")
        stanzas = [
            "Package: tool\nStatus: install ok installed\nDepends: libone (>= 1), gone | virt",
            "Package: libone\nStatus: install ok installed\nPre-Depends: libtwo:any",
            "Package: libtwo\nStatus: install ok installed",
            "Package: provider\nStatus: install ok installed\nProvides: virt (= 2)",
            "Package: gone\nStatus: deinstall ok config-files",
            "Package: unrelated\nStatus: install ok installed",
        ]
        _write(tmp_path / "var/lib/dpkg/status", "\n\n".join(stanzas) + "\n")
        info = tmp_path / "var/lib/dpkg/info"
        for name, rel in {
            "tool": "usr/bin/tool",
            "libone:amd64": "usr/lib/libone.so",
            "libtwo": "usr/lib/libtwo.so",
            "provider": "usr/bin/provider",
            "unrelated": "usr/bin/unrelated",
        }.items():
            _write(tmp_path / rel)
            _write(info / f"{name}.list", f"/.\n/usr\n/{rel}\n/usr/lib/removed-by-hand.so\n")

        packages, files = memroot.package_files(tmp_path, ["tool", "not-installed"])

        assert packages == ["libone", "libtwo", "provider", "tool"]
        assert sorted(f.relative_to(tmp_path).as_posix() for f in files) == [
            "usr/bin/provider",
            "usr/bin/tool",
            "usr/lib/libone.so",
            "usr/lib/libtwo.so",
        ]

    def test_a_system_without_a_usable_init_is_never_entered(self, tmp_path: Path) -> None:
        """Systemd stops for good at a root without one, and the dead-man timer is not there."""
        common, memroot = _module("common"), _module("memroot")
        called = tmp_path / "called"
        systemctl = _write(tmp_path / "systemctl", f"#!/bin/sh\necho x >> {called}\n")
        systemctl.chmod(0o755)
        (tmp_path / "next").mkdir()
        with pytest.raises(common.PreconditionError, match="sbin/init"):
            memroot.enter_soft_reboot(
                nextroot=tmp_path / "next", systemctl_bin=str(systemctl), apply=True
            )
        assert not called.exists()

    def test_a_file_system_without_execution_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Debian mounts /run with noexec: what lies below it cannot be started."""
        common, memroot = _module("common"), _module("memroot")
        init = _write(tmp_path / "sbin/init", "#!/bin/sh\n")
        init.chmod(0o755)
        memroot.assert_programs_can_run(tmp_path)

        class _NoExec:
            f_flag = os.ST_NOEXEC

        monkeypatch.setattr(memroot.os, "statvfs", lambda _path: _NoExec())
        with pytest.raises(common.PreconditionError, match="noexec"):
            memroot.assert_programs_can_run(tmp_path)


class TestReleaseRootPartition:
    """``swapoff`` leaves the loop device, and that keeps the old root's file system in use."""

    @staticmethod
    def _system(root: Path) -> Path:
        blocks = root / "sys/block"
        _write(blocks / "loop0/loop/backing_file", "/var/swap\n")
        (blocks / "loop1").mkdir()
        _write(blocks / "zram0/backing_dev", "/dev/loop0\n")
        _write(blocks / "zram0/reset")
        _write(blocks / "zram1/backing_dev", "none\n")
        _write(blocks / "zram1/reset")
        _write(root / "proc/swaps", "Filename Type Size Used Priority\n")
        return blocks

    def test_zram_first_then_the_loop_device_below_it(self, tmp_path: Path) -> None:
        memroot = _module("memroot")
        blocks = self._system(tmp_path)
        seen: list[tuple[str, str]] = []
        released = memroot.release_root_partition(
            _write(tmp_path / "part"),
            memroot_root=tmp_path,
            detach_loop=lambda dev: seen.append((dev.name, (blocks / "zram0/reset").read_text())),
        )
        assert seen == [("loop0", "1")]
        assert (blocks / "zram1/reset").read_text() == ""
        assert released == ["zram0 (backed by /dev/loop0)", "loop0 (backed by /var/swap)"]

    def test_a_partition_still_in_use_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        common, memroot = _module("common"), _module("memroot")
        part = _write(tmp_path / "part")
        real_open = os.open

        def _busy(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if Path(path) == part:
                assert flags & os.O_EXCL
                raise OSError(memroot.errno.EBUSY, "Device or resource busy")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(memroot.os, "open", _busy)
        with pytest.raises(common.PreconditionError, match="still in use"):
            memroot.release_root_partition(part, memroot_root=tmp_path, wait_s=0.0)


class TestThinningNamesWhatItCannotRemove:
    """The Janitor removes recordings only: anything else behind the new end needs a name."""

    def test_largest_other_files_behind_the_end_without_recordings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        thinning = _module("thinning")
        recordings = tmp_path / "var/recorder"
        extents = {
            _write(tmp_path / "opt/big", "x"): [(900, 300)],
            _write(tmp_path / "opt/small", "x"): [(0, 10), (1000, 50)],
            _write(tmp_path / "opt/before", "x"): [(0, 1000)],
            _write(recordings / "a.wav", "x"): [(2000, 500)],
        }
        monkeypatch.setattr(thinning.ext4, "file_extents_fiemap", lambda path: extents[path])
        assert thinning.other_files_behind_end(
            tmp_path, recordings_dir=recordings, new_end_bytes=1000
        ) == [(200, tmp_path / "opt/big"), (50, tmp_path / "opt/small")]


class TestStep4NeedsAnInitramfs:
    """The kernel finds no root by a file system's UUID: only an initramfs does."""

    def test_refused_without_and_accepted_with_either_evidence(self, tmp_path: Path) -> None:
        common, step4 = _module("common"), _module("step4")
        with pytest.raises(common.PreconditionError, match="without an initramfs"):
            step4.require_initramfs_boot(tmp_path)
        _write(tmp_path / "proc/device-tree/chosen/linux,initrd-start")
        step4.require_initramfs_boot(tmp_path)
        (tmp_path / "b/run/initramfs").mkdir(parents=True)
        step4.require_initramfs_boot(tmp_path / "b")
