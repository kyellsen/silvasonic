"""Findings of the first USB-C run on a real Raspberry Pi 5 (trial, 2027-01-01).

- T1: after the bootloader flash the board booted its card instead of returning to USB
  boot mode, so the operator had to reconnect it.
- T2: the first ``rpiboot`` into USB disk mode, started one second after the board was
  reconnected, hung until its 120 s limit, ended the whole command and said nothing about
  where it had stopped. The same step passed at once after another reconnect.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_provision_usb_bootloader import _build_root_img_with_eeprom

pytestmark = pytest.mark.unit

SERIAL = "10000000feed0042"
PORT = "1-2.1"


def _make_usb_board(root: Path, *, devnum: str) -> None:
    dev = root / PORT
    dev.mkdir(parents=True, exist_ok=True)
    (dev / "idVendor").write_text("0a5c\n", encoding="ascii")
    (dev / "idProduct").write_text("2712\n", encoding="ascii")
    (dev / "serial").write_text(f"{SERIAL}\n", encoding="ascii")
    (dev / "devnum").write_text(f"{devnum}\n", encoding="ascii")


class _Bench:
    """A board on a USB port, a clock, and an operator who reconnects the board on request."""

    def __init__(self, root: Path, *, operator_reconnects: bool = True) -> None:
        self.root = root
        self.now = 0.0
        self.devnum = 7
        self.messages: list[str] = []
        self.limits: list[int] = []
        self.started_at: list[float] = []
        self.connected_at = 0.0
        self.operator_reconnects = operator_reconnects
        self.unplugged_at: float | None = None
        _make_usb_board(root, devnum=str(self.devnum))

    def monotonic(self) -> float:
        return self.now

    def reenumerate(self) -> None:
        self.devnum += 1
        _make_usb_board(self.root, devnum=str(self.devnum))

    def progress(self, msg: str) -> None:
        self.messages.append(msg)
        if self.operator_reconnects and "reconnect USB-C" in msg:
            shutil.rmtree(self.root / PORT)
            self.unplugged_at = self.now

    def sleep(self, dt_s: float) -> None:
        self.now += max(dt_s, 0.25)
        if self.unplugged_at is not None and self.now - self.unplugged_at >= 4.0:
            self.unplugged_at = None
            self.connected_at = self.now
            self.reenumerate()

    def runner(self, *, hangs: int, returncode: int = 124) -> Any:
        """``rpiboot`` stand-in: the first *hangs* calls fail after the second stage appeared."""

        def _run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            limit = int(cmd[cmd.index("timeout") + 1])
            self.limits.append(limit)
            self.started_at.append(self.now)
            if len(self.limits) <= hangs:
                self.reenumerate()
                self.now += limit if returncode == 124 else 2
                out = b"Sending bootcode.bin\nSecond stage boot server\n"
                return subprocess.CompletedProcess(cmd, returncode, out, b"")
            return subprocess.CompletedProcess(cmd, 0, b"Second stage boot server done\n", b"")

        return _run

    def enter(self, gadget: Path, *, hangs: int, returncode: int = 124, **kw: Any) -> Any:
        from _provision import bootloader, writer

        return writer.enter_usb_disk_mode(
            bootloader.list_rpiboot_boards(sys_usb_root=self.root)[0],
            rpiboot_bin="/usr/bin/rpiboot",
            gadget_dir=gadget,
            sys_usb_root=self.root,
            rpiboot_timeout_s=120,
            replug_timeout_s=60.0,
            sudo_non_interactive=True,
            runner=self.runner(hangs=hangs, returncode=returncode),
            progress_fn=self.progress,
            monotonic=self.monotonic,
            sleep_fn=self.sleep,
            **kw,
        )


@pytest.fixture
def gadget(tmp_path: Path) -> Path:
    path = tmp_path / "mass-storage-gadget64"
    path.mkdir()
    return path


def test_t1_flash_asks_the_board_to_return_to_usb_boot_mode(tmp_path: Path) -> None:
    """T1: one reboot tries USB boot first and then the order of the repository's config."""
    from _provision import bootloader

    lines = bootloader.recovery_config_text(bootloader.load_bootloader_config()).splitlines()
    assert "recovery_reboot=1" in lines
    # BOOT_ORDER is read from the lowest digit: 3 = RPIBOOT, then 0xf461 as configured.
    assert "set_reboot_order=0xf4613" in lines


