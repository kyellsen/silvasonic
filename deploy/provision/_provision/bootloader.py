"""Raspberry Pi 5 USB boot-mode discovery, bootloader update, and cache (usb1, D1-D4, R2-R3).

Standard library only (Python 3.12+). All sysfs USB access, ``debugfs`` reads,
isolated ``python3 -I`` invocations, and ``rpiboot`` subprocesses go through
injectable paths and runners so unit tests never require a Pi, USB, or ``sudo``.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from _provision import ledger, poll, staging
from _provision.secrets import (
    SecretRedactor,
    ensure_foreground_sudo_auth,
    run_clean_subprocess,
    run_uninterruptible_subprocess,
)

#: Broadcom BCM2712 (Raspberry Pi 5) USB boot ROM vendor and product IDs (hex, lowercase).
RPI5_USB_VENDOR_ID: str = "0a5c"
RPI5_USB_PRODUCT_ID: str = "2712"

#: Default Linux sysfs USB devices root (injectable for tests).
DEFAULT_SYS_USB_ROOT: Path = Path("/sys/bus/usb/devices")

#: Number of trailing serial characters shown to the operator and stored in the ledger.
BOARD_SERIAL_SUFFIX_LEN: int = 6

#: Minimum Raspberry Pi 5 bootloader release date supporting A/B tryboot/autoboot.txt (R11 L5).
MIN_BOOTLOADER_DATE: str = "2025-03-10"

#: Default wait timeouts for initial board discovery and post-flash replug (D4, R2).
BOARD_WAIT_TIMEOUT_S: float = 60.0
REPLUG_PROMPT_AFTER_S: float = 10.0
REPLUG_WAIT_TIMEOUT_S: float = 120.0
#: How long a board must stay in USB boot mode before the next ``rpiboot`` starts. On the
#: first real board ``rpiboot`` hung when it started one second after the reconnect.
REPLUG_STABLE_S: float = 5.0
#: Operator step after which the tool goes on by itself.
REPLUG_STEPS: str = "unplug USB-C, hold the power button, reconnect USB-C, and release the button"
BOOTLOADER_RPIBOOT_TIMEOUT_S: int = 120
_TIMEOUT_EXIT_CODE: int = 124

#: Single repository bootloader configuration text (D2).
DEFAULT_BOOTLOADER_CONFIG_PATH: Path = (
    Path(__file__).resolve().parent.parent / "bootloader-config.txt"
)

#: Required D2 settings for every board.
REQUIRED_BOOTLOADER_SETTINGS: Mapping[str, str] = {
    "BOOT_ORDER": "0xf461",
    "PCIE_PROBE": "1",
    "POWER_OFF_ON_HALT": "0",
    "BOOT_UART": "0",
}

#: Firmware directories inside Debian's ``rpi-eeprom`` package inside ``root.img`` (D1).
_FIRMWARE_2712_CANDIDATE_DIRS: tuple[str, ...] = (
    "/usr/lib/firmware/raspberrypi/bootloader-2712/default",
    "/usr/lib/firmware/raspberrypi/bootloader-2712/latest",
    "/usr/lib/firmware/raspberrypi/bootloader-2712/critical",
    "/lib/firmware/raspberrypi/bootloader-2712/default",
    "/lib/firmware/raspberrypi/bootloader-2712/latest",
    "/lib/firmware/raspberrypi/bootloader-2712/critical",
)

_EEPROM_CONFIG_CANDIDATE_PATHS: tuple[str, ...] = (
    "/usr/bin/rpi-eeprom-config",
    "/bin/rpi-eeprom-config",
)

_PIEEPROM_FILENAME_RE: re.Pattern[str] = re.compile(r"^pieeprom-(\d{4}-\d{2}-\d{2})\.bin$")
_DEBUGFS_BANNER_RE: re.Pattern[str] = re.compile(r"^debugfs\s+\d+\.\d+")
_HEX_64_RE: re.Pattern[str] = re.compile(r"^[0-9a-f]{64}$")

BootloaderMode = Literal["auto", "always", "never"]
BootloaderStatus = Literal["written", "skipped"]
BootloaderSkipReason = Literal["already_current", "never"]

SubprocessRunner = Callable[..., subprocess.CompletedProcess[bytes]]
ProgressFn = Callable[[str], None]


class BootloaderError(RuntimeError):
    """Raised when USB board discovery or Pi 5 bootloader preparation/flashing fails."""


class BootloaderSudoRequiredError(BootloaderError):
    """Raised when ``sudo -n`` reports that re-authentication is required (mass1 R3)."""


class BootloaderInterruptedError(KeyboardInterrupt):
    """Raised on Ctrl-C during or immediately after a Pi 5 bootloader update (M1, L1)."""


@dataclass(frozen=True)
class UsbBootBoard:
    """One Raspberry Pi 5 currently in USB boot ROM mode (``0a5c:2712``)."""

    usb_port: str
    serial: str
    devnum: str | None = None

    @property
    def serial_suffix(self) -> str:
        """Trailing characters of the board serial for display and ledger (R2, R4-R6)."""
        clean = self.serial.strip().lower()
        return clean[-BOARD_SERIAL_SUFFIX_LEN:] if len(clean) > BOARD_SERIAL_SUFFIX_LEN else clean

    def describe(self) -> str:
        """Short one-line description with port and trailing serial characters."""
        return f"port {self.usb_port} serial ...{self.serial_suffix}"

    def to_public_dict(self) -> dict[str, str]:
        """Serialize public identification only (port + trailing serial characters, R6)."""
        return {
            "usb_port": self.usb_port,
            "serial_suffix": self.serial_suffix,
        }


@dataclass(frozen=True)
class BootloaderPayload:
    """Raw 2712 bootloader files extracted read-only from verified ``root.img`` (D1)."""

    date: str
    pieeprom_filename: str
    pieeprom_bytes: bytes
    recovery_bin_bytes: bytes
    recovery_dat_bytes: bytes | None
    eeprom_config_script_bytes: bytes


@dataclass(frozen=True)
class BuiltBootloader:
    """Staged recovery directory and built ``pieeprom.bin`` / ``pieeprom.sig`` (R3)."""

    date: str
    sha256: str
    staging_dir: Path
    pieeprom_path: Path
    sig_path: Path
    has_recovery_dat: bool


@dataclass(frozen=True)
class BootloaderOutcome:
    """Summary of the bootloader step for confirmation, output, and ledger (D3, R4, R5, R7)."""

    mode: BootloaderMode
    status: BootloaderStatus
    reason: BootloaderSkipReason | None
    date: str | None
    sha256: str | None
    seconds: float = 0.0

    def to_ledger_record(self) -> ledger.BootloaderRecord:
        """Convert to a :class:`ledger.BootloaderRecord`."""
        return ledger.BootloaderRecord(
            status=self.status,
            date=self.date,
            sha256=self.sha256,
            reason=self.reason,
        )

    def describe(self) -> str:
        """Concise human description for confirmation and end-of-write output."""
        if self.status == "written":
            hash_short = self.sha256[:12] if self.sha256 else "unknown"
            return f"written ({self.date or 'unknown'}, sha256={hash_short}...)"
        if self.reason == "never":
            return "skipped (--bootloader never)"
        hash_short = self.sha256[:12] if self.sha256 else "unknown"
        return f"skipped (already current, {self.date or 'unknown'}, sha256={hash_short}...)"


# ── Sysfs USB board discovery (R2, R6) ───────────────────────────────────────


def _read_sysfs_small_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return None


def list_rpiboot_boards(*, sys_usb_root: Path = DEFAULT_SYS_USB_ROOT) -> list[UsbBootBoard]:
    """Return every Raspberry Pi 5 currently in USB boot mode (``0a5c:2712``), sorted by port."""
    if not sys_usb_root.is_dir():
        return []
    found: list[UsbBootBoard] = []
    try:
        entries = sorted(sys_usb_root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    for entry in entries:
        name = entry.name
        # Skip USB interface entries (e.g. "1-2.1:1.0") and root hubs ("usb1").
        if ":" in name or name.startswith("usb"):
            continue
        vid = _read_sysfs_small_text(entry / "idVendor")
        pid = _read_sysfs_small_text(entry / "idProduct")
        if vid is None or pid is None:
            continue
        if vid.lower() != RPI5_USB_VENDOR_ID or pid.lower() != RPI5_USB_PRODUCT_ID:
            continue
        serial = _read_sysfs_small_text(entry / "serial")
        if not serial:
            continue
        devnum = _read_sysfs_small_text(entry / "devnum")
        found.append(UsbBootBoard(usb_port=name, serial=serial, devnum=devnum or None))
    return found


def _filter_boards(
    boards: list[UsbBootBoard],
    *,
    usb_port: str | None = None,
    board_suffix: str | None = None,
) -> list[UsbBootBoard]:
    matched = list(boards)
    if usb_port is not None:
        want_port = usb_port.strip()
        matched = [b for b in matched if b.usb_port == want_port]
    if board_suffix is not None:
        want_suffix = board_suffix.strip().lstrip(".").lower()
        if not want_suffix:
            raise BootloaderError("--board requires at least one trailing serial character")
        matched = [b for b in matched if b.serial.strip().lower().endswith(want_suffix)]
    return matched


def wait_for_rpiboot_board(
    *,
    usb_port: str | None = None,
    board_suffix: str | None = None,
    sys_usb_root: Path = DEFAULT_SYS_USB_ROOT,
    timeout_s: float = BOARD_WAIT_TIMEOUT_S,
    poll_interval_s: float = 0.25,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    progress_fn: ProgressFn | None = None,
    stop_check: Callable[[], bool] | None = None,
    max_polls: int | None = None,
) -> UsbBootBoard:
    """Find one Raspberry Pi 5 in USB boot mode via sysfs before any ``sudo`` (R2)."""
    if board_suffix is not None and not board_suffix.strip().lstrip("."):
        raise BootloaderError("--board requires at least one trailing serial character")
    if usb_port is not None and not usb_port.strip():
        raise BootloaderError("--usb-port must not be empty")

    budget = poll.PollBudget(
        monotonic=monotonic,
        timeout_s=timeout_s,
        max_polls=max_polls,
        stop_check=stop_check,
    )
    prompted = False

    while True:
        if budget.should_stop():
            raise BootloaderInterruptedError(
                "stopped while waiting for a Raspberry Pi 5 in USB boot mode"
            )
        all_boards = list_rpiboot_boards(sys_usb_root=sys_usb_root)
        matched = _filter_boards(all_boards, usb_port=usb_port, board_suffix=board_suffix)

        if len(matched) == 1:
            return matched[0]

        if len(matched) > 1:
            listing = ", ".join(b.describe() for b in matched)
            if usb_port is None and board_suffix is None:
                raise BootloaderError(
                    f"more than one Raspberry Pi 5 found in USB boot mode ({listing}); "
                    "pass --usb-port <port> or --board <serial-suffix> to choose one "
                    "(run 'provision.py boards' to list connected boards)"
                )
            raise BootloaderError(
                f"more than one Raspberry Pi 5 matched selector ({listing}); "
                "pass --usb-port <port> or more trailing characters to --board"
            )

        if budget.expired():
            secs = round(timeout_s)
            if usb_port is not None or board_suffix is not None:
                sel_parts = [
                    p
                    for p in (
                        f"USB port {usb_port}" if usb_port else None,
                        f"serial ...{board_suffix.strip().lstrip('.')}" if board_suffix else None,
                    )
                    if p is not None
                ]
                seen_note = (
                    f" (other boards present: {', '.join(b.describe() for b in all_boards)})"
                    if all_boards
                    else ""
                )
                raise BootloaderError(
                    f"no Raspberry Pi 5 found on {' and '.join(sel_parts)} in USB boot mode "
                    f"after {secs} s{seen_note}: unplug power, hold the power button, "
                    "connect a USB-C data cable, and try again"
                )
            raise BootloaderError(
                f"no Raspberry Pi 5 found in USB boot mode after {secs} s: "
                "unplug power (including PoE), hold the power button, connect a USB-C data cable "
                "to this workstation, and try again"
            )

        budget.record_poll("wait_for_rpiboot_board")
        if not prompted and progress_fn is not None:
            progress_fn(
                "Waiting for a Raspberry Pi 5 in USB boot mode "
                "(unplug power, hold its power button, connect USB-C)..."
            )
            prompted = True
        budget.sleep_and_track(sleep_fn, poll_interval_s)


def wait_for_board_replug(
    board: UsbBootBoard,
    *,
    pinned_usb_port: str | None = None,
    sys_usb_root: Path = DEFAULT_SYS_USB_ROOT,
    prompt_after_s: float = REPLUG_PROMPT_AFTER_S,
    timeout_s: float = REPLUG_WAIT_TIMEOUT_S,
    stable_s: float = REPLUG_STABLE_S,
    poll_interval_s: float = 0.25,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    progress_fn: ProgressFn | None = None,
    stop_check: Callable[[], bool] | None = None,
    max_polls: int | None = None,
) -> UsbBootBoard:
    """Wait for *board*'s serial to re-enter USB boot mode after flashing bootloader (D4).

    The board counts as returned once it has stayed present for *stable_s* seconds.
    """
    budget = poll.PollBudget(
        monotonic=monotonic,
        timeout_s=timeout_s,
        max_polls=max_polls,
        stop_check=stop_check,
    )
    saw_absent = False
    prompted_replug = False
    want_serial = board.serial.strip().lower()
    stable_devnum: str | None = None
    stable_since: float | None = None

    while True:
        if budget.should_stop():
            raise BootloaderInterruptedError(
                f"stopped while waiting for board ...{board.serial_suffix} to return in USB "
                "boot mode (bootloader is already updated and cached)"
            )
        candidates = [
            b
            for b in list_rpiboot_boards(sys_usb_root=sys_usb_root)
            if b.serial.strip().lower() == want_serial
            and (pinned_usb_port is None or b.usb_port == pinned_usb_port.strip())
        ]
        if not candidates:
            saw_absent = True
            stable_devnum = None
            stable_since = None
        else:
            current = candidates[0]
            # M2: do not accept a lingering stage-2 recovery USB enumeration that is about
            # to disconnect on recovery_reboot=1. The board must have disappeared or carry a
            # different (or unknown) devnum, and then remain present continuously for at
            # least `stable_s` seconds.
            if saw_absent or board.devnum is None or current.devnum != board.devnum:
                now_present = monotonic()
                if stable_since is None or current.devnum != stable_devnum:
                    stable_devnum = current.devnum
                    stable_since = now_present
                elif (now_present - stable_since) >= stable_s:
                    return current
            else:
                stable_devnum = None
                stable_since = None

        elapsed = budget.elapsed()
        if not prompted_replug and elapsed >= prompt_after_s and progress_fn is not None:
            progress_fn(
                f"Board ...{board.serial_suffix} not back in USB boot mode yet: {REPLUG_STEPS}."
            )
            prompted_replug = True

        if budget.expired():
            raise BootloaderError(
                f"board ...{board.serial_suffix} did not return in USB boot mode within "
                f"{round(timeout_s)} s after bootloader update; its bootloader is already "
                "updated and cached — unplug USB-C, hold the power button, reconnect USB-C, "
                "and repeat the command to write the medium"
            )
        budget.record_poll("wait_for_board_replug")
        budget.sleep_and_track(sleep_fn, poll_interval_s)


# ── Bootloader configuration (D2) ────────────────────────────────────────────


def load_bootloader_config(config_path: Path = DEFAULT_BOOTLOADER_CONFIG_PATH) -> str:
    """Read the repository's single bootloader configuration file (D2)."""
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BootloaderError(f"cannot read bootloader config {config_path}: {exc}") from exc
    validate_bootloader_config(text)
    return text


