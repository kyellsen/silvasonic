"""Shared error type and asset path constants for ``silvasonic.test_utils.station_vm``."""

from __future__ import annotations

from pathlib import Path

#: Directory holding cloud image pins and in-guest VM helper scripts.
VM_ASSETS_DIR: Path = Path(__file__).resolve().parent / "assets"


class VmError(RuntimeError):
    """Raised when a station VM image, QEMU launch, audio, baseline, or slot step fails."""
