"""Interactive hot-plug tests — require physical unplug/re-plug actions.

These tests call ``input()`` and therefore MUST run last in the
``just test-hw`` pipeline.  They are separated from the automated tests
in ``test_device_hotplug.py`` so that all non-interactive tests finish
first — the developer only needs to be at the keyboard when these run.

File sorts alphabetically **after** ``test_hw_recording.py`` by design
(``zz_`` prefix).

All tests require ``-s`` flag (stdin capture disabled) for ``input()`` prompts.

Skip conditions:
- Primary mic not connected → single-mic tests skipped
- Both mics not connected → dual-mic tests skipped
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import typing
from pathlib import Path

import pytest
import soundfile as sf
import structlog
from silvasonic.controller.device_scanner import DeviceInfo
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.profile_matcher import ProfileMatcher
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._hw_helpers import (
    find_by_config,
    find_recorder_binary,
    get_usb_devices,
    has_usb_audio_device,
    mic_connected,
)
from .conftest import (
    PRIMARY_MIC as _PRIMARY_MIC,
)
from .conftest import (
    SECONDARY_MIC as _SECONDARY_MIC,
)
from .conftest import (
    HwMicConfig,
)

PRIMARY_MIC = typing.cast(HwMicConfig, _PRIMARY_MIC)
SECONDARY_MIC = typing.cast(HwMicConfig, _SECONDARY_MIC)

log = structlog.get_logger()

pytestmark = [
    pytest.mark.system_hw_manual,
]


_USB_PRESENT = has_usb_audio_device()
_PRIMARY_CONNECTED = _USB_PRESENT and PRIMARY_MIC is not None and mic_connected(PRIMARY_MIC)
_SECONDARY_CONNECTED = _USB_PRESENT and SECONDARY_MIC is not None and mic_connected(SECONDARY_MIC)
_BOTH_CONNECTED = _PRIMARY_CONNECTED and _SECONDARY_CONNECTED


# ---------------------------------------------------------------------------
# Terminal output helpers
# ---------------------------------------------------------------------------

_SETTLE_UNPLUG_S = 2
_SETTLE_REPLUG_S = 3
_W = 60  # box width

# Global step counter for interactive prompts.
_action_step = 0
_action_total = 0


def _init_action_counter() -> None:
    """Calculate total expected interactive prompts for the session."""
    global _action_total
    total = 0
    if _BOTH_CONNECTED:
        total += 4  # dual-mic suite only
    else:
        if _PRIMARY_CONNECTED:
            total += 2  # single primary
        if _SECONDARY_CONNECTED:
            total += 2  # single secondary
    if _PRIMARY_CONNECTED and find_recorder_binary() is not None:
        total += 2  # live Rust Recorder hot-plug recovery
    _action_total = total


_init_action_counter()


def _settle_wait(seconds: int, label: str = "Settling") -> None:
    """Show a live countdown during udev/ALSA settle time."""
    for remaining in range(seconds, 0, -1):
        sys.stdout.write(f"\r  ⏳ {label}… {remaining}s ")
        sys.stdout.flush()
        time.sleep(1)
    sys.stdout.write(f"\r  ⏳ {label}… done{' ' * 5}\n")
    sys.stdout.flush()


def _prompt_action(verb: str, mic_name: str) -> None:
    """Print a boxed action prompt with step counter and wait for Enter.

    Uses box-drawing characters for clear interactive UX.
    """
    global _action_step
    _action_step += 1
    step_label = (
        f"ACTION {_action_step}/{_action_total}" if _action_total else f"ACTION {_action_step}"
    )
    print()
    print(f"╔{'═' * (_W - 2)}╗")
    print(f"║  {step_label:^{_W - 4}}  ║")
    print(f"╠{'═' * (_W - 2)}╣")
    print(f"║  🔌 {verb} {mic_name:<{_W - 10}}║")
    print(f"╚{'═' * (_W - 2)}╝")
    input("  ⏎  Press Enter when ready… ")


def _assert_detected(mic: HwMicConfig, *, expect_count: int = 1) -> list[DeviceInfo]:
    """Assert *mic* is currently detected and return matched devices."""
    devices = get_usb_devices()
    found = find_by_config(devices, mic)
    assert len(found) == expect_count, (
        f"Expected exactly {expect_count} {mic.name} "
        f"(VID:{mic.vid} PID:{mic.pid}), "
        f"found {len(found)}. "
        f"All devices: {[d.alsa_name for d in devices]}"
    )
    return found


def _assert_gone(mic: HwMicConfig) -> None:
    """Assert *mic* is NOT detected (after unplug)."""
    devices = get_usb_devices()
    found = find_by_config(devices, mic)
    assert len(found) == 0, (
        f"{mic.name} still detected after unplug! Found: {[d.alsa_name for d in found]}"
    )
    log.info("test.device_gone", mic=mic.name)


def _assert_reappeared(mic: HwMicConfig) -> DeviceInfo:
    """Assert *mic* reappeared with a USB-based stable identity."""
    devices = get_usb_devices()
    found = find_by_config(devices, mic)
    assert len(found) == 1, (
        f"{mic.name} not found after re-plug! All devices: {[d.alsa_name for d in devices]}"
    )
    device = found[0]
    assert not device.stable_device_id.startswith("alsa-card"), (
        f"Stable ID should use USB identity, not ALSA fallback: {device.stable_device_id}"
    )
    log.info(
        "test.device_redetected",
        mic=mic.name,
        alsa_name=device.alsa_name,
        device=device.alsa_device,
        stable_id=device.stable_device_id,
        usb=f"VID:{device.usb_vendor_id} PID:{device.usb_product_id}",
    )
    return device


def _do_unplug(mic: HwMicConfig) -> None:
    """Prompt user to unplug *mic*, wait for settle, assert gone."""
    _prompt_action("UNPLUG", mic.name)
    _settle_wait(_SETTLE_UNPLUG_S, "udev settle")
    _assert_gone(mic)


def _do_replug(mic: HwMicConfig) -> DeviceInfo:
    """Prompt user to re-plug *mic*, wait for settle, assert reappeared."""
    _prompt_action("RE-PLUG", mic.name)
    _settle_wait(_SETTLE_REPLUG_S, "USB enumeration")
    return _assert_reappeared(mic)


# ---------------------------------------------------------------------------
# Test: Dual-Mic Detection (both mics connected simultaneously)
#
# These tests are AUTOMATED (no input() prompts) but are grouped here
# because they require both mics and share helpers with the hot-plug tests.
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not _BOTH_CONNECTED,
    reason="Dual-mic test requires both primary and secondary mic connected",
)
class TestDualMicDetection:
    """Verify simultaneous detection and matching of two different mic types.

    Skipped unless both primary and secondary mics are physically connected.
    """

    def test_both_mics_detected_simultaneously(self) -> None:
        """Scanner finds both configured mics at the same time."""
        assert PRIMARY_MIC is not None  # guarded by skipif
        assert SECONDARY_MIC is not None  # guarded by skipif
        log.info("test.section", title="Dual-Mic Detection")
        primary = _assert_detected(PRIMARY_MIC)
        secondary = _assert_detected(SECONDARY_MIC)
        log.info(
            "test.dual_mic_detected",
            primary_name=primary[0].alsa_name,
            primary_device=primary[0].alsa_device,
            primary_id=primary[0].stable_device_id,
            secondary_name=secondary[0].alsa_name,
            secondary_device=secondary[0].alsa_device,
            secondary_id=secondary[0].stable_device_id,
        )

    async def test_both_mics_matched_to_correct_profiles(
        self,
        seeded_db: async_sessionmaker[AsyncSession],
    ) -> None:
        """Each mic matches its own profile with score 100."""
        assert PRIMARY_MIC is not None
        assert SECONDARY_MIC is not None

        devices = get_usb_devices()
        primary = find_by_config(devices, PRIMARY_MIC)[0]
        secondary = find_by_config(devices, SECONDARY_MIC)[0]

        matcher = ProfileMatcher()
        async with seeded_db() as session:
            primary_match = await matcher.match(primary, session)
            secondary_match = await matcher.match(secondary, session)

        assert primary_match.score == 100, (
            f"{PRIMARY_MIC.name} should match with score 100, got {primary_match.score}"
        )
        assert primary_match.profile_slug == PRIMARY_MIC.slug, (
            f"Expected slug '{PRIMARY_MIC.slug}', got '{primary_match.profile_slug}'"
        )

        assert secondary_match.score == 100, (
            f"{SECONDARY_MIC.name} should match with score 100, got {secondary_match.score}"
        )
        assert secondary_match.profile_slug == SECONDARY_MIC.slug, (
            f"Expected slug '{SECONDARY_MIC.slug}', got '{secondary_match.profile_slug}'"
        )

        log.info(
            "test.profiles_matched",
            primary_profile=primary_match.profile_slug,
            primary_score=primary_match.score,
            secondary_profile=secondary_match.profile_slug,
            secondary_score=secondary_match.score,
        )

    async def test_both_mics_upserted_with_distinct_ids(
        self,
        tmp_path: Path,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Both devices get unique stable_device_ids and distinct DB entries."""
        assert PRIMARY_MIC is not None
        assert SECONDARY_MIC is not None

        devices = get_usb_devices()
        primary = find_by_config(devices, PRIMARY_MIC)[0]
        secondary = find_by_config(devices, SECONDARY_MIC)[0]

        # Stable IDs must be different
        assert primary.stable_device_id != secondary.stable_device_id, (
            f"Both mics have the same stable_device_id: {primary.stable_device_id}"
        )

        # Both can be upserted
        async with session_factory() as session:
            mic1 = await upsert_microphone(primary, session)
            mic2 = await upsert_microphone(secondary, session)
            await session.commit()
            assert mic1.id != mic2.id
            assert mic1.hardware_id != mic2.hardware_id

        log.info(
            "test.devices_upserted",
            primary_id=primary.stable_device_id,
            secondary_id=secondary.stable_device_id,
        )