def parse_bootloader_config(text: str) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines from a Raspberry Pi EEPROM configuration text."""
    settings: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or (line.startswith("[") and line.endswith("]")):
            continue
        if "=" not in line:
            raise BootloaderError(f"invalid bootloader config line: {raw_line!r}")
        key, val = line.split("=", 1)
        settings[key.strip()] = val.strip()
    return settings


def validate_bootloader_config(text: str) -> dict[str, str]:
    """Validate that *text* satisfies D2 and never puts RPIBOOT (nibble ``3``) in BOOT_ORDER."""
    settings = parse_bootloader_config(text)
    boot_order = settings.get("BOOT_ORDER", "").lower()
    if boot_order.startswith("0x") and "3" in boot_order[2:]:
        raise BootloaderError(
            f"RPIBOOT (nibble 3) is forbidden in BOOT_ORDER ({boot_order!r}): "
            "it has no timeout and would hang a station"
        )
    for key, want_val in REQUIRED_BOOTLOADER_SETTINGS.items():
        got_val = settings.get(key)
        if got_val is None or got_val.lower() != want_val.lower():
            raise BootloaderError(
                f"bootloader config mismatch for {key}: expected {want_val!r}, got {got_val!r}"
            )
    return settings


def recovery_config_text(eeprom_config_text: str) -> str:
    """Return ``recovery.bin``'s ``config.txt`` that brings the board back into USB boot mode.

    ``set_reboot_order`` holds for one reboot only. It tries RPIBOOT (``3``) first and then
    the configured ``BOOT_ORDER``, so a board whose firmware declines RPIBOOT boots as before
    and the operator is asked to reconnect it.
    """
    boot_order = parse_bootloader_config(eeprom_config_text).get("BOOT_ORDER", "")
    try:
        reboot_order = (int(boot_order, 16) << 4) | 0x3
    except ValueError as exc:
        raise BootloaderError(f"invalid BOOT_ORDER in bootloader config: {boot_order!r}") from exc
    if reboot_order > 0xFFFFFFFF:
        raise BootloaderError(f"BOOT_ORDER {boot_order!r} leaves no room for one USB boot first")
    return f"recovery_reboot=1\nset_reboot_order=0x{reboot_order:x}\n"


# ── debugfs extraction from verified root.img (D1) ───────────────────────────


def _run_debugfs_status(
    root_img: Path,
    command: str,
    *,
    redactor: SecretRedactor | None = None,
) -> tuple[bool, bytes, str]:
    debugfs_bin = shutil.which("debugfs")
    if debugfs_bin is None:
        raise BootloaderError("debugfs (e2fsprogs) is required to read bootloader files")
    proc = run_clean_subprocess([debugfs_bin, "-R", command, str(root_img)], redactor=redactor)
    stderr_lines = [
        line.strip()
        for line in proc.stderr.decode("utf-8", errors="replace").splitlines()
        if line.strip() and not _DEBUGFS_BANNER_RE.match(line.strip())
    ]
    if proc.returncode != 0 or stderr_lines:
        return False, b"", "; ".join(stderr_lines) or f"exit status {proc.returncode}"
    return True, proc.stdout, ""


def _list_debugfs_dir_following_symlink(
    root_img: Path,
    inner_dir: str,
    *,
    redactor: SecretRedactor | None = None,
) -> list[str] | None:
    """List entries in *inner_dir* inside *root_img*, following directory symlinks via ``/.``."""
    ok, stdout, _err = _run_debugfs_status(
        root_img, f"ls -p {inner_dir.rstrip('/')}/.", redactor=redactor
    )
    if not ok:
        return None
    names: list[str] = []
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("/"):
            continue
        parts = line.split("/")
        if len(parts) >= 6:
            name = parts[5]
            if name and name not in {".", ".."}:
                names.append(name)
    return sorted(names)


def extract_bootloader_from_root_img(
    root_img: Path,
    *,
    redactor: SecretRedactor | None = None,
) -> BootloaderPayload:
    """Extract 2712 bootloader files and ``rpi-eeprom-config`` from verified ``root.img`` (D1)."""
    missing_msg = (
        "bundle root.img does not contain the Raspberry Pi 5 bootloader files (rpi-eeprom); "
        "cannot update the bootloader — use a bundle that includes rpi-eeprom, or pass "
        "--bootloader never to write the medium without updating the bootloader"
    )
    if not root_img.is_file():
        raise BootloaderError(f"verified root.img not found at {root_img}")

    chosen_dir: str | None = None
    chosen_entries: list[str] = []
    pieeprom_candidates: list[tuple[str, str]] = []

    for candidate_dir in _FIRMWARE_2712_CANDIDATE_DIRS:
        entries = _list_debugfs_dir_following_symlink(root_img, candidate_dir, redactor=redactor)
        if not entries:
            continue
        matches: list[tuple[str, str]] = []
        for entry_name in entries:
            m = _PIEEPROM_FILENAME_RE.match(entry_name)
            if m is not None:
                matches.append((m.group(1), entry_name))
        if matches and "recovery.bin" in entries:
            chosen_dir = candidate_dir
            chosen_entries = entries
            pieeprom_candidates = sorted(matches, key=lambda item: item[0])
            break

    if chosen_dir is None or not pieeprom_candidates:
        raise BootloaderError(missing_msg)

    latest_date, pieeprom_filename = pieeprom_candidates[-1]
    if latest_date < MIN_BOOTLOADER_DATE:
        raise BootloaderError(
            f"bundle bootloader {pieeprom_filename} ({latest_date}) is older than the minimum "
            f"required date {MIN_BOOTLOADER_DATE}: an older Raspberry Pi 5 bootloader cannot boot "
            "the A/B slot layout (tryboot / autoboot.txt); use a bundle with a newer rpi-eeprom "
            "package or pass --bootloader never"
        )
    ok_ee, pieeprom_bytes, _ = _run_debugfs_status(
        root_img, f"cat {chosen_dir}/{pieeprom_filename}", redactor=redactor
    )
    ok_rec, recovery_bin_bytes, _ = _run_debugfs_status(
        root_img, f"cat {chosen_dir}/recovery.bin", redactor=redactor
    )
    if not ok_ee or not pieeprom_bytes or not ok_rec or not recovery_bin_bytes:
        raise BootloaderError(missing_msg)

    recovery_dat_bytes: bytes | None = None
    if "recovery.dat" in chosen_entries:
        ok_dat, dat_raw, _ = _run_debugfs_status(
            root_img, f"cat {chosen_dir}/recovery.dat", redactor=redactor
        )
        if not ok_dat or not dat_raw:
            raise BootloaderError(
                f"failed to extract {chosen_dir}/recovery.dat from verified root.img"
            )
        recovery_dat_bytes = dat_raw

    script_bytes: bytes | None = None
    for cfg_path in _EEPROM_CONFIG_CANDIDATE_PATHS:
        ok_cfg, raw_cfg, _ = _run_debugfs_status(root_img, f"cat {cfg_path}", redactor=redactor)
        if ok_cfg and raw_cfg:
            script_bytes = raw_cfg
            break
    if script_bytes is None:
        raise BootloaderError(missing_msg)

    return BootloaderPayload(
        date=latest_date,
        pieeprom_filename=pieeprom_filename,
        pieeprom_bytes=pieeprom_bytes,
        recovery_bin_bytes=recovery_bin_bytes,
        recovery_dat_bytes=recovery_dat_bytes,
        eeprom_config_script_bytes=script_bytes,
    )


# ── Build staged recovery directory with python3 -I (R3) ─────────────────────


def _build_signed_pieeprom(
    payload: BootloaderPayload,
    staging_dir: Path,
    *,
    config_text: str | None = None,
    config_path: Path = DEFAULT_BOOTLOADER_CONFIG_PATH,
    python_executable: str = sys.executable,
    runner: SubprocessRunner = run_clean_subprocess,
    now_ts: int | None = None,
    redactor: SecretRedactor | None = None,
) -> tuple[Path, Path, str]:
    """Embed D2 config into ``pieeprom.bin``, verify read-back, and sign ``pieeprom.sig``."""
    effective_config = (
        config_text if config_text is not None else load_bootloader_config(config_path)
    )
    expected_settings = validate_bootloader_config(effective_config)

    src_pieeprom = staging_dir / ".pieeprom-src.bin"
    bootconf_file = staging_dir / ".bootconf.txt"
    script_file = staging_dir / ".rpi-eeprom-config"

    pieeprom_out = staging_dir / "pieeprom.bin"
    sig_path = staging_dir / "pieeprom.sig"

    src_pieeprom.write_bytes(payload.pieeprom_bytes)
    bootconf_file.write_text(effective_config, encoding="utf-8")
    script_file.write_bytes(payload.eeprom_config_script_bytes)
    os.chmod(script_file, 0o700)

    embed_cmd = [
        python_executable,
        "-I",
        str(script_file),
        "--config",
        str(bootconf_file),
        "--out",
        str(pieeprom_out),
        str(src_pieeprom),
    ]
    proc = runner(embed_cmd, redactor=redactor)
    if proc.returncode != 0 or not pieeprom_out.is_file():
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        if redactor is not None:
            err = redactor.redact(err)
        raise BootloaderError(
            f"rpi-eeprom-config failed to embed bootloader configuration "
            f"(exit {proc.returncode}): {err or 'no output'}"
        )

    readback_cmd = [python_executable, "-I", str(script_file), str(pieeprom_out)]
    rb_proc = runner(readback_cmd, redactor=redactor)
    if rb_proc.returncode != 0:
        err = rb_proc.stderr.decode("utf-8", errors="replace").strip()
        if redactor is not None:
            err = redactor.redact(err)
        raise BootloaderError(
            f"rpi-eeprom-config failed to read back built pieeprom.bin "
            f"(exit {rb_proc.returncode}): {err or 'no output'}"
        )
    readback_text = rb_proc.stdout.decode("utf-8", errors="replace")
    readback_settings = validate_bootloader_config(readback_text)
    if readback_settings != expected_settings:
        raise BootloaderError(
            "bootloader config read back from built pieeprom.bin differs from expected D2 config"
        )

    pieeprom_sha256 = hashlib.sha256(pieeprom_out.read_bytes()).hexdigest()
    ts_value = int(time.time()) if now_ts is None else int(now_ts)
    sig_path.write_text(f"{pieeprom_sha256}\nts: {ts_value}\n", encoding="ascii")
    return pieeprom_out, sig_path, pieeprom_sha256


def build_bootloader_staging_dir(
    payload: BootloaderPayload,
    staging_dir: Path,
    *,
    config_text: str | None = None,
    config_path: Path = DEFAULT_BOOTLOADER_CONFIG_PATH,
    python_executable: str = sys.executable,
    runner: SubprocessRunner = run_clean_subprocess,
    now_ts: int | None = None,
    redactor: SecretRedactor | None = None,
    return_to_usb_boot: bool = False,
) -> BuiltBootloader:
    """Populate private *staging_dir* for ``rpiboot``, embed D2 config, and sign (D2, R3).

    With *return_to_usb_boot* the board reboots into USB boot mode once after the flash.
    """
    bootcode5_path = staging_dir / "bootcode5.bin"
    recovery_cfg_path = staging_dir / "config.txt"

    bootcode5_path.write_bytes(payload.recovery_bin_bytes)
    has_recovery_dat = payload.recovery_dat_bytes is not None
    if payload.recovery_dat_bytes is not None:
        (staging_dir / "recovery.dat").write_bytes(payload.recovery_dat_bytes)
    recovery_cfg = "recovery_reboot=1\n"
    if return_to_usb_boot:
        recovery_cfg = recovery_config_text(
            config_text if config_text is not None else load_bootloader_config(config_path)
        )
    recovery_cfg_path.write_text(recovery_cfg, encoding="ascii")

    pieeprom_out, sig_path, pieeprom_sha256 = _build_signed_pieeprom(
        payload,
        staging_dir,
        config_text=config_text,
        config_path=config_path,
        python_executable=python_executable,
        runner=runner,
        now_ts=now_ts,
        redactor=redactor,
    )

    return BuiltBootloader(
        date=payload.date,
        sha256=pieeprom_sha256,
        staging_dir=staging_dir,
        pieeprom_path=pieeprom_out,
        sig_path=sig_path,
        has_recovery_dat=has_recovery_dat,
    )


def build_bootloader_card_staging_dir(
    payload: BootloaderPayload,
    staging_dir: Path,
    *,
    config_text: str | None = None,
    config_path: Path = DEFAULT_BOOTLOADER_CONFIG_PATH,
    python_executable: str = sys.executable,
    runner: SubprocessRunner = run_clean_subprocess,
    now_ts: int | None = None,
    redactor: SecretRedactor | None = None,
) -> BuiltBootloader:
    """Populate private *staging_dir* for an SD bootloader recovery card (mass1 R9).

    Writes ``recovery.bin``, optional ``recovery.dat``, ``pieeprom.bin`` (never
    ``.upd``, so the card remains reusable across boards), ``pieeprom.sig``, and
    ``config.txt`` (``recovery_reboot=0`` so the board signals completion with a
    fast green LED).
    """
    (staging_dir / "recovery.bin").write_bytes(payload.recovery_bin_bytes)
    has_recovery_dat = payload.recovery_dat_bytes is not None
    if payload.recovery_dat_bytes is not None:
        (staging_dir / "recovery.dat").write_bytes(payload.recovery_dat_bytes)
    (staging_dir / "config.txt").write_text("recovery_reboot=0\n", encoding="ascii")

    pieeprom_out, sig_path, pieeprom_sha256 = _build_signed_pieeprom(
        payload,
        staging_dir,
        config_text=config_text,
        config_path=config_path,
        python_executable=python_executable,
        runner=runner,
        now_ts=now_ts,
        redactor=redactor,
    )

    return BuiltBootloader(
        date=payload.date,
        sha256=pieeprom_sha256,
        staging_dir=staging_dir,
        pieeprom_path=pieeprom_out,
        sig_path=sig_path,
        has_recovery_dat=has_recovery_dat,
    )


# ── Workstation bootloader cache (D3, R6) ────────────────────────────────────


def default_bootloader_cache_path(cache_dir: Path) -> Path:
    """Return path to the workstation bootloader state file beside the provisioning cache (D3)."""
    return cache_dir / "bootloaders.json"


def _lock_path_for_cache(cache_path: Path) -> Path:
    return cache_path.with_name(f".{cache_path.name}.lock")


_CACHE_THREAD_LOCK = threading.Lock()


@contextlib.contextmanager
def _exclusive_cache_lock(cache_path: Path) -> Any:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _lock_path_for_cache(cache_path)
    with _CACHE_THREAD_LOCK:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _quarantine_damaged_cache_unlocked(
    cache_path: Path,
    *,
    reason: str,
    progress_fn: ProgressFn | None = None,
) -> Path | None:
    """Move a damaged ``bootloaders.json`` aside so it never blocks flashing (R11 L3)."""
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    aside = cache_path.with_name(f"{cache_path.name}.corrupt.{ts}")
    suffix = 1
    while aside.exists():
        aside = cache_path.with_name(f"{cache_path.name}.corrupt.{ts}.{suffix}")
        suffix += 1
    moved_to: Path | None = None
    try:
        os.replace(cache_path, aside)
        moved_to = aside
    except OSError:
        with contextlib.suppress(OSError):
            cache_path.unlink(missing_ok=True)
    moved_note = f" (moved aside to {moved_to.name})" if moved_to is not None else " (removed)"
    msg = (
        f"Warning: damaged bootloader record {cache_path} ({reason}){moved_note}; "
        "the board will be flashed once more."
    )
    if progress_fn is not None:
        progress_fn(msg)
    else:
        print(msg, file=sys.stderr)
    return moved_to


def _read_cache_unlocked(
    cache_path: Path,
    *,
    progress_fn: ProgressFn | None = None,
) -> dict[str, dict[str, str]]:
    try:
        st = os.lstat(cache_path)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise BootloaderError(f"cannot stat bootloader cache {cache_path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise BootloaderError(f"refusing symlink or non-regular bootloader cache: {cache_path}")
    try:
        raw_text = cache_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        _quarantine_damaged_cache_unlocked(
            cache_path, reason=f"invalid UTF-8: {exc}", progress_fn=progress_fn
        )
        return {}
    except OSError as exc:
        raise BootloaderError(f"cannot read bootloader cache {cache_path}: {exc}") from exc
    try:
        doc = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        _quarantine_damaged_cache_unlocked(
            cache_path, reason=f"invalid JSON: {exc}", progress_fn=progress_fn
        )
        return {}
    if not isinstance(doc, dict):
        _quarantine_damaged_cache_unlocked(
            cache_path, reason="top-level JSON is not an object", progress_fn=progress_fn
        )
        return {}
    boards = doc.get("boards", {})
    if not isinstance(boards, dict):
        _quarantine_damaged_cache_unlocked(
            cache_path, reason="malformed 'boards' mapping", progress_fn=progress_fn
        )
        return {}
    out: dict[str, dict[str, str]] = {}
    for k, v in boards.items():
        if isinstance(k, str) and isinstance(v, dict):
            out[k.lower()] = {str(ik): str(iv) for ik, iv in v.items() if isinstance(iv, str)}
    return out


def count_boards_with_bootloader(
    cache_path: Path,
    *,
    sha256: str,
    progress_fn: ProgressFn | None = None,
) -> int:
    """Count distinct boards in *cache_path* recorded with bootloader *sha256* (D3a)."""
    if not cache_path.exists():
        return 0
    target = sha256.strip().lower()
    with _exclusive_cache_lock(cache_path):
        boards = _read_cache_unlocked(cache_path, progress_fn=progress_fn)
    return sum(1 for entry in boards.values() if entry.get("sha256", "").lower() == target)


def is_board_bootloader_current(
    cache_path: Path,
    *,
    serial: str,
    sha256: str,
    progress_fn: ProgressFn | None = None,
) -> bool:
    """Return True iff *serial* was already flashed with *sha256* on this workstation (D3)."""
    if not cache_path.exists():
        return False
    with _exclusive_cache_lock(cache_path):
        boards = _read_cache_unlocked(cache_path, progress_fn=progress_fn)
    entry = boards.get(serial.strip().lower())
    return entry is not None and entry.get("sha256", "").lower() == sha256.lower()


def _write_cache_unlocked(cache_path: Path, boards: Mapping[str, Mapping[str, str]]) -> None:
    payload = (
        json.dumps({"schema_version": 1, "boards": dict(boards)}, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    tmp_path = cache_path.with_name(f".{cache_path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        fd = os.open(
            tmp_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, cache_path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise BootloaderError(f"cannot write bootloader cache {cache_path}: {exc}") from exc


def invalidate_board_bootloader(
    cache_path: Path,
    *,
    serial: str,
    progress_fn: ProgressFn | None = None,
) -> None:
    """Remove any cached bootloader record for *serial* before starting a flash (M1)."""
    if not cache_path.exists():
        return
    key = serial.strip().lower()
    with _exclusive_cache_lock(cache_path):
        boards = _read_cache_unlocked(cache_path, progress_fn=progress_fn)
        if key in boards:
            del boards[key]
            _write_cache_unlocked(cache_path, boards)


def record_board_bootloader(
    cache_path: Path,
    *,
    serial: str,
    sha256: str,
    date: str,
    progress_fn: ProgressFn | None = None,
) -> None:
    """Atomically record that *serial* now carries bootloader *sha256* (*date*) (D3, R6)."""
    with _exclusive_cache_lock(cache_path):
        boards = _read_cache_unlocked(cache_path, progress_fn=progress_fn)
        boards[serial.strip().lower()] = {
            "sha256": sha256.lower(),
            "date": date,
            "updated_at": ledger.utc_now_iso(),
        }
        _write_cache_unlocked(cache_path, boards)


def plan_board_bootloader_action(
    board: UsbBootBoard,
    *,
    payload: BootloaderPayload | None,
    mode: BootloaderMode,
    cache_path: Path,
    config_path: Path = DEFAULT_BOOTLOADER_CONFIG_PATH,
    staging_base: Path = staging.DEFAULT_STAGING_BASE,
    python_runner: SubprocessRunner = run_clean_subprocess,
    progress_fn: ProgressFn | None = None,
    redactor: SecretRedactor | None = None,
) -> tuple[bool, str]:
    """Determine whether *board*'s bootloader will be written and describe it for L1 consent."""
    if mode == "never" or payload is None:
        return False, "skipped (--bootloader never)"
    with staging.private_staging_dir(
        prefix="silvasonic-bootloader-",
        staging_base=staging_base,
    ) as priv_root:
        built = build_bootloader_staging_dir(
            payload,
            priv_root,
            config_path=config_path,
            runner=python_runner,
            redactor=redactor,
        )
        if mode == "auto" and is_board_bootloader_current(
            cache_path, serial=board.serial, sha256=built.sha256, progress_fn=progress_fn
        ):
            return (
                False,
                f"already current ({built.date}, sha256={built.sha256[:12]}...; will be skipped)",
            )
        return (
            True,
            f"will be written ({built.date}, sha256={built.sha256[:12]}...)",
        )