def test_t1_only_a_flash_that_waits_for_the_board_sets_the_reboot_order(tmp_path: Path) -> None:
    """A recovery card and ``provision.py bootloader`` do not go on with the board."""
    from _provision import bootloader

    payload = bootloader.extract_bootloader_from_root_img(_build_root_img_with_eeprom(tmp_path))
    usb, flash_only, card = tmp_path / "usb", tmp_path / "flash_only", tmp_path / "card"
    for path in (usb, flash_only, card):
        path.mkdir()
    bootloader.build_bootloader_staging_dir(payload, usb, return_to_usb_boot=True)
    bootloader.build_bootloader_staging_dir(payload, flash_only)
    bootloader.build_bootloader_card_staging_dir(payload, card)
    assert "set_reboot_order=0xf4613" in (usb / "config.txt").read_text(encoding="ascii")
    assert (flash_only / "config.txt").read_text(encoding="ascii") == "recovery_reboot=1\n"
    assert (card / "config.txt").read_text(encoding="ascii") == "recovery_reboot=0\n"


def test_t2_reconnected_board_must_stay_present_before_it_counts(tmp_path: Path) -> None:
    """T2: the step after a reconnect starts only once the board has been there for a while."""
    from _provision import bootloader

    bench = _Bench(tmp_path / "usb")
    board = bootloader.list_rpiboot_boards(sys_usb_root=bench.root)[0]
    shutil.rmtree(bench.root / PORT)
    bench.unplugged_at = 0.0
    back = bootloader.wait_for_board_replug(
        board,
        sys_usb_root=bench.root,
        timeout_s=60.0,
        monotonic=bench.monotonic,
        sleep_fn=bench.sleep,
    )
    assert back.devnum == "8"
    assert bench.now - bench.connected_at >= bootloader.REPLUG_STABLE_S


def test_t2_hanging_disk_mode_is_tried_again_after_a_reconnect(
    tmp_path: Path, gadget: Path
) -> None:
    """T2: a hang costs a short limit and one reconnect, not the whole command."""
    from _provision import bootloader, disks

    bench = _Bench(tmp_path / "usb")
    board = bench.enter(gadget, hangs=1)
    assert board.devnum == "9"  # 8 was the hanging second stage
    assert bench.limits == [disks.RPIBOOT_DISK_MODE_TRY_S] * 2
    assert disks.RPIBOOT_DISK_MODE_TRY_S < 120
    asked = [m for m in bench.messages if "reconnect USB-C" in m]
    assert len(asked) == 1
    assert "release" in asked[0]
    assert "by itself" in asked[0]
    assert bench.started_at[1] - bench.connected_at >= bootloader.REPLUG_STABLE_S


def test_t2_last_try_gets_the_full_limit_and_its_error_names_the_last_output(
    tmp_path: Path, gadget: Path
) -> None:
    from _provision import disks

    bench = _Bench(tmp_path / "usb")
    with pytest.raises(disks.RpibootError, match="Second stage boot server") as err:
        bench.enter(gadget, hangs=9)
    assert bench.limits == [disks.RPIBOOT_DISK_MODE_TRY_S] * 2 + [120]
    assert "120 s" in str(err.value)


def test_t2_failed_transfer_is_tried_again_too(tmp_path: Path, gadget: Path) -> None:
    bench = _Bench(tmp_path / "usb")
    bench.enter(gadget, hangs=1, returncode=1)
    assert len(bench.limits) == 2


def test_t2_board_that_is_not_reconnected_ends_with_the_rpiboot_error(
    tmp_path: Path, gadget: Path
) -> None:
    """Without a reconnect the hanging second stage must not count as a returned board."""
    from _provision import disks

    bench = _Bench(tmp_path / "usb", operator_reconnects=False)
    with pytest.raises(disks.RpibootError, match="did not finish within"):
        bench.enter(gadget, hangs=9)
    assert len(bench.limits) == 1


def test_t2_stop_request_ends_the_tries(tmp_path: Path, gadget: Path) -> None:
    from _provision import disks

    bench = _Bench(tmp_path / "usb")
    with pytest.raises(disks.RpibootError):
        bench.enter(gadget, hangs=9, stop_check=lambda: bool(bench.limits))
    assert len(bench.limits) == 1


@pytest.mark.parametrize("text", [b"sudo: a password is required", b"sudo: no tty present"])
def test_t2_sudo_refusal_is_not_tried_again(tmp_path: Path, gadget: Path, text: bytes) -> None:
    """The series answers a lapsed sudo timestamp itself and needs the error at once."""
    from _provision import bootloader, disks, writer

    bench = _Bench(tmp_path / "usb")
    calls: list[list[str]] = []

    def _refused(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, b"", text)

    with pytest.raises(disks.RpibootError, match="sudo"):
        writer.enter_usb_disk_mode(
            bootloader.list_rpiboot_boards(sys_usb_root=bench.root)[0],
            rpiboot_bin="/usr/bin/rpiboot",
            gadget_dir=gadget,
            sys_usb_root=bench.root,
            sudo_non_interactive=True,
            runner=_refused,
            progress_fn=bench.progress,
            monotonic=bench.monotonic,
            sleep_fn=bench.sleep,
        )
    assert len(calls) == 1
    assert bench.messages == []