# ---------------------------------------------------------------------------
# Test: Single-Mic Hot-Plug (interactive unplug/re-plug)
#
# Skipped when BOTH mics are connected — the dual-mic suite below covers
# the same assertions (disappears, reappears with stable ID) plus
# cross-isolation checks.  Running both would double manual prompts
# without additional coverage.
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _PRIMARY_CONNECTED, reason="Primary mic not connected")
@pytest.mark.skipif(
    _BOTH_CONNECTED,
    reason="Covered by TestDualMicHotPlug when both mics present",
)
class TestPrimaryMicHotPlug:
    """Interactive hot-plug tests for the primary microphone.

    These tests run in definition order and require physical interaction:
    1. Verify primary mic is detected.
    2. User unplugs → verify it disappears.
    3. User re-plugs → verify it reappears with same identity.

    Requires ``-s`` flag (stdin capture disabled) for ``input()`` prompts.
    """

    _id_before: str | None = None

    def test_primary_detected_before_unplug(self) -> None:
        """Primary mic must be present before hot-plug sequence."""
        assert PRIMARY_MIC is not None
        log.info("test.section", title=f"Single-Mic Hot-Plug · {PRIMARY_MIC.name}")
        found = _assert_detected(PRIMARY_MIC)
        TestPrimaryMicHotPlug._id_before = found[0].stable_device_id
        log.info(
            "test.device_present",
            mic=PRIMARY_MIC.name,
            stable_id=found[0].stable_device_id,
        )

    def test_primary_disappears_on_unplug(self) -> None:
        """After unplug, primary mic is gone from scan results."""
        assert PRIMARY_MIC is not None
        _do_unplug(PRIMARY_MIC)

    def test_primary_reappears_on_replug(self) -> None:
        """After re-plug, primary mic reappears with same stable USB identity."""
        assert PRIMARY_MIC is not None
        device = _do_replug(PRIMARY_MIC)
        assert TestPrimaryMicHotPlug._id_before is not None, (
            "BUG: test_primary_detected_before_unplug did not run first"
        )
        assert device.stable_device_id == TestPrimaryMicHotPlug._id_before, (
            f"Stable ID changed after replug: "
            f"{TestPrimaryMicHotPlug._id_before} → {device.stable_device_id}"
        )