# ── Flashing via rpiboot -j and metadata verification (R3) ───────────────────


def _recovery_hint(board: UsbBootBoard) -> str:
    return (
        f"repeat the command for board ...{board.serial_suffix} "
        "(unplug USB-C, hold the power button, reconnect USB-C): "
        "the Raspberry Pi 5 boot ROM is read-only and can always be recovered"
    )


def _read_rpiboot_metadata(meta_dir: Path, *, board: UsbBootBoard) -> dict[str, Any]:
    """Read ``<meta_dir>/<SERIAL>.json`` written by ``rpiboot -j`` (case-insensitive)."""
    if not meta_dir.is_dir():
        raise BootloaderError(
            f"rpiboot metadata directory missing after bootloader flash; {_recovery_hint(board)}"
        )
    want_stem = board.serial.strip().lower()
    json_files = sorted(
        p for p in meta_dir.iterdir() if p.is_file() and p.suffix.lower() == ".json"
    )
    target: Path | None = None
    for candidate in json_files:
        if candidate.stem.strip().lower() == want_stem:
            target = candidate
            break
    if target is None and len(json_files) == 1:
        target = json_files[0]
    if target is None:
        raise BootloaderError(
            f"rpiboot did not write metadata JSON for board ...{board.serial_suffix}; "
            f"{_recovery_hint(board)}"
        )
    try:
        doc = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BootloaderError(
            f"cannot read rpiboot metadata {target.name} ({exc}); {_recovery_hint(board)}"
        ) from exc
    if not isinstance(doc, dict):
        raise BootloaderError(
            f"rpiboot metadata {target.name} is not a JSON object; {_recovery_hint(board)}"
        )
    return doc


