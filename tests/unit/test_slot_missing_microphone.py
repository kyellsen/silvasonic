"""Unit tests for missing-microphone acceptance, arming, retry, and operator output (mic1).

Covers D1-D6, R1, R2, R3, R6, and R10 using fixture trees and injected clocks
with zero wall-clock sleeps.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
SLOT_LIB = ROOT / "deploy" / "slot" / "usr" / "local" / "libexec"
if str(SLOT_LIB) not in sys.path:
    sys.path.insert(0, str(SLOT_LIB))

from tests.unit.test_slot_first_boot import _make_provisioned_harness  # noqa: E402

pytestmark = pytest.mark.unit


class _FakeClock:
    """Deterministic monotonic clock advancing only when polled."""

    def __init__(self, start: float = 1000.0, step: float = 10.0) -> None:
        self.now = start
        self.step = step
        self.sleeps = 0

    def monotonic(self) -> float:
        return self.now

    def sleep(self) -> None:
        self.sleeps += 1
        self.now += self.step


def _attach_usb_probe(
    sw: Any,
    *,
    readable: bool = True,
    usb_audio_count: int | None = 0,
    alsa_capture_count: int | None = 0,
    usb_reason: str = "ok",
    alsa_reason: str = "ok",
    clock: _FakeClock | None = None,
) -> None:
    """Attach injectable D2 USB/ALSA probes and fake clock to a harness switcher."""
    from silvasonic_slot.usb_audio import UsbAudioProbe

    sw._env.probe_usb_audio = lambda: UsbAudioProbe(
        readable=readable,
        audio_device_count=usb_audio_count if readable else None,
        root_hub_count=1 if readable else 0,
        reason=usb_reason,
    )
    sw._env.count_alsa_capture_cards = lambda: (alsa_capture_count, alsa_reason)
    if clock is not None:
        sw._env.monotonic = clock.monotonic
        sw._env.poll_sleep = clock.sleep


def _make_usb_sysfs_tree(
    root: Path,
    *,
    root_hubs: tuple[str, ...] = ("usb1",),
    audio_devices: tuple[str, ...] = (),
    other_devices: tuple[str, ...] = (),
) -> Path:
    """Build a synthetic ``/sys`` tree under ``root`` with USB root hubs and devices."""
    usb_dir = root / "bus" / "usb" / "devices"
    usb_dir.mkdir(parents=True, exist_ok=True)
    for hub in root_hubs:
        (usb_dir / hub).mkdir(exist_ok=True)
        hub_num = hub.removeprefix("usb")
        iface = usb_dir / f"{hub_num}-0:1.0"
        iface.mkdir(exist_ok=True)
        (iface / "bInterfaceClass").write_text("09\n", encoding="utf-8")
    for dev in audio_devices:
        (usb_dir / dev).mkdir(exist_ok=True)
        # USB audio devices typically have both Audio Control (01) and Audio Streaming (01).
        for idx in (0, 1):
            iface = usb_dir / f"{dev}:1.{idx}"
            iface.mkdir(exist_ok=True)
            (iface / "bInterfaceClass").write_text("01\n", encoding="utf-8")
    for dev in other_devices:
        (usb_dir / dev).mkdir(exist_ok=True)
        iface = usb_dir / f"{dev}:1.0"
        iface.mkdir(exist_ok=True)
        (iface / "bInterfaceClass").write_text("03\n", encoding="utf-8")
    return root


# ── D2: USB audio probe from sysfs ───────────────────────────────────────────


class TestD2UsbAudioProbe:
    """D2: narrow definition of missing from sysfs USB root hubs and bInterfaceClass 01."""

    def test_counts_unique_audio_devices_with_multiple_interfaces(self, tmp_path: Path) -> None:
        from silvasonic_slot.usb_audio import probe_usb_audio

        sys_root = _make_usb_sysfs_tree(
            tmp_path / "sys",
            root_hubs=("usb1", "usb2"),
            audio_devices=("1-1", "2-1.2"),
            other_devices=("1-2",),
        )
        probe = probe_usb_audio(sys_root)
        assert probe.readable is True
        assert probe.root_hub_count == 2
        assert probe.audio_device_count == 2

    def test_zero_audio_devices_with_root_hub_is_readable_zero(self, tmp_path: Path) -> None:
        from silvasonic_slot.usb_audio import probe_usb_audio

        sys_root = _make_usb_sysfs_tree(
            tmp_path / "sys", root_hubs=("usb1",), other_devices=("1-2",)
        )
        probe = probe_usb_audio(sys_root)
        assert probe.readable is True
        assert probe.audio_device_count == 0

    def test_missing_or_empty_usb_sysfs_without_root_hub_is_unreadable(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.usb_audio import probe_usb_audio

        # Missing /sys/bus/usb/devices
        p_missing = probe_usb_audio(tmp_path / "absent")
        assert p_missing.readable is False
        assert p_missing.audio_device_count is None

        # Directory exists but has zero usbN root hubs
        empty_sys = tmp_path / "empty-sys"
        (empty_sys / "bus" / "usb" / "devices").mkdir(parents=True)
        p_no_hub = probe_usb_audio(empty_sys)
        assert p_no_hub.readable is False
        assert p_no_hub.audio_device_count is None

    def test_alsa_capture_count_distinguishes_no_cards_playback_only_and_capture(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.usb_audio import count_alsa_capture_cards

        # No /proc/asound, readable /proc, no /sys/class/sound cards -> 0
        p1 = tmp_path / "case1"
        (p1 / "proc").mkdir(parents=True)
        (p1 / "sys" / "class").mkdir(parents=True)
        cnt1, _ = count_alsa_capture_cards(proc_root=p1 / "proc", sys_root=p1 / "sys")
        assert cnt1 == 0

        # /proc/asound missing while /sys/class/sound/card0 exists -> unreadable (None)
        p2 = tmp_path / "case2"
        (p2 / "proc").mkdir(parents=True)
        (p2 / "sys" / "class" / "sound" / "card0").mkdir(parents=True)
        cnt2, _ = count_alsa_capture_cards(proc_root=p2 / "proc", sys_root=p2 / "sys")
        assert cnt2 is None

        # Playback-only HDMI card -> 0 capture cards; USB mic with Capture -> 1
        p3 = tmp_path / "case3"
        (p3 / "proc" / "asound" / "card0").mkdir(parents=True)
        (p3 / "proc" / "asound" / "card0" / "pcm0p").mkdir()
        (p3 / "sys" / "class" / "sound" / "card0").mkdir(parents=True)
        cnt3, _ = count_alsa_capture_cards(proc_root=p3 / "proc", sys_root=p3 / "sys")
        assert cnt3 == 0

        (p3 / "proc" / "asound" / "card2").mkdir(parents=True)
        (p3 / "proc" / "asound" / "card2" / "stream0").write_text(
            "UltraMic\nCapture:\n  Rates: 384000\n", encoding="utf-8"
        )
        cnt4, _ = count_alsa_capture_cards(proc_root=p3 / "proc", sys_root=p3 / "sys")
        assert cnt4 == 1


# ── R1: First-boot Check 1 ───────────────────────────────────────────────────


class TestR1FirstBootCheck1MissingMicrophones:
    """R1: missing microphones pass Check 1 at timeout; defects and unreadable USB fail."""

    def test_expected_1_none_plugged_in_passes_with_missing_1(self, tmp_path: Path) -> None:
        from silvasonic_slot.confirm import run_confirmation

        h = _make_provisioned_harness(
            tmp_path / "exp1-none", microphones_expected=1, with_recorder=False
        )
        sw = h.make_switcher(recording_timeout_s=120.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=0, alsa_capture_count=0, clock=clock)

        out = run_confirmation(
            env=sw._env,
            expected_release=h.release,
            expected_schema_head=h.schema_head,
            boot_wall_s=0.0,
            pre_switch_recorders={},
            recording_timeout_s=120.0,
            confirm_timeout_s=600.0,
            expected_recording_count=1,
        )
        assert out.ok is True, out
        assert out.missing_microphones == 1
        assert out.check1_note is not None and "missing" in out.check1_note.lower()
        assert clock.now >= 1120.0, "must wait until the end of Check 1 time limit"

    def test_expected_2_one_records_one_absent_passes_with_missing_1(self, tmp_path: Path) -> None:
        from silvasonic_slot.confirm import run_confirmation

        h = _make_provisioned_harness(
            tmp_path / "exp2-one", microphones_expected=2, with_recorder=False
        )
        h.set_recorder("mic0", state="recording")
        sw = h.make_switcher(recording_timeout_s=120.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=1, alsa_capture_count=1, clock=clock)

        out = run_confirmation(
            env=sw._env,
            expected_release=h.release,
            expected_schema_head=h.schema_head,
            boot_wall_s=0.0,
            pre_switch_recorders={},
            recording_timeout_s=120.0,
            confirm_timeout_s=600.0,
            expected_recording_count=2,
        )
        assert out.ok is True, out
        assert out.missing_microphones == 1

    def test_expected_1_one_present_not_recording_fails(self, tmp_path: Path) -> None:
        from silvasonic_slot.confirm import run_confirmation

        h = _make_provisioned_harness(
            tmp_path / "exp1-defect", microphones_expected=1, with_recorder=False
        )
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=1, alsa_capture_count=1, clock=clock)

        out = run_confirmation(
            env=sw._env,
            expected_release=h.release,
            expected_schema_head=h.schema_head,
            boot_wall_s=0.0,
            pre_switch_recorders={},
            recording_timeout_s=60.0,
            confirm_timeout_s=600.0,
            expected_recording_count=1,
        )
        assert out.ok is False
        assert out.failed_check == "check1_recorder"

    def test_expected_1_usb_audio_without_alsa_card_is_defect(self, tmp_path: Path) -> None:
        from silvasonic_slot.confirm import run_confirmation

        h = _make_provisioned_harness(
            tmp_path / "exp1-driver", microphones_expected=1, with_recorder=False
        )
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=1, alsa_capture_count=0, clock=clock)

        out = run_confirmation(
            env=sw._env,
            expected_release=h.release,
            expected_schema_head=h.schema_head,
            boot_wall_s=0.0,
            pre_switch_recorders={},
            recording_timeout_s=60.0,
            confirm_timeout_s=600.0,
            expected_recording_count=1,
        )
        assert out.ok is False
        assert out.failed_check == "check1_recorder"

    def test_expected_2_one_records_one_present_not_recording_fails(self, tmp_path: Path) -> None:
        from silvasonic_slot.confirm import run_confirmation

        h = _make_provisioned_harness(
            tmp_path / "exp2-defect", microphones_expected=2, with_recorder=False
        )
        h.set_recorder("mic0", state="recording")
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=2, alsa_capture_count=2, clock=clock)

        out = run_confirmation(
            env=sw._env,
            expected_release=h.release,
            expected_schema_head=h.schema_head,
            boot_wall_s=0.0,
            pre_switch_recorders={},
            recording_timeout_s=60.0,
            confirm_timeout_s=600.0,
            expected_recording_count=2,
        )
        assert out.ok is False
        assert out.failed_check == "check1_recorder"

    def test_usb_unreadable_fails_naming_usb_unreadable(self, tmp_path: Path) -> None:
        from silvasonic_slot.confirm import run_confirmation

        h = _make_provisioned_harness(
            tmp_path / "usb-unread", microphones_expected=1, with_recorder=False
        )
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(
            sw,
            readable=False,
            usb_audio_count=None,
            alsa_capture_count=0,
            usb_reason="no USB root hub listed in sysfs",
            clock=clock,
        )

        out = run_confirmation(
            env=sw._env,
            expected_release=h.release,
            expected_schema_head=h.schema_head,
            boot_wall_s=0.0,
            pre_switch_recorders={},
            recording_timeout_s=60.0,
            confirm_timeout_s=600.0,
            expected_recording_count=1,
        )
        assert out.ok is False
        assert out.failed_check == "check1_recorder"
        assert "usb" in out.reason.lower()

    def test_known_inactive_recorder_whose_device_is_unplugged_counts_as_missing(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.confirm import run_confirmation

        h = _make_provisioned_harness(
            tmp_path / "known-unplugged", microphones_expected=1, with_recorder=False
        )
        h.set_recorder("mic0", state="stopped", active=False)
        h.unit_states["silvasonic-recorder@mic0.service"] = ("inactive", "success")
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=0, alsa_capture_count=0, clock=clock)

        out = run_confirmation(
            env=sw._env,
            expected_release=h.release,
            expected_schema_head=h.schema_head,
            boot_wall_s=0.0,
            pre_switch_recorders={},
            recording_timeout_s=60.0,
            confirm_timeout_s=600.0,
            expected_recording_count=1,
        )
        assert out.ok is True, out
        assert out.missing_microphones == 1

    def test_known_failed_recorder_is_still_a_defect(self, tmp_path: Path) -> None:
        from silvasonic_slot.confirm import run_confirmation

        h = _make_provisioned_harness(
            tmp_path / "known-failed", microphones_expected=1, with_recorder=False
        )
        h.set_recorder("mic0", state="stopped", active=False)
        h.unit_states["silvasonic-recorder@mic0.service"] = ("failed", "exit-code")
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=0, alsa_capture_count=0, clock=clock)

        out = run_confirmation(
            env=sw._env,
            expected_release=h.release,
            expected_schema_head=h.schema_head,
            boot_wall_s=0.0,
            pre_switch_recorders={},
            recording_timeout_s=60.0,
            confirm_timeout_s=600.0,
            expected_recording_count=1,
        )
        assert out.ok is False
        assert out.failed_check == "check1_recorder"


# ── R2 & R3: Arming slot B and Trial in slot B ───────────────────────────────


class TestR2AndR3ArmingAndSlotBTrial:
    """R2: arming judges missing afresh and waits for newly plugged mic; R3: empty trial passes."""

    def test_first_boot_arms_slot_b_with_empty_snapshot_and_slot_b_confirms(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.state import read_state

        h = _make_provisioned_harness(
            tmp_path / "e2e-missing", microphones_expected=1, with_recorder=False
        )
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=0, alsa_capture_count=0, clock=clock)
        notices: list[str] = []
        sw._cfg.notice_sink = notices.append

        assert sw.guard()["action"] == "steady"
        fb = sw.first_boot()
        assert fb["result"] == "trial_armed", fb
        assert fb["missing_microphones"] == 1
        assert any("1" in n and "microphone" in n.lower() for n in notices)

        st_armed = read_state(h.state_path)
        assert st_armed is not None and st_armed.pending_trial is not None
        assert st_armed.pending_trial.recorders == {}
        assert st_armed.pending_trial.recorders_known is True

        # R3: Boot into slot B trial with empty snapshot; plugging a mic during trial
        # (even before it finishes starting/promoting) neither fails nor delays confirmation.
        b_boot = h.boot_backend.simulate_boot()
        assert b_boot.slot == "b" and b_boot.is_trial is True
        assert sw.guard()["action"] == "trial_started"

        # Simulate a mic plugged in during trial whose Recorder is still warming up (0 segments).
        h.set_recorder("mic_late", state="starting", active=True, segments_promoted=0)
        sleeps_before = clock.sleeps
        conf = sw.confirm()
        assert conf["result"] == "confirmed", conf
        assert clock.sleeps == sleeps_before, "newly plugged mic must not delay slot B trial"
        assert not h.provisioned_path.exists()

        # R10: update-log.jsonl records the acceptance with the missing-microphone note.
        confirmed_logs = [e for e in sw.log() if e["result"] == "confirmed" and e["to_slot"] == "b"]
        assert len(confirmed_logs) == 1
        assert "missing microphone" in confirmed_logs[0]["reason"].lower()

    def test_mic_plugged_in_between_check1_and_arming_waits_then_arms_with_it(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.state import read_state
        from silvasonic_slot.usb_audio import UsbAudioProbe

        h = _make_provisioned_harness(
            tmp_path / "plug-mid", microphones_expected=1, with_recorder=False
        )
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=15.0)

        usb_plugged = False
        arm_polls = 0

        def _probe_usb() -> UsbAudioProbe:
            return UsbAudioProbe(
                readable=True,
                audio_device_count=1 if usb_plugged else 0,
                root_hub_count=1,
            )

        def _count_alsa() -> tuple[int | None, str]:
            return (1 if usb_plugged else 0, "ok")

        def _sleep() -> None:
            nonlocal arm_polls
            clock.sleep()
            if usb_plugged:
                arm_polls += 1
                if arm_polls == 2:
                    h.set_recorder("mic0", state="recording")

        sw._env.probe_usb_audio = _probe_usb
        sw._env.count_alsa_capture_cards = _count_alsa
        sw._env.monotonic = clock.monotonic
        sw._env.poll_sleep = _sleep

        # Simulate mic plugged in right during the hardware bench (between Check 1 and arming).
        real_bench = sw._cfg.hardware_bench_runner
        assert real_bench is not None

        def _bench_plugs_mic(cmd: list[str], timeout_s: float) -> Any:
            nonlocal usb_plugged
            usb_plugged = True
            return real_bench(cmd, timeout_s)

        sw._cfg.hardware_bench_runner = _bench_plugs_mic

        fb = sw.first_boot()
        assert fb["result"] == "trial_armed", fb
        assert arm_polls == 2
        st = read_state(h.state_path)
        assert st is not None and st.pending_trial is not None
        assert "mic0" in st.pending_trial.recorders
        assert st.pending_trial.recorders["mic0"]["state"] == "recording"

    def test_mic_plugged_in_before_arming_that_never_records_fails_as_defect(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.usb_audio import UsbAudioProbe

        h = _make_provisioned_harness(
            tmp_path / "plug-broken", microphones_expected=1, with_recorder=False
        )
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        usb_plugged = False

        sw._env.probe_usb_audio = lambda: UsbAudioProbe(
            readable=True,
            audio_device_count=1 if usb_plugged else 0,
            root_hub_count=1,
        )
        sw._env.count_alsa_capture_cards = lambda: (1 if usb_plugged else 0, "ok")
        sw._env.monotonic = clock.monotonic
        sw._env.poll_sleep = clock.sleep

        real_bench = sw._cfg.hardware_bench_runner
        assert real_bench is not None

        def _bench_plugs_broken_mic(cmd: list[str], timeout_s: float) -> Any:
            nonlocal usb_plugged
            usb_plugged = True
            return real_bench(cmd, timeout_s)

        sw._cfg.hardware_bench_runner = _bench_plugs_broken_mic

        fb = sw.first_boot()
        assert fb["result"] == "failed"
        assert fb["failed_check"] == "recorders_not_recording"
        assert h.boot_backend.tryboot_armed is False


# ── R6: Retry at a plain boot ────────────────────────────────────────────────


class TestR6RetryAtPlainBoot:
    """R6: mic-related failures retry on next plain boot without rebooting; others stay stopped."""

    @pytest.mark.parametrize(
        "failed_check",
        ["check1_recorder", "hardware_microphone", "recorders_not_recording"],
    )
    def test_retryable_failures_retry_across_plain_boots_without_reboot_loop(
        self, tmp_path: Path, failed_check: str
    ) -> None:
        h = _make_provisioned_harness(
            tmp_path / f"retry-{failed_check}",
            microphones_expected=1,
            mark_state="failed",
            with_recorder=False,
        )
        h.write_mark(
            microphones_expected=1,
            state="failed",
            extra={"failed_check": failed_check, "failure_reason": "previous mic defect"},
        )
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        # Boot 2: device present but still not recording -> retries, fails again, NEVER reboots.
        _attach_usb_probe(sw, readable=True, usb_audio_count=1, alsa_capture_count=1, clock=clock)

        fb2 = sw.first_boot()
        assert fb2["result"] == "failed", fb2
        assert fb2["failed_check"] == "check1_recorder"
        assert h.boot_backend.tryboot_armed is False
        assert h.boot_backend.reboot_events == []

        # Boot 3: still defective -> retries again, fails again, STILL never reboots.
        fb3 = sw.first_boot()
        assert fb3["result"] == "failed", fb3
        assert h.boot_backend.reboot_events == []

        # Boot 4: microphone starts recording -> retries from beginning, passes, arms slot B!
        h.set_recorder("mic0", state="recording")
        fb4 = sw.first_boot()
        assert fb4["result"] == "trial_armed", fb4
        assert h.boot_backend.tryboot_armed is True

    @pytest.mark.parametrize(
        ("mark_state", "failed_check"),
        [
            ("failed", "api_health"),
            ("failed", "hardware_fan"),
            ("failed", "hardware_thermal"),
            ("trial_unconfirmed", "trial_fallback"),
        ],
    )
    def test_other_failures_and_trial_unconfirmed_stay_stopped(
        self, tmp_path: Path, mark_state: str, failed_check: str
    ) -> None:
        h = _make_provisioned_harness(tmp_path / f"stop-{mark_state}-{failed_check}")
        h.write_mark(
            microphones_expected=1,
            state=mark_state,
            extra={"failed_check": failed_check, "failure_reason": "non-mic fault"},
        )
        sw = h.make_switcher()
        fb = sw.first_boot()
        assert fb["result"] == "already_stopped"
        assert h.boot_backend.tryboot_armed is False

    def test_activate_completes_with_missing_microphone(self, tmp_path: Path) -> None:
        h = _make_provisioned_harness(
            tmp_path / "activate-missing", microphones_expected=1, with_recorder=False
        )
        h.write_mark(
            microphones_expected=1,
            state="failed",
            extra={"failed_check": "api_health", "failure_reason": "transient api fault"},
        )
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=0, alsa_capture_count=0, clock=clock)

        act = sw.activate()
        assert act["target_slot"] == "b"
        assert h.boot_backend.tryboot_armed is True


# ── R10: What the operator reads ─────────────────────────────────────────────


class TestR10OperatorStatusOutput:
    """R10: silvasonic-slot status shows one plain missing-mic line in every phase and after."""

    def _run_cli_status(self, sw: Any, *, as_json: bool) -> str:
        from silvasonic_slot import cli

        buf = io.StringIO()
        argv = ["--json", "status"] if as_json else ["status"]
        with (
            mock.patch.object(cli, "_build_default_switcher", return_value=sw),
            contextlib.redirect_stdout(buf),
        ):
            rc = cli.main(argv)
        assert rc == cli.EXIT_OK
        return buf.getvalue()

    def test_status_shows_missing_mic_in_every_phase_and_after_acceptance(
        self, tmp_path: Path
    ) -> None:
        h = _make_provisioned_harness(
            tmp_path / "status-phases", microphones_expected=1, with_recorder=False
        )
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=0, alsa_capture_count=0, clock=clock)

        # Phase 1: pending mark before bench runs
        plain_pending = self._run_cli_status(sw, as_json=False)
        mic_lines = [ln for ln in plain_pending.splitlines() if ln.startswith("microphone:")]
        assert len(mic_lines) == 1, plain_pending
        assert "missing (0 of 1 connected)" in mic_lines[0]
        assert "recording starts by itself" in mic_lines[0]

        json_pending = json.loads(self._run_cli_status(sw, as_json=True))
        assert json_pending["microphone"]["expected"] == 1
        assert json_pending["microphone"]["present"] == 0
        assert json_pending["microphone"]["missing"] == 1
        assert json_pending["microphone"]["verified"] is False

        # Phase 2: after acceptance (mark removed, hardware-check.json persists expected=1)
        h.provisioned_path.unlink()
        hw_doc = {
            "schema_version": 1,
            "checked_at": "2027-01-01T12:00:00Z",
            "duration_s": 5.0,
            "overall": "warn",
            "expected": {"microphones_expected": 1},
            "checks": [
                {
                    "name": "microphone",
                    "status": "warn",
                    "summary": "missing (0 of 1 connected)",
                    "remedy": "connect the microphone; recording starts by itself",
                    "details": {
                        "code": "microphone_missing",
                        "expected_count": 1,
                        "found_count": 0,
                    },
                }
            ],
        }
        sw._cfg.hardware_check_path.write_text(json.dumps(hw_doc), encoding="utf-8")

        plain_after = self._run_cli_status(sw, as_json=False)
        mic_lines_after = [ln for ln in plain_after.splitlines() if ln.startswith("microphone:")]
        assert len(mic_lines_after) == 1, plain_after
        assert "missing (0 of 1 connected)" in mic_lines_after[0]
        # No duplicate hardware (warn) line for pure microphone_missing
        hw_mic_lines = [
            ln for ln in plain_after.splitlines() if ln.startswith("hardware (warn): microphone:")
        ]
        assert hw_mic_lines == [], plain_after

        json_after = json.loads(self._run_cli_status(sw, as_json=True))
        assert json_after["microphone"]["expected"] == 1
        assert json_after["microphone"]["present"] == 0
        assert json_after["microphone"]["missing"] == 1
        assert json_after["microphone"]["verified"] is False

        # Once microphone is plugged in (present=1), missing line disappears.
        _attach_usb_probe(sw, readable=True, usb_audio_count=1, alsa_capture_count=1, clock=clock)
        plain_plugged = self._run_cli_status(sw, as_json=False)
        assert not any(ln.startswith("microphone:") for ln in plain_plugged.splitlines())
