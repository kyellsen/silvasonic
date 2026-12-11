"""Shared hardware-detection helpers for system_hw_auto / system_hw_manual tests.

Centralises USB-Audio detection, device scanning, and config-based
filtering that was previously duplicated across test_device_hotplug.py,
test_hw_recording.py, and test_zz_manual_hotplug.py.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from silvasonic.controller.device_scanner import DeviceInfo, DeviceScanner

if TYPE_CHECKING:
    from .conftest import HwMicConfig

_REPO_ROOT = Path(__file__).resolve().parents[2]


def find_recorder_binary() -> Path | None:
    """Locate the native Rust ``silvasonic-recorder`` binary (ADR-0051)."""
    env_bin = os.environ.get("SILVASONIC_RECORDER_BIN")
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    for rel in (
        "target/release/silvasonic-recorder",
        "target/debug/silvasonic-recorder",
    ):
        candidate = _REPO_ROOT / rel
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    on_path = shutil.which("silvasonic-recorder")
    return Path(on_path) if on_path else None


def require_recorder_binary() -> Path:
    """Return the native Rust ``silvasonic-recorder`` binary, failing the test if absent."""
    binary = find_recorder_binary()
    if binary is None:
        pytest.fail(
            "Native silvasonic-recorder binary not built "
            "(build with `cargo build -p silvasonic-recorder` or set SILVASONIC_RECORDER_BIN)"
        )
    return binary


def verify_flac_integrity(path: Path) -> None:
    """Verify a FLAC file's stream and MD5 checksum with the ``flac`` CLI (mandatory)."""
    flac_bin = shutil.which("flac")
    if flac_bin is None:
        pytest.fail("`flac` CLI binary not found on PATH; cannot run mandatory `flac -t` check")
    verify = subprocess.run(
        [flac_bin, "-t", "-s", str(path)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert verify.returncode == 0, f"flac -t failed on {path.name}: {verify.stderr}"


def has_usb_audio_device() -> bool:
    """Check if any USB-Audio device is present in /proc/asound/cards."""
    try:
        text = Path("/proc/asound/cards").read_text()
        return "USB-Audio" in text
    except FileNotFoundError, PermissionError:
        return False


def get_usb_devices() -> list[DeviceInfo]:
    """Scan for real USB audio devices using the actual sysfs."""
    scanner = DeviceScanner()
    return scanner.scan_all()


def find_by_config(devices: list[DeviceInfo], mic: HwMicConfig) -> list[DeviceInfo]:
    """Filter devices by USB VID/PID from a mic config."""
    return [d for d in devices if d.usb_vendor_id == mic.vid and d.usb_product_id == mic.pid]


def mic_connected(mic: HwMicConfig) -> bool:
    """Check if a specific mic (by VID/PID) is currently connected."""
    return len(find_by_config(get_usb_devices(), mic)) > 0