def flash_bootloader_rpiboot(
    rpiboot_bin: str,
    built: BuiltBootloader,
    *,
    board: UsbBootBoard,
    meta_dir: Path,
    timeout_s: int = BOOTLOADER_RPIBOOT_TIMEOUT_S,
    sudo_non_interactive: bool = False,
    runner: SubprocessRunner = run_clean_subprocess,
    redactor: SecretRedactor | None = None,
    progress_fn: ProgressFn | None = None,
    interrupted_flag: list[bool] | None = None,
    _foreground_sudo_validated: bool = False,
) -> dict[str, Any]:
    """Flash *built* bootloader to *board* via ``rpiboot -i <serial> -d <dir> -j <meta>`` (R3)."""
    if timeout_s <= 0:
        raise BootloaderError(f"rpiboot timeout must be positive, got {timeout_s}")

    use_uninterruptible = runner is run_clean_subprocess
    effective_non_interactive = sudo_non_interactive
    foreground_sudo_validated = False
    if use_uninterruptible and not sudo_non_interactive:
        if not _foreground_sudo_validated and not ensure_foreground_sudo_auth(redactor=redactor):
            raise BootloaderError(
                f"sudo authentication failed; refusing to flash bootloader on board "
                f"...{board.serial_suffix}"
            )
        effective_non_interactive = True
        foreground_sudo_validated = True

    sudo_prefix = ["sudo", "-n"] if effective_non_interactive else ["sudo"]
    cmd = [
        *sudo_prefix,
        "timeout",
        str(timeout_s),
        rpiboot_bin,
        "-i",
        board.serial,
        "-d",
        str(built.staging_dir),
        "-j",
        str(meta_dir),
    ]

    def _emit_flash_notice(msg: str) -> None:
        if progress_fn is not None:
            progress_fn(msg)
        else:
            print(msg, file=sys.stderr, flush=True)

    was_interrupted = False
    try:
        if use_uninterruptible:

            def _on_ctrl_c(count: int) -> None:
                if count == 1:
                    _emit_flash_notice(
                        f"Interrupt received: letting the running bootloader flash on board "
                        f"...{board.serial_suffix} finish within its time limit "
                        f"(at most {timeout_s} s) before exiting. Keep the board connected."
                    )
                else:
                    _emit_flash_notice(
                        f"Second interrupt received: a running bootloader flash on board "
                        f"...{board.serial_suffix} is never cut off; waiting for it to finish "
                        f"within its time limit (at most {timeout_s} s) before exiting. Keep the "
                        "board connected."
                    )

            proc, was_interrupted = run_uninterruptible_subprocess(
                cmd,
                redactor=redactor,
                timeout=float(timeout_s) + 15.0,
                on_interrupt=_on_ctrl_c,
            )
        else:
            proc = runner(cmd, redactor=redactor, timeout=None)
    except FileNotFoundError as exc:
        raise BootloaderError(f"required tool not found for rpiboot: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise BootloaderError(
            f"rpiboot bootloader flash timed out after {timeout_s} s; {_recovery_hint(board)}"
        ) from exc

    if was_interrupted and interrupted_flag is not None:
        interrupted_flag[0] = True

    if proc.returncode == _TIMEOUT_EXIT_CODE:
        raise BootloaderError(
            f"rpiboot bootloader flash timed out after {timeout_s} s; {_recovery_hint(board)}"
        )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        if redactor is not None:
            err = redactor.redact(err)
        is_sudo_pw_err = (
            "a password is required" in err.lower()
            or "password is required" in err.lower()
            or "no tty present" in err.lower()
        )
        if sudo_non_interactive and is_sudo_pw_err:
            raise BootloaderSudoRequiredError(f"sudo re-authentication required: {err}")
        detail = f": {err}" if err else ""
        timeout_zero_hint = (
            "; sudo rejected non-interactive authentication immediately after 'sudo -v' — "
            "check whether sudoers sets timestamp_timeout=0"
            if (foreground_sudo_validated and is_sudo_pw_err)
            else ""
        )
        raise BootloaderError(
            f"rpiboot bootloader flash failed (exit {proc.returncode}{detail})"
            f"{timeout_zero_hint}; {_recovery_hint(board)}"
        )

    meta = _read_rpiboot_metadata(meta_dir, board=board)
    update_status = meta.get("EEPROM_UPDATE")
    if not isinstance(update_status, str) or update_status.strip().upper() != "SUCCESS":
        raise BootloaderError(
            f"bootloader update did not report success "
            f"(EEPROM_UPDATE={update_status!r}); {_recovery_hint(board)}"
        )

    reported_hash = meta.get("EEPROM_HASH")
    if reported_hash is not None and (
        not isinstance(reported_hash, str)
        or not _HEX_64_RE.fullmatch(reported_hash.strip().lower())
        or reported_hash.strip().lower() != built.sha256.lower()
    ):
        raise BootloaderError(
            f"bootloader EEPROM_HASH mismatch after flash "
            f"(expected {built.sha256}, got {reported_hash!r}); {_recovery_hint(board)}"
        )
    return meta