@pytest.mark.skipif(
    not _SECONDARY_CONNECTED,
    reason="Secondary mic not configured or not connected",
)
@pytest.mark.skipif(
    _BOTH_CONNECTED,
    reason="Covered by TestDualMicHotPlug when both mics present",
)
class TestSecondaryMicHotPlug:
    """Optional interactive hot-plug tests for the secondary microphone.

    Skipped entirely if:
    - ``SILVASONIC_HW_SECONDARY_PROFILE`` is not set, OR
    - the secondary mic is not physically connected, OR
    - both mics are connected (dual-mic suite covers this).
    """

    def test_secondary_detected_before_unplug(self) -> None:
        """Secondary mic must be present before hot-plug sequence."""
        assert SECONDARY_MIC is not None  # guarded by skipif
        log.info("test.section", title=f"Single-Mic Hot-Plug · {SECONDARY_MIC.name}")
        found = _assert_detected(SECONDARY_MIC)
        log.info(
            "test.device_present",
            mic=SECONDARY_MIC.name,
            stable_id=found[0].stable_device_id,
        )

    def test_secondary_disappears_on_unplug(self) -> None:
        """After unplug, secondary mic is gone from scan results."""
        assert SECONDARY_MIC is not None
        _do_unplug(SECONDARY_MIC)

    def test_secondary_reappears_on_replug(self) -> None:
        """After re-plug, secondary mic reappears with stable USB identity."""
        assert SECONDARY_MIC is not None
        _do_replug(SECONDARY_MIC)


