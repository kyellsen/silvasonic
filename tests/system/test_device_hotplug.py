"""Hardware-dependent system tests — require real USB microphone(s).

Tests the full device detection pipeline with real hardware:
``/proc/asound/cards`` + ``sysfs`` → DeviceScanner → ProfileMatcher → DB →
``RecorderConfigStore`` atomic config file verified by ``silvasonic-recorder check-config``.

These tests are **never** included in CI or ``just ci``.
Run manually with:

    just test-hw

Configuration via environment variables (see ``.env.example``):
- ``SILVASONIC_HW_PRIMARY_PROFILE``   — Primary mic profile slug (default: ``ultramic_384_evo``)
- ``SILVASONIC_HW_SECONDARY_PROFILE`` — Optional secondary mic profile slug

Skip conditions:
- No USB-Audio device detected → all tests skipped
- Primary/secondary mic not connected → respective tests skipped
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.native_reconciler import MicrophoneStateEvaluator
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.recorder_config import RecorderConfigStore
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._hw_helpers import (
    find_by_config,
    get_usb_devices,
    has_usb_audio_device,
    mic_connected,
    require_recorder_binary,
)
from .conftest import (
    PRIMARY_MIC,
    require_primary_mic,
)

pytestmark = [
    pytest.mark.system_hw_auto,
]


_USB_PRESENT = has_usb_audio_device()
_PRIMARY_CONNECTED = _USB_PRESENT and PRIMARY_MIC is not None and mic_connected(PRIMARY_MIC)


@pytest.mark.skipif(not _USB_PRESENT, reason="No USB-Audio device connected")
class TestRealDeviceDetection:
    """Verify DeviceScanner against real hardware."""

    def test_scanner_finds_usb_device(self) -> None:
        """DeviceScanner.scan_all() detects at least one USB-Audio device."""
        devices = get_usb_devices()
        assert len(devices) >= 1, "Expected at least 1 USB-Audio device in /proc/asound/cards"

        device = devices[0]
        assert device.alsa_card_index >= 0
        assert device.alsa_name, "ALSA name must not be empty"
        assert device.alsa_device.startswith("hw:"), (
            f"Expected 'hw:N,0', got '{device.alsa_device}'"
        )

    def test_usb_info_populated_from_sysfs(self) -> None:
        """DeviceScanner populates USB vendor/product info from sysfs."""
        devices = get_usb_devices()
        assert len(devices) >= 1

        device = devices[0]
        assert device.usb_vendor_id is not None, f"USB vendor ID missing for {device.alsa_name}"
        assert device.usb_product_id is not None, f"USB product ID missing for {device.alsa_name}"

    def test_stable_device_id_uses_usb_identity(self) -> None:
        """Stable device ID is based on USB identity, not ALSA card index."""
        devices = get_usb_devices()
        assert len(devices) >= 1

        device = devices[0]
        device_id = device.stable_device_id

        assert not device_id.startswith("alsa-card"), (
            f"Real USB device should not use ALSA fallback: {device_id}"
        )
        assert "-" in device_id, f"Expected '{{vendor}}'-'{{product}}'-... format, got: {device_id}"


@pytest.mark.skipif(not _USB_PRESENT, reason="No USB-Audio device connected")
class TestRealProfileMatching:
    """Verify ProfileMatcher against real hardware and DB."""

    async def test_profile_match_with_real_device(
        self,
        seeded_db: async_sessionmaker[AsyncSession],
    ) -> None:
        """Real USB device → ProfileMatcher finds a match in DB."""
        devices = get_usb_devices()
        assert len(devices) >= 1

        matcher = ProfileMatcher()
        async with seeded_db() as session:
            match_result = await matcher.match(devices[0], session)

        assert match_result.score >= 0
        assert match_result.score in {0, 50, 100}

    async def test_upsert_real_device_to_db(
        self,
        tmp_path: Path,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Real USB device can be upserted into the microphones table."""
        devices = get_usb_devices()
        assert len(devices) >= 1

        device_info = devices[0]
        async with session_factory() as session:
            microphone = await upsert_microphone(device_info, session)
            await session.commit()
            assert microphone.hardware_id == device_info.stable_device_id
            assert microphone.connection_state == "connected"
            assert microphone.model == device_info.alsa_name
            assert microphone.name == microphone.model


@pytest.mark.skipif(not _PRIMARY_CONNECTED, reason="Primary mic not connected")
class TestHardwareConfigCycle:
    """Full cycle: real USB device → match → DB → RecorderConfig file → binary check-config."""

    async def test_full_config_cycle_and_udev_identity_agreement(
        self,
        tmp_path: Path,
        seeded_db: async_sessionmaker[AsyncSession],
    ) -> None:
        """Detection → matching → DB upsert → config file → Rust check-config & udev-identify."""
        recorder_bin = require_recorder_binary()
        session_factory = seeded_db

        mic = require_primary_mic()
        devices = get_usb_devices()
        primary_devices = find_by_config(devices, mic)
        assert len(primary_devices) >= 1
        device_info = primary_devices[0]

        # Verify live host sysfs udev-identify agrees with Controller stable_device_id
        udev_proc = subprocess.run(
            [
                str(recorder_bin),
                "udev-identify",
                "--devpath",
                f"/class/sound/card{device_info.alsa_card_index}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert udev_proc.returncode == 0, udev_proc.stderr
        assert udev_proc.stdout.strip() == f"SILVASONIC_DEVICE_ID={device_info.stable_device_id}"

        matcher = ProfileMatcher()
        async with session_factory() as session:
            match_result = await matcher.match(device_info, session)

        if match_result.score < 100:
            pytest.skip(
                f"Primary mic ({device_info.alsa_name}) did not match "
                f"profile '{mic.slug}' (score={match_result.score})."
            )

        async with session_factory() as session:
            await upsert_microphone(
                device_info,
                session,
                profile_slug=match_result.profile_slug,
                enrollment_state="enrolled",
            )
            await session.commit()

        evaluator = MicrophoneStateEvaluator()
        async with session_factory() as session:
            configs = await evaluator.evaluate(session)

        matching = [c for c in configs if c.instance_id == device_info.stable_device_id]
        assert len(matching) == 1, (
            f"Expected 1 RecorderConfig for {device_info.stable_device_id}, got {len(matching)}"
        )

        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        sync_res = store.sync(matching)
        assert sync_res.written == frozenset({device_info.stable_device_id})
        cfg_file = config_dir / f"{device_info.stable_device_id}.json"
        assert cfg_file.is_file()

        check_proc = subprocess.run(
            [
                str(recorder_bin),
                "check-config",
                "--instance",
                device_info.stable_device_id,
                str(cfg_file),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert check_proc.returncode == 0, check_proc.stderr