# ── End-to-end bootloader orchestration (D1-D4, R3) ──────────────────────────


def ensure_board_bootloader(
    board: UsbBootBoard,
    *,
    root_img: Path,
    mode: BootloaderMode = "auto",
    rpiboot_bin: str,
    cache_path: Path,
    pinned_usb_port: str | None = None,
    config_path: Path = DEFAULT_BOOTLOADER_CONFIG_PATH,
    sys_usb_root: Path = DEFAULT_SYS_USB_ROOT,
    staging_base: Path = staging.DEFAULT_STAGING_BASE,
    rpiboot_timeout_s: int = BOOTLOADER_RPIBOOT_TIMEOUT_S,
    replug_prompt_after_s: float = REPLUG_PROMPT_AFTER_S,
    replug_timeout_s: float = REPLUG_WAIT_TIMEOUT_S,
    rpiboot_runner: SubprocessRunner = run_clean_subprocess,
    python_runner: SubprocessRunner = run_clean_subprocess,
    progress_fn: ProgressFn | None = None,
    redactor: SecretRedactor | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    sudo_non_interactive: bool = False,
    wait_for_replug: bool = True,
    stop_check: Callable[[], bool] | None = None,
    pre_flash_stop_check: Callable[[], bool] | None = None,
    pre_extracted_payload: BootloaderPayload | None = None,
) -> tuple[UsbBootBoard, BootloaderOutcome]:
    """Ensure *board* has the verified bundle's bootloader + D2 config, then wait for replug."""
    if mode == "never":
        return board, BootloaderOutcome(
            mode="never",
            status="skipped",
            reason="never",
            date=None,
            sha256=None,
            seconds=0.0,
        )

    t0 = monotonic()
    payload = (
        pre_extracted_payload
        if pre_extracted_payload is not None
        else extract_bootloader_from_root_img(root_img, redactor=redactor)
    )

    with staging.private_staging_dir(
        prefix="silvasonic-bootloader-",
        staging_base=staging_base,
    ) as priv_root:
        flash_dir = priv_root / "recovery"
        meta_dir = priv_root / "meta"
        os.mkdir(flash_dir, 0o700)
        os.mkdir(meta_dir, 0o700)

        built = build_bootloader_staging_dir(
            payload,
            flash_dir,
            config_path=config_path,
            runner=python_runner,
            redactor=redactor,
            return_to_usb_boot=wait_for_replug,
        )

        if mode == "auto" and is_board_bootloader_current(
            cache_path, serial=board.serial, sha256=built.sha256, progress_fn=progress_fn
        ):
            if progress_fn is not None:
                progress_fn(
                    f"Bootloader on board ...{board.serial_suffix} is already current "
                    f"({built.date}, sha256={built.sha256[:12]}...); skipping update."
                )
            return board, BootloaderOutcome(
                mode="auto",
                status="skipped",
                reason="already_current",
                date=built.date,
                sha256=built.sha256,
                seconds=max(0.0, monotonic() - t0),
            )

        # Review 2 F2: never start a new bootloader flash (or invalidate the cache) if
        # an interrupt / stop arrived while building or signing the EEPROM image.
        active_pre_flash_stop = (
            pre_flash_stop_check if pre_flash_stop_check is not None else stop_check
        )
        if active_pre_flash_stop is not None and active_pre_flash_stop():
            raise BootloaderInterruptedError(
                f"stopped before flashing bootloader on board ...{board.serial_suffix} "
                "(board and medium untouched)"
            )

        if progress_fn is not None:
            progress_fn(
                f"Updating Raspberry Pi 5 bootloader on board ...{board.serial_suffix} "
                f"(port {board.usb_port}, release {built.date})..."
            )
        # Validate sudo in the foreground BEFORE invalidating bootloaders.json so a failed
        # or cancelled password prompt never drops the board's cached record (review_1 F1).
        foreground_sudo_validated = False
        if rpiboot_runner is run_clean_subprocess and not sudo_non_interactive:
            if not ensure_foreground_sudo_auth(redactor=redactor):
                raise BootloaderError(
                    f"sudo authentication failed; refusing to flash bootloader on board "
                    f"...{board.serial_suffix}"
                )
            foreground_sudo_validated = True

        # M1: invalidate any prior cache entry BEFORE flashing so a failed or interrupted
        # re-flash can never be mistaken for an up-to-date bootloader on the next auto run.
        invalidate_board_bootloader(cache_path, serial=board.serial, progress_fn=progress_fn)
        flash_interrupted = [False]
        try:
            flash_bootloader_rpiboot(
                rpiboot_bin,
                built,
                board=board,
                meta_dir=meta_dir,
                timeout_s=rpiboot_timeout_s,
                sudo_non_interactive=sudo_non_interactive,
                runner=rpiboot_runner,
                redactor=redactor,
                progress_fn=progress_fn,
                interrupted_flag=flash_interrupted,
                _foreground_sudo_validated=foreground_sudo_validated,
            )
        except KeyboardInterrupt as exc:
            msg = (
                f"cancelled during bootloader update on board ...{board.serial_suffix} "
                f"(medium untouched; board bootloader update was interrupted and cache was "
                f"cleared — {_recovery_hint(board)})"
            )
            if progress_fn is not None:
                progress_fn(msg)
            raise BootloaderInterruptedError(msg) from exc
        record_board_bootloader(
            cache_path,
            serial=board.serial,
            sha256=built.sha256,
            date=built.date,
            progress_fn=progress_fn,
        )
        if flash_interrupted[0]:
            raise BootloaderInterruptedError(
                f"cancelled after bootloader update finished on board ...{board.serial_suffix} "
                f"(medium untouched; Raspberry Pi 5 bootloader ({built.date}) was updated and "
                "recorded in bootloaders.json)"
            )

    elapsed = max(0.0, monotonic() - t0)
    if not wait_for_replug:
        return board, BootloaderOutcome(
            mode=mode,
            status="written",
            reason=None,
            date=built.date,
            sha256=built.sha256,
            seconds=elapsed,
        )
    if progress_fn is not None:
        progress_fn(
            f"Bootloader updated ({built.date}, sha256={built.sha256[:12]}...). "
            f"Waiting for board ...{board.serial_suffix} to return in USB boot mode..."
        )
    try:
        returned_board = wait_for_board_replug(
            board,
            pinned_usb_port=pinned_usb_port,
            sys_usb_root=sys_usb_root,
            prompt_after_s=replug_prompt_after_s,
            timeout_s=replug_timeout_s,
            monotonic=monotonic,
            sleep_fn=sleep_fn,
            progress_fn=progress_fn,
            stop_check=stop_check,
        )
    except KeyboardInterrupt as exc:
        raise BootloaderInterruptedError(
            f"cancelled while waiting for board ...{board.serial_suffix} to return "
            f"(medium untouched; note: Raspberry Pi 5 bootloader ({built.date}) was already "
            f"updated and cached — {_recovery_hint(board)})"
        ) from exc
    return returned_board, BootloaderOutcome(
        mode=mode,
        status="written",
        reason=None,
        date=built.date,
        sha256=built.sha256,
        seconds=elapsed,
    )