# ---------------------------------------------------------------------------
# Test: Dual-Mic Hot-Plug (interactive cross-unplug)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not _BOTH_CONNECTED,
    reason="Dual hot-plug requires both primary and secondary mic connected",
)
class TestDualMicHotPlug:
    """Interactive dual-mic hot-plug — unplug one while other stays.

    Tests that unplugging one mic does not affect the other.
    Both directions are tested (secondary first, then primary) because
    ALSA card-index renumbering can cause asymmetric behaviour.

    Requires ``-s`` flag for ``input()`` prompts.
    """

    _primary_id_before: str | None = None
    _secondary_id_before: str | None = None

    def test_unplug_secondary_primary_survives(self) -> None:
        """Unplug secondary → primary still detected, secondary gone."""
        assert PRIMARY_MIC is not None
        assert SECONDARY_MIC is not None
        log.info("test.section", title="Dual-Mic Hot-Plug · Cross-Isolation")

        # Capture stable IDs before any unplug
        pre_primary = _assert_detected(PRIMARY_MIC)
        pre_secondary = _assert_detected(SECONDARY_MIC)
        TestDualMicHotPlug._primary_id_before = pre_primary[0].stable_device_id
        TestDualMicHotPlug._secondary_id_before = pre_secondary[0].stable_device_id

        _prompt_action("UNPLUG", f"{SECONDARY_MIC.name}  ⚠ ONLY this one!")
        _settle_wait(_SETTLE_UNPLUG_S, "udev settle")

        _assert_gone(SECONDARY_MIC)
        _assert_detected(PRIMARY_MIC)
        log.info("test.isolation_ok", surviving=PRIMARY_MIC.name)

    def test_replug_secondary_both_detected(self) -> None:
        """Re-plug secondary → both mics detected again with same stable IDs."""
        assert PRIMARY_MIC is not None
        assert SECONDARY_MIC is not None
        device = _do_replug(SECONDARY_MIC)
        _assert_detected(PRIMARY_MIC)

        # F-4: Verify stable ID consistency after replug
        assert TestDualMicHotPlug._secondary_id_before is not None
        assert device.stable_device_id == TestDualMicHotPlug._secondary_id_before, (
            f"Secondary stable ID changed after replug: "
            f"{TestDualMicHotPlug._secondary_id_before} → {device.stable_device_id}"
        )
        log.info(
            "test.both_present",
            primary=PRIMARY_MIC.name,
            secondary=SECONDARY_MIC.name,
        )

    def test_unplug_primary_secondary_survives(self) -> None:
        """Unplug primary → secondary still detected, primary gone."""
        assert PRIMARY_MIC is not None
        assert SECONDARY_MIC is not None
        _prompt_action("UNPLUG", f"{PRIMARY_MIC.name}  ⚠ ONLY this one!")
        _settle_wait(_SETTLE_UNPLUG_S, "udev settle")

        _assert_gone(PRIMARY_MIC)
        _assert_detected(SECONDARY_MIC)
        log.info("test.isolation_ok", surviving=SECONDARY_MIC.name)

    def test_replug_primary_both_detected(self) -> None:
        """Re-plug primary → both mics detected with same stable IDs."""
        assert PRIMARY_MIC is not None
        assert SECONDARY_MIC is not None
        device = _do_replug(PRIMARY_MIC)
        sec_found = _assert_detected(SECONDARY_MIC)
        secondary = sec_found[0]

        # Extra: verify both have USB-based stable IDs
        for dev in [device, secondary]:
            assert not dev.stable_device_id.startswith("alsa-card"), (
                f"Stable ID should use USB identity: {dev.stable_device_id}"
            )

        # F-4: Verify stable ID consistency after replug
        assert TestDualMicHotPlug._primary_id_before is not None
        assert device.stable_device_id == TestDualMicHotPlug._primary_id_before, (
            f"Primary stable ID changed after replug: "
            f"{TestDualMicHotPlug._primary_id_before} → {device.stable_device_id}"
        )

        log.info(
            "test.hotplug_complete",
            primary_name=PRIMARY_MIC.name,
            primary_id=device.stable_device_id,
            secondary_name=SECONDARY_MIC.name,
            secondary_id=secondary.stable_device_id,
        )


