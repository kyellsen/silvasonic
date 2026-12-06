"""Hardware: the DeviceScanner reads a real USB microphone's vendor and product IDs.

Needs a connected USB-Audio device and skips without one. These tests are
**never** included in CI or ``just ci``; run them with a microphone attached:

    just test-hw
"""

from __future__ import annotations

import pathlib

import pytest
from silvasonic.controller.device_scanner import DeviceScanner

pytestmark = [
    pytest.mark.system_hw_auto,
]


@pytest.mark.skipif(
    not pathlib.Path("/proc/asound/cards").exists(),
    reason="/proc/asound/cards not found (not Linux or no ALSA)",
)
def test_scan_usb_devices_have_vendor_info() -> None:
    """USB-Audio devices carry vendor and product IDs (if sysfs is accessible)."""
    devices = DeviceScanner().scan_all()

    usb_devices = [d for d in devices if d.usb_vendor_id]
    if not usb_devices:
        pytest.skip("No USB-Audio devices with vendor info detected")

    for d in usb_devices:
        assert d.usb_vendor_id is not None
        assert d.usb_product_id is not None
        assert len(d.usb_vendor_id) == 4  # hex VID