# ---------------------------------------------------------------------------
# Test: Live Rust Recorder USB Hot-Plug Recovery (ADR-0051 §4)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _PRIMARY_CONNECTED, reason="Primary mic not connected")
class TestRecorderLiveHotPlug:
    """Interactive live hot-plug test of the native Rust ``silvasonic-recorder`` binary.

    Verifies ADR-0051 §4 criterion 2 on a real USB microphone (e.g. RØDE NT-USB
    with ``SILVASONIC_HW_PRIMARY_PROFILE=rode_nt_usb`` on the workstation):
    1. Native Rust Recorder captures valid lossless ``.flac`` segments live.
    2. Physical UNPLUG triggers ``ENODEV`` capture failure without deadlocking
       the ALSA capture thread (non-blocking ``pcm.wait``) and enters watchdog
       retry backoff.
    3. Physical RE-PLUG lets the watchdog recover automatically (when the
       kernel re-assigns the same ALSA card index) and produce fresh valid
       ``.flac`` segments — or, if ALSA renumbers the card, cleanly verifies
       the new device identity for Controller reconciliation.
    4. ``SIGTERM`` drains cleanly with exit code 0 and an empty ``.buffer/``.
    """

    def test_rust_recorder_recovers_across_usb_unplug_and_replug(self, tmp_path: Path) -> None:
        """Run native Rust Recorder across physical UNPLUG + RE-PLUG and clean SIGTERM."""
        assert PRIMARY_MIC is not None
        recorder_bin = find_recorder_binary()
        if recorder_bin is None:
            pytest.skip(
                "Native silvasonic-recorder binary not built "
                "(build with `cargo build -p silvasonic-recorder`)"
            )

        found_before = _assert_detected(PRIMARY_MIC)
        device_before = found_before[0]
        workspace = tmp_path / "recorder_hotplug"
        workspace.mkdir(parents=True, exist_ok=True)
        raw_dir = workspace / "data" / "raw"

        cfg_json = json.dumps(
            {
                "audio": {
                    "sample_rate_hz": PRIMARY_MIC.sample_rate_hz,
                    "channels": PRIMARY_MIC.channels,
                    "capture_channels": PRIMARY_MIC.capture_channels,
                    "sample_format": "S16LE",
                },
                "processing": {"gain_db": 0.0},
                "stream": {
                    "raw_enabled": True,
                    "processed_enabled": False,
                    "segment_duration_s": 2,
                },
            }
        )
        env = {
            **os.environ,
            "SILVASONIC_DEVELOPMENT_MODE": "false",
            "SILVASONIC_RECORDER_DEVICE": device_before.alsa_device,
            "SILVASONIC_RECORDER_WORKSPACE": str(workspace),
            "SILVASONIC_RECORDER_PORT": "0",
            "SILVASONIC_REDIS_URL": "",
            # Generous retry budget + fast backoff so user has plenty of time to replug
            "SILVASONIC_RECORDER_WATCHDOG_MAX_RESTARTS": "20",
            "SILVASONIC_RECORDER_WATCHDOG_BASE_BACKOFF_S": "0.5",
            "SILVASONIC_RECORDER_CONFIG_JSON": cfg_json,
        }

        proc = subprocess.Popen(
            [str(recorder_bin)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            # 1. Wait for at least 1 valid FLAC segment before unplug
            deadline = time.monotonic() + 15.0
            pre_flacs: list[Path] = []
            while time.monotonic() < deadline:
                pre_flacs = sorted(raw_dir.glob("*.flac")) if raw_dir.exists() else []
                if pre_flacs:
                    break
                assert proc.poll() is None, "Recorder exited before producing initial segment"
                time.sleep(0.25)
            assert pre_flacs, f"No initial FLAC segment recorded from {device_before.alsa_device}"
            info = sf.info(str(pre_flacs[0]))
            assert info.format == "FLAC"
            assert info.samplerate == PRIMARY_MIC.sample_rate_hz
            assert info.channels == PRIMARY_MIC.channels
            log.info(
                "test.recorder_hotplug_pre_segment",
                file=pre_flacs[0].name,
                device=device_before.alsa_device,
            )

            # 2. Prompt physical UNPLUG — Recorder must detect ENODEV & keep retrying
            _do_unplug(PRIMARY_MIC)
            assert proc.poll() is None, "Recorder exited prematurely right after unplug"

            # 3. Prompt physical RE-PLUG — wait for recovery
            device_after = _do_replug(PRIMARY_MIC)
            assert device_after.stable_device_id == device_before.stable_device_id

            if device_after.alsa_device == device_before.alsa_device:
                pre_names = {p.name for p in raw_dir.glob("*.flac")}
                rec_deadline = time.monotonic() + 25.0
                new_flacs: list[Path] = []
                while time.monotonic() < rec_deadline:
                    current = sorted(raw_dir.glob("*.flac"))
                    new_flacs = [p for p in current if p.name not in pre_names]
                    if new_flacs:
                        break
                    assert proc.poll() is None, "Recorder died instead of recovering after replug"
                    time.sleep(0.25)
                assert new_flacs, (
                    f"Recorder did not resume recording after replug on {device_after.alsa_device}"
                )
                log.info(
                    "test.recorder_hotplug_recovered",
                    new_segments=[p.name for p in new_flacs],
                )
            else:
                log.info(
                    "test.recorder_hotplug_card_renumbered",
                    before=device_before.alsa_device,
                    after=device_after.alsa_device,
                )

            # 4. Graceful SIGTERM drain
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=15)
            assert proc.returncode == 0, (
                f"Recorder did not exit 0 on SIGTERM ({proc.returncode}):\n"
                f"stdout={stdout}\nstderr={stderr}"
            )
            assert '"watchdog.pipeline_failed"' in stdout, (
                f"Expected watchdog.pipeline_failed on unplug, stdout:\n{stdout}"
            )
            assert '"recording.final_summary"' in stdout

            # Buffer must be empty and every promoted FLAC must pass `flac -t`
            assert list((workspace / ".buffer" / "raw").glob("*")) == []
            all_flacs = sorted(raw_dir.glob("*.flac"))
            assert all_flacs
            for flac_path in all_flacs:
                assert sf.info(str(flac_path)).frames > 0
                if shutil.which("flac"):
                    chk = subprocess.run(
                        ["flac", "-t", "-s", str(flac_path)],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    assert chk.returncode == 0, f"flac -t failed on {flac_path.name}: {chk.stderr}"
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
