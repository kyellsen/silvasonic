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

        # Once microphone is plugged in (present=1) while still unverified, shows connected (not
        # missing); once hardware-check.json records ok, the microphone: line disappears.
        _attach_usb_probe(sw, readable=True, usb_audio_count=1, alsa_capture_count=1, clock=clock)
        plain_plugged = self._run_cli_status(sw, as_json=False)
        assert any(
            ln.startswith("microphone: connected (1 of 1 connected)")
            for ln in plain_plugged.splitlines()
        ), plain_plugged
        assert "missing (0 of 1" not in plain_plugged

        hw_doc["overall"] = "ok"
        hw_doc["checks"][0]["status"] = "ok"
        hw_doc["checks"][0]["details"] = {"expected_count": 1, "found_count": 1}
        sw._cfg.hardware_check_path.write_text(json.dumps(hw_doc), encoding="utf-8")
        plain_verified = self._run_cli_status(sw, as_json=False)
        assert not any(ln.startswith("microphone:") for ln in plain_verified.splitlines())


# ── R7: Updates on a station that never had a microphone vs ever knew one ────


def _clear_harness_recorders(h: Any) -> None:
    h.recorder_docs.clear()
    h.recorder_active.clear()
    h.recorder_pids.clear()
    h.recorder_exes.clear()


class TestR7UpdatesWithoutMicrophone:
    """R7: never-knew stations update cleanly; ever-knew stations keep D3 + 24 h --repair."""

    def test_station_that_never_knew_a_mic_installs_activates_and_stays_healthy_for_timers(
        self, tmp_path: Path
    ) -> None:
        import datetime as dt

        from silvasonic_slot.state import read_state
        from silvasonic_update import apply as upd_apply
        from silvasonic_update.state import ClientState

        from tests.unit.test_slot_switcher import _make_harness

        h = _make_harness(tmp_path / "never-knew")
        _clear_harness_recorders(h)
        sw = h.make_switcher()
        _attach_usb_probe(sw, readable=True, usb_audio_count=0, alsa_capture_count=0)

        # check_recording_health treats station as healthy.
        rec_ok, _reason = sw.check_recording_health()
        assert rec_ok is True

        # Update client 24 h timers stay healthy and never trigger --repair.
        cstate = ClientState()
        t0 = dt.datetime(2027, 1, 1, 12, 0, tzinfo=dt.UTC)
        ok0, _, rep0 = upd_apply.update_recording_timers(cstate, sw, now_utc=t0, clock_synced=True)
        assert ok0 is True and rep0 is False
        assert cstate.recording_unmet_since is None
        ok1, _, rep1 = upd_apply.update_recording_timers(
            cstate, sw, now_utc=t0 + dt.timedelta(hours=25), clock_synced=True
        )
        assert ok1 is True and rep1 is False

        # install, activate, and slot B confirm succeed with an empty snapshot.
        bundle = h.build_bundle(release="0.14.0+22222222")
        inst = sw.install(bundle)
        assert inst["target_slot"] == "b"
        act = sw.activate()
        assert act["target_slot"] == "b"
        st = read_state(h.state_path)
        assert st is not None and st.pending_trial is not None
        assert st.pending_trial.recorders == {}
        assert st.pending_trial.recorders_known is True

        b_boot = h.boot_backend.simulate_boot()
        assert b_boot.slot == "b" and b_boot.is_trial is True
        assert sw.guard()["action"] == "trial_started"
        assert sw.confirm()["result"] == "confirmed"

    def test_never_knew_but_usb_audio_present_or_unreadable_still_refuses(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.switcher import SlotRefusalError

        from tests.unit.test_slot_switcher import _make_harness

        for label, readable, usb_cnt in (
            ("usb-present-not-recording", True, 1),
            ("usb-unreadable", False, None),
        ):
            h = _make_harness(tmp_path / label)
            _clear_harness_recorders(h)
            sw = h.make_switcher()
            _attach_usb_probe(
                sw,
                readable=readable,
                usb_audio_count=usb_cnt,
                alsa_capture_count=0,
            )
            ok, _ = sw.check_recording_health()
            assert ok is False, label
            bundle = h.build_bundle(release="0.14.0+22222222")
            with pytest.raises(SlotRefusalError) as exc:
                sw.install(bundle)
            assert exc.value.code == "recorders_not_recording"

    @pytest.mark.parametrize("trace_kind", ["revisions", "workspace", "corrupt_revisions"])
    def test_known_mic_unplugged_slot_switched_and_rebooted_refuses_then_24h_repair_opens(
        self, tmp_path: Path, trace_kind: str
    ) -> None:
        """R7: known mic unplugged, switched, rebooted refuses until 24 h --repair opens."""
        import datetime as dt

        from silvasonic_slot.switcher import SlotRefusalError
        from silvasonic_update import apply as upd_apply
        from silvasonic_update.state import ClientState

        from tests.unit.test_slot_switcher import _make_harness

        h = _make_harness(tmp_path / f"ever-knew-{trace_kind}")
        # First install a bundle while mic0 is recording, then confirm slot B (slot switch!).
        bundle1 = h.build_bundle(release="0.14.0+22222222", name="b1.slot.tar")
        sw = h.make_switcher()
        sw.install(bundle1)
        sw.activate()
        h.boot_backend.simulate_boot()
        sw.guard()
        h.set_recorder("mic0", release="0.14.0+22222222", state="recording")
        assert sw.confirm()["result"] == "confirmed"

        # Leave durable /data trace that outlives a slot switch and reboot (no <id>.json, no unit!).
        cfg_dir = h.data_dir / "silvasonic" / "config" / "recorder"
        rec_dir = h.data_dir / "silvasonic" / "recorder"
        if trace_kind == "revisions":
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / ".revisions").write_text('{"0869-0389-VM000001": 1}\n', encoding="utf-8")
        elif trace_kind == "workspace":
            (rec_dir / "ultramic-384-evo-0001").mkdir(parents=True, exist_ok=True)
        elif trace_kind == "corrupt_revisions":
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / ".revisions").write_text("{broken json", encoding="utf-8")

        # Unplug microphone and reboot into confirmed slot B: zero units loaded, zero <id>.json.
        _clear_harness_recorders(h)
        h.boot_backend.simulate_boot()
        assert sw.guard()["action"] == "steady"
        _attach_usb_probe(sw, readable=True, usb_audio_count=0, alsa_capture_count=0)

        # check_recording_health, install, and activate MUST refuse as today!
        ok, _ = sw.check_recording_health()
        assert ok is False

        bundle2 = h.build_bundle(
            release="0.15.0+33333333",
            boot_bytes=b"BOOT-V3-" * 512,
            name="b2.slot.tar",
        )
        with pytest.raises(SlotRefusalError) as exc_inst:
            sw.install(bundle2)
        assert exc_inst.value.code == "recorders_not_recording"

        # Even if slot A is written (via --repair install), plain activate() MUST still refuse!
        sw.install(bundle2, repair=True)
        with pytest.raises(SlotRefusalError) as exc_act:
            sw.activate(repair=False)
        assert exc_act.value.code == "recorders_not_recording"

        # After 24 h uninterrupted synced ticks, update client opens the --repair way!
        cstate = ClientState()
        t0 = dt.datetime(2027, 1, 1, 0, 0, tzinfo=dt.UTC)
        for hours in (0, 6, 12, 18):
            rec_ok, _, rep = upd_apply.update_recording_timers(
                cstate, sw, now_utc=t0 + dt.timedelta(hours=hours), clock_synced=True
            )
            assert rec_ok is False and rep is False
        rec_ok24, _, rep24 = upd_apply.update_recording_timers(
            cstate, sw, now_utc=t0 + dt.timedelta(hours=24), clock_synced=True
        )
        assert rec_ok24 is False and rep24 is True
        assert sw.activate(repair=True)["target_slot"] == "a"

    def test_unreadable_revisions_or_recorder_dir_fails_closed_as_known(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.usb_audio import station_ever_knew_microphone

        # 1. Unreadable .revisions file
        d1 = tmp_path / "unreadable-rev"
        rev = d1 / "silvasonic" / "config" / "recorder" / ".revisions"
        rev.parent.mkdir(parents=True)
        rev.write_text("{}\n", encoding="utf-8")
        rev.chmod(0o000)
        try:
            knew, _ = station_ever_knew_microphone(d1)
            assert knew is True
        finally:
            rev.chmod(0o644)

        # 2. Unreadable recorder data directory
        d2 = tmp_path / "unreadable-rec-dir"
        rdir = d2 / "silvasonic" / "recorder"
        rdir.mkdir(parents=True)
        rdir.chmod(0o000)
        try:
            knew2, _ = station_ever_knew_microphone(d2)
            assert knew2 is True
        finally:
            rdir.chmod(0o755)

        # 3. Clean empty station -> never knew
        d3 = tmp_path / "clean-empty"
        (d3 / "silvasonic" / "config" / "recorder").mkdir(parents=True)
        (d3 / "silvasonic" / "recorder").mkdir(parents=True)
        knew3, _ = station_ever_knew_microphone(d3)
        assert knew3 is False

    def test_first_boot_still_treats_known_but_unplugged_mic_as_missing(
        self, tmp_path: Path
    ) -> None:
        """R7 last sentence: on first boot, a known-on-/data unplugged mic is still missing."""
        h = _make_provisioned_harness(
            tmp_path / "fb-known-unplugged", microphones_expected=1, with_recorder=False
        )
        cfg_dir = h.data_dir / "silvasonic" / "config" / "recorder"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / ".revisions").write_text('{"0869-0389-VM000001": 1}\n', encoding="utf-8")
        (h.data_dir / "silvasonic" / "recorder" / "ultramic-384-evo-0001").mkdir(
            parents=True, exist_ok=True
        )
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=0, alsa_capture_count=0, clock=clock)

        fb = sw.first_boot()
        assert fb["result"] == "trial_armed", fb
        assert fb["missing_microphones"] == 1


# ── Review 1 Findings 1, 2, 4 & R10 guard power-cut note ─────────────────────


class TestReview1SlotFindings:
    """Tests reproducing review_1 Findings 1, 2, 4 and R10 guard power-cut audit note."""

    @pytest.mark.parametrize("standby_reason", ["no_config", "device_missing"])
    def test_unplugged_mic_recorder_active_in_standby_is_missing(
        self, tmp_path: Path, standby_reason: str
    ) -> None:
        """Finding 1: active Recorder in standby(no_config|device_missing) with 0 USB is missing."""
        h = _make_provisioned_harness(
            tmp_path / f"f1-standby-{standby_reason}",
            microphones_expected=1,
            with_recorder=False,
        )
        h.set_recorder("mic0", state="standby", reason=standby_reason)
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=0, alsa_capture_count=0, clock=clock)

        fb = sw.first_boot()
        assert fb["result"] == "trial_armed", fb
        assert fb["missing_microphones"] == 1
        assert h.boot_backend.tryboot_armed is True

    @pytest.mark.parametrize("standby_reason", ["no_config", "device_missing"])
    def test_unplugged_between_check1_and_arming_active_standby_arms_missing(
        self, tmp_path: Path, standby_reason: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 1 (R2): mic unplugged during bench leaves active standby -> arms as missing."""
        from silvasonic_slot.usb_audio import UsbAudioProbe

        h = _make_provisioned_harness(
            tmp_path / f"f1-arm-{standby_reason}",
            microphones_expected=1,
            with_recorder=True,
        )
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        usb_state = {"usb": 1, "alsa": 1}
        clock = _FakeClock(step=30.0)
        sw._env.monotonic = clock.monotonic
        sw._env.poll_sleep = clock.sleep
        sw._env.probe_usb_audio = lambda: UsbAudioProbe(
            readable=True, audio_device_count=usb_state["usb"], root_hub_count=1
        )
        sw._env.count_alsa_capture_cards = lambda: (usb_state["alsa"], "ok")

        # Simulate mic0 unplugged right before bench finishes / arming starts.
        orig_bench = sw._run_hardware_bench

        def _bench_unplugs_mic() -> Any:
            h.set_recorder("mic0", state="standby", reason=standby_reason)
            usb_state["usb"] = 0
            usb_state["alsa"] = 0
            return orig_bench()

        monkeypatch.setattr(sw, "_run_hardware_bench", _bench_unplugs_mic)
        fb = sw.first_boot()
        assert fb["result"] == "trial_armed", fb
        assert fb["missing_microphones"] == 1

    @pytest.mark.parametrize("standby_reason", ["no_config", "device_missing"])
    def test_active_standby_with_usb_audio_device_present_still_fails(
        self, tmp_path: Path, standby_reason: str
    ) -> None:
        """Finding 1 control: standby(no_config|device_missing) WITH USB audio present MUST fail."""
        h = _make_provisioned_harness(
            tmp_path / f"f1-present-{standby_reason}",
            microphones_expected=1,
            with_recorder=False,
        )
        h.set_recorder("mic0", state="standby", reason=standby_reason)
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=1, alsa_capture_count=1, clock=clock)

        fb = sw.first_boot()
        assert fb["result"] == "failed", fb
        assert fb["failed_check"] == "check1_recorder"
        assert h.boot_backend.tryboot_armed is False

    def test_expected1_recording_plus_extra_standby_instance_arms(self, tmp_path: Path) -> None:
        """Finding 4: mic A swapped for B (A in standby no_config, B recording) arms with B."""
        from silvasonic_slot.state import read_state

        h = _make_provisioned_harness(
            tmp_path / "f4-swap", microphones_expected=1, with_recorder=False
        )
        h.set_recorder("mic_old", state="standby", reason="no_config")
        h.set_recorder("mic_new", state="recording")
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=1, alsa_capture_count=1, clock=clock)

        fb = sw.first_boot()
        assert fb["result"] == "trial_armed", fb
        assert fb.get("missing_microphones", 0) == 0
        st = read_state(h.state_path)
        assert st is not None and st.pending_trial is not None
        assert set(st.pending_trial.recorders.keys()) == {"mic_new"}

    @pytest.mark.parametrize("usb_audio_count", [0, 1])
    def test_rollback_succeeds_with_no_loaded_recorder_even_when_mic_known_or_present(
        self, tmp_path: Path, usb_audio_count: int
    ) -> None:
        """Finding 2: rollback must never refuse when no Recorder unit is loaded (D3)."""
        from tests.unit.test_slot_switcher import _make_harness

        h = _make_harness(tmp_path / f"f2-rollback-usb{usb_audio_count}")
        # Confirm a second slot so rollback target (slot A) is confirmed_once=True.
        bundle1 = h.build_bundle(release="0.14.0+22222222", name="b1.slot.tar")
        sw = h.make_switcher()
        sw.install(bundle1)
        sw.activate()
        h.boot_backend.simulate_boot()
        sw.guard()
        h.set_recorder("mic0", release="0.14.0+22222222", state="recording")
        assert sw.confirm()["result"] == "confirmed"

        # Leave durable trace on /data, unplug or break udev so zero units are loaded on reboot.
        (h.data_dir / "silvasonic" / "recorder" / "ws0").mkdir(parents=True, exist_ok=True)
        _clear_harness_recorders(h)
        h.boot_backend.simulate_boot()
        assert sw.guard()["action"] == "steady"
        _attach_usb_probe(
            sw,
            readable=True,
            usb_audio_count=usb_audio_count,
            alsa_capture_count=usb_audio_count,
        )

        rb = sw.rollback()
        assert rb["kind"] == "rollback"
        assert rb["target_slot"] == "a"
        assert h.boot_backend.tryboot_armed is True

    def test_guard_power_cut_after_commit_records_missing_microphone_note_in_update_log(
        self, tmp_path: Path
    ) -> None:
        """R10: guard completing step 10 after a power cut preserves missing-mic audit note."""
        from silvasonic_slot.state import read_audit_log
        from silvasonic_slot.switcher import SwitcherKilledError

        h = _make_provisioned_harness(
            tmp_path / "r10-guard-power-cut", microphones_expected=1, with_recorder=False
        )
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=0, alsa_capture_count=0, clock=clock)

        fb = sw.first_boot()
        assert fb["result"] == "trial_armed", fb
        h.boot_backend.simulate_boot()
        sw.guard()

        # Kill confirm right after autoboot.txt commit, before step 10 writes confirmed audit log.
        h.active_kill_point = "step9.after_autoboot_commit"
        with pytest.raises(SwitcherKilledError):
            sw.confirm()
        h.active_kill_point = None

        # Next plain boot lands on committed slot B; guard finalizes step 10 and writes audit log.
        h.boot_backend.simulate_boot()
        g = sw.guard()
        assert g["action"] == "commit_completed_by_guard", g
        entries = read_audit_log(h.log_path)
        confirmed = [e for e in entries if e.get("result") == "confirmed"]
        assert len(confirmed) == 1
        assert "missing microphone" in str(confirmed[0].get("reason") or "").lower()

    def test_first_boot_with_real_run_bench_and_mic_plugged_during_bench_arms_slot_b(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 2 Finding 1: first_boot using real run_bench succeeds when mic plugs mid-bench."""
        import shutil

        from silvasonic_hardware.bench import HardwareExpected, run_bench
        from silvasonic_slot.confirm import ConfirmationOutcome
        from silvasonic_slot.state import read_state
        from silvasonic_slot.usb_audio import UsbAudioProbe

        from tests.unit.test_hardware_check import (
            DEFAULT_TEST_INSTANCE_ID,
            _make_pi5_4gb_sd_with_fan,
        )
        from tests.unit.test_hardware_missing_microphone import _add_usb_root_hub

        h = _make_provisioned_harness(
            tmp_path / "r2-f1-real-bench", microphones_expected=1, with_recorder=False
        )
        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r2-f1-board")
        shutil.rmtree(fx.proc_root / "asound")
        shutil.rmtree(fx.recorder_run_dir)
        shutil.rmtree(fx.recorder_data_dir)
        _add_usb_root_hub(fx, audio_devices=())

        usb_state = {"usb": 0, "alsa": 0}
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        sw._env.monotonic = clock.monotonic
        sw._env.poll_sleep = clock.sleep
        sw._env.probe_usb_audio = lambda: UsbAudioProbe(
            readable=True, audio_device_count=usb_state["usb"], root_hub_count=1
        )
        sw._env.count_alsa_capture_cards = lambda: (usb_state["alsa"], "ok")

        def _real_bench_runner() -> ConfirmationOutcome:
            hw_env = fx.build_env()
            orig_load = hw_env.load_runner

            def _load_plugs_mic(dur: float, stop: Any) -> None:
                _add_usb_root_hub(fx, audio_devices=("1-1",))
                fx.add_usb_mic(card=0)
                fx.set_recorder_status(
                    DEFAULT_TEST_INSTANCE_ID,
                    state="recording",
                    segments_promoted=1,
                )
                fx.write_segment(DEFAULT_TEST_INSTANCE_ID, kind="sine")
                # Also mirror the arriving microphone in the slot harness for R2 arming.
                h.set_recorder("mic0", state="recording")
                usb_state["usb"] = 1
                usb_state["alsa"] = 1
                if orig_load is not None:
                    orig_load(dur, stop)

            hw_env.load_runner = _load_plugs_mic
            bench_doc = run_bench(
                hw_env,
                HardwareExpected(
                    ram_gib_min=4,
                    fan=True,
                    medium="sd",
                    network=("ethernet",),
                    power="supply",
                    microphone_profile="ultramic_384_evo",
                    microphones_expected=1,
                ),
                output_path=h.data_dir / "update" / "hardware-check.json",
            )
            if bench_doc["overall"] == "fail":
                failing = next(
                    (c for c in bench_doc["checks"] if c["status"] == "fail"),
                    {"name": "check", "summary": "failed"},
                )
                return ConfirmationOutcome(
                    ok=False,
                    reason=str(failing["summary"]),
                    failed_check=f"hardware_{failing['name']}",
                )
            return ConfirmationOutcome(ok=True, reason="ok")

        monkeypatch.setattr(sw, "_run_hardware_bench", _real_bench_runner)
        fb = sw.first_boot()
        assert fb["result"] == "trial_armed", fb
        assert fb.get("missing_microphones", 0) == 0
        st = read_state(h.state_path)
        assert st is not None and st.pending_trial is not None
        assert set(st.pending_trial.recorders.keys()) == {"mic0"}


# ── Review 2 Findings 2, 3, 4, 5 ─────────────────────────────────────────────


class TestReview2SlotFindings:
    """Tests reproducing review_2 Findings 2, 3, 4, and 5."""

    @pytest.mark.parametrize("extra_kind", ["starting", "invalid_status"])
    def test_extra_nonrecording_unit_does_not_block_arming_when_expected_count_records(
        self, tmp_path: Path, extra_kind: str
    ) -> None:
        """Finding 2: expected 1, mic_new records, leftover mic_old non-recording -> arms."""
        from silvasonic_slot.state import read_state

        h = _make_provisioned_harness(
            tmp_path / f"r2-f2-{extra_kind}", microphones_expected=1, with_recorder=False
        )
        h.set_recorder("mic_new", state="recording")
        if extra_kind == "starting":
            h.set_recorder("mic_old", state="starting", segments_promoted=0)
        else:
            # Active unit whose status file is invalid (missing recorder contract fields).
            h.recorder_active["silvasonic-recorder@mic_old.service"] = True
            h.recorder_pids["silvasonic-recorder@mic_old.service"] = 2099
            h.recorder_exes[2099] = f"/opt/silvasonic/releases/{h.release}/bin/silvasonic-recorder"
            h.recorder_docs["mic_old"] = {"broken": True}

        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=1, alsa_capture_count=1, clock=clock)

        fb = sw.first_boot()
        assert fb["result"] == "trial_armed", fb
        assert fb.get("missing_microphones", 0) == 0
        st = read_state(h.state_path)
        assert st is not None and st.pending_trial is not None
        assert set(st.pending_trial.recorders.keys()) == {"mic_new"}

    def test_late_connected_mic_that_never_records_shows_connected_not_missing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Finding 3: connected late mic that hasn't verified must not say 'connect the mic'."""
        from silvasonic_slot.cli import _emit

        h = _make_provisioned_harness(
            tmp_path / "r2-f3-late-broken", microphones_expected=1, with_recorder=False
        )
        # Station was accepted without a microphone: mark removed, hardware-check says missing.
        h.provisioned_path.unlink()
        hw_path = h.data_dir / "update" / "hardware-check.json"
        hw_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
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
                                "missing_count": 1,
                            },
                        }
                    ],
                }
            )
            + "\n",
            encoding="utf-8",
        )

        # Now a broken microphone is connected (USB audio present=1, ALSA=0, not recording).
        sw = h.make_switcher()
        _attach_usb_probe(sw, readable=True, usb_audio_count=1, alsa_capture_count=0)
        st = sw.status()
        assert st["microphone"]["state"] == "unverified"
        assert st["microphone"]["present"] == 1
        assert st["microphone"]["expected"] == 1

        _emit(st, as_json=False)
        out = capsys.readouterr().out
        assert "connect the microphone" not in out.lower(), out
        assert "missing (0 of 1" not in out.lower(), out
        mic_lines = [ln for ln in out.splitlines() if ln.startswith("microphone:")]
        assert len(mic_lines) == 1, out
        assert "connected (1 of 1" in mic_lines[0].lower(), mic_lines[0]
        assert "not yet" in mic_lines[0].lower() or "unverified" in mic_lines[0].lower()

    def test_mic_plugged_in_last_seconds_of_check1_gets_bounded_grace_and_passes(
        self, tmp_path: Path
    ) -> None:
        """Finding 4: mic plugged in near Check 1 deadline gets bounded grace; broken fails."""
        from silvasonic_slot.usb_audio import UsbAudioProbe

        # 1. Healthy mic arrives right before Check 1's 60 s limit and records 15 s later -> pass.
        h = _make_provisioned_harness(
            tmp_path / "r2-f4-late-ok", microphones_expected=1, with_recorder=False
        )
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(start=0.0, step=10.0)
        usb_state = {"usb": 0, "alsa": 0}

        def _poll_sleep() -> None:
            clock.sleep()
            if clock.now == 60.0:
                # Plugged in right at the end of Check 1: USB visible, Recorder still starting.
                usb_state["usb"] = 1
                usb_state["alsa"] = 1
                h.set_recorder("mic0", state="starting", segments_promoted=0)
            elif clock.now == 80.0:
                # 20 s after plug-in: Recorder promotes its first segment.
                h.set_recorder("mic0", state="recording", segments_promoted=1)

        sw._env.monotonic = clock.monotonic
        sw._env.poll_sleep = _poll_sleep
        sw._env.probe_usb_audio = lambda: UsbAudioProbe(
            readable=True, audio_device_count=usb_state["usb"], root_hub_count=1
        )
        sw._env.count_alsa_capture_cards = lambda: (usb_state["alsa"], "ok")

        fb = sw.first_boot()
        assert fb["result"] == "trial_armed", fb
        assert fb.get("missing_microphones", 0) == 0

        # 2. Control: broken mic plugged in right before limit that NEVER records -> still fails.
        h_bad = _make_provisioned_harness(
            tmp_path / "r2-f4-late-broken", microphones_expected=1, with_recorder=False
        )
        sw_bad = h_bad.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock_bad = _FakeClock(start=0.0, step=10.0)
        usb_bad = {"usb": 0, "alsa": 0}

        def _poll_sleep_bad() -> None:
            clock_bad.sleep()
            if clock_bad.now == 60.0:
                usb_bad["usb"] = 1
                usb_bad["alsa"] = 1
                h_bad.set_recorder("mic0", state="starting", segments_promoted=0)

        sw_bad._env.monotonic = clock_bad.monotonic
        sw_bad._env.poll_sleep = _poll_sleep_bad
        sw_bad._env.probe_usb_audio = lambda: UsbAudioProbe(
            readable=True, audio_device_count=usb_bad["usb"], root_hub_count=1
        )
        sw_bad._env.count_alsa_capture_cards = lambda: (usb_bad["alsa"], "ok")

        fb_bad = sw_bad.first_boot()
        assert fb_bad["result"] == "failed", fb_bad
        assert fb_bad["failed_check"] == "check1_recorder"
        assert clock_bad.now <= 130.0

    def test_missing_microphone_journal_notice_emitted_before_boot_arm(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 5: missing-microphone notice MUST be emitted BEFORE self._boot.arm()."""
        h = _make_provisioned_harness(
            tmp_path / "r2-f5-notice-order", microphones_expected=1, with_recorder=False
        )
        sw = h.make_switcher(recording_timeout_s=60.0, confirm_timeout_s=600.0)
        clock = _FakeClock(step=30.0)
        _attach_usb_probe(sw, readable=True, usb_audio_count=0, alsa_capture_count=0, clock=clock)

        events: list[tuple[str, str]] = []
        sw._cfg.notice_sink = lambda msg: events.append(("notice", msg))
        orig_arm = h.boot_backend.arm

        def _recording_arm(slot: Any) -> None:
            events.append(("arm", str(slot)))
            orig_arm(slot)

        monkeypatch.setattr(h.boot_backend, "arm", _recording_arm)
        fb = sw.first_boot()
        assert fb["result"] == "trial_armed", fb

        arm_idx = next(i for i, ev in enumerate(events) if ev[0] == "arm")
        mic_notice_indices = [
            i
            for i, (kind, msg) in enumerate(events)
            if kind == "notice" and "missing microphone" in msg.lower()
        ]
        assert mic_notice_indices, f"missing-mic notice not emitted: {events}"
        assert all(idx < arm_idx for idx in mic_notice_indices), events


class TestSwitcherStopsMicVerifyBeforeBench:
    """Switcher stops mic-verify timer and service before removing hardware-check.json."""

    def test_bench_stops_timer_then_service_before_removing_hardware_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Order must be: stop timer (30 s), stop service (30 s), remove file, run bench."""
        import subprocess

        h = _make_provisioned_harness(
            tmp_path / "stop-order", microphones_expected=1, with_recorder=True
        )
        sw = h.make_switcher()
        hw_path = sw._cfg.hardware_check_path
        hw_path.parent.mkdir(parents=True, exist_ok=True)
        hw_path.write_text('{"schema_version": 1, "checks": []}\n', encoding="utf-8")

        events: list[tuple[str, ...]] = []
        notices: list[str] = []
        sw._cfg.notice_sink = notices.append

        def _stop_unit(unit: str, timeout_s: float) -> tuple[bool, str]:
            events.append(("stop", unit, str(timeout_s), f"hw_exists={hw_path.exists()}"))
            return True, "ok"

        sw._env.stop_unit = _stop_unit

        orig_unlink = Path.unlink

        def _tracking_unlink(self_path: Path, missing_ok: bool = False) -> None:
            if self_path == hw_path:
                events.append(("unlink", self_path.name))
            orig_unlink(self_path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", _tracking_unlink)

        orig_runner = sw._cfg.hardware_bench_runner
        assert orig_runner is not None

        def _tracking_runner(cmd: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
            events.append(("bench", f"hw_exists={hw_path.exists()}"))
            return orig_runner(cmd, timeout_s)

        sw._cfg.hardware_bench_runner = _tracking_runner

        outcome = sw._run_hardware_bench()
        assert outcome.ok is True, outcome
        assert notices == []
        assert events == [
            ("stop", "silvasonic-hardware-mic-verify.timer", "30.0", "hw_exists=True"),
            ("stop", "silvasonic-hardware-mic-verify.service", "30.0", "hw_exists=True"),
            ("stop", "silvasonic-hardware-mic-verify.timer", "30.0", "hw_exists=True"),
            ("unlink", "hardware-check.json"),
            ("bench", "hw_exists=False"),
        ], events

    def test_failing_stop_logs_one_line_and_bench_continues(self, tmp_path: Path) -> None:
        """A failing stop (e.g. unit absent on an older slot) logs one line and runs the bench."""
        h = _make_provisioned_harness(
            tmp_path / "stop-fail", microphones_expected=1, with_recorder=True
        )
        sw = h.make_switcher()
        notices: list[str] = []
        sw._cfg.notice_sink = notices.append

        stopped: list[str] = []

        def _failing_stop(unit: str, _timeout_s: float) -> tuple[bool, str]:
            stopped.append(unit)
            return False, f"Unit {unit} not loaded.\ndetail line"

        sw._env.stop_unit = _failing_stop

        outcome = sw._run_hardware_bench()
        assert outcome.ok is True, outcome
        assert stopped == [
            "silvasonic-hardware-mic-verify.timer",
            "silvasonic-hardware-mic-verify.service",
        ]
        assert len(notices) == 2, notices
        assert all("\n" not in msg for msg in notices), notices
        assert "silvasonic-hardware-mic-verify.timer" in notices[0]
        assert "silvasonic-hardware-mic-verify.service" in notices[1]

    def test_timed_out_stop_logs_one_line_and_bench_continues(self, tmp_path: Path) -> None:
        """A timed-out stop logs one line and allows the bench to continue."""
        import subprocess

        h = _make_provisioned_harness(
            tmp_path / "stop-timeout", microphones_expected=1, with_recorder=True
        )
        sw = h.make_switcher()
        notices: list[str] = []
        sw._cfg.notice_sink = notices.append

        stopped: list[str] = []

        def _timeout_stop(unit: str, timeout_s: float) -> tuple[bool, str]:
            stopped.append(unit)
            if unit.endswith(".timer"):
                return False, f"timed out after {timeout_s:g} s"
            raise subprocess.TimeoutExpired(["systemctl", "stop", unit], timeout_s)

        sw._env.stop_unit = _timeout_stop

        outcome = sw._run_hardware_bench()
        assert outcome.ok is True, outcome
        assert stopped == [
            "silvasonic-hardware-mic-verify.timer",
            "silvasonic-hardware-mic-verify.service",
        ]
        assert len(notices) == 2, notices
        assert all("\n" not in msg for msg in notices), notices
        assert "silvasonic-hardware-mic-verify.timer" in notices[0]
        assert "silvasonic-hardware-mic-verify.service" in notices[1]

    def test_default_confirmation_env_stop_unit_handles_ok_failure_and_timeout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Default ConfirmationEnvironment.stop_unit invokes systemctl stop with a timeout."""
        import subprocess

        from silvasonic_slot import confirm as confirm_mod

        env = confirm_mod.build_default_confirmation_environment(data_dir=tmp_path)
        assert env.stop_unit is not None

        seen: list[tuple[list[str], float | None]] = []

        def _fake_ok(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            seen.append((cmd, kwargs.get("timeout")))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(confirm_mod.subprocess, "run", _fake_ok)
        ok, _detail = env.stop_unit("silvasonic-hardware-mic-verify.timer", 30.0)
        assert ok is True
        assert seen == [(["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"], 30.0)]

        def _fake_fail(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 5, "", "Unit not loaded.\n")

        monkeypatch.setattr(confirm_mod.subprocess, "run", _fake_fail)
        ok_fail, detail_fail = env.stop_unit("silvasonic-hardware-mic-verify.service", 30.0)
        assert ok_fail is False
        assert "not loaded" in detail_fail.lower()

        def _fake_timeout(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 30.0))

        monkeypatch.setattr(confirm_mod.subprocess, "run", _fake_timeout)
        ok_to, detail_to = env.stop_unit("silvasonic-hardware-mic-verify.service", 30.0)
        assert ok_to is False
        assert "30" in detail_to

    def test_timer_restarted_during_service_stop_is_stopped_again_before_bench(
        self, tmp_path: Path
    ) -> None:
        """If the stopping service re-starts the timer on unplug reset, stop the timer again."""
        import subprocess

        h = _make_provisioned_harness(
            tmp_path / "stop-timer-restarted", microphones_expected=1, with_recorder=True
        )
        sw = h.make_switcher()
        timer_state = {"active": True}
        timer_at_bench: list[bool] = []

        def _stop_unit(unit: str, _timeout_s: float) -> tuple[bool, str]:
            if unit == "silvasonic-hardware-mic-verify.timer":
                timer_state["active"] = False
            elif unit == "silvasonic-hardware-mic-verify.service":
                # Simulate an in-flight reset_to_missing restarting the timer before exit.
                timer_state["active"] = True
            return True, "ok"

        sw._env.stop_unit = _stop_unit
        orig_runner = sw._cfg.hardware_bench_runner
        assert orig_runner is not None

        def _bench_runner(cmd: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
            timer_at_bench.append(timer_state["active"])
            return orig_runner(cmd, timeout_s)

        sw._cfg.hardware_bench_runner = _bench_runner

        outcome = sw._run_hardware_bench()
        assert outcome.ok is True, outcome
        assert timer_at_bench == [False], "timer remained active after service stop restarted it"


class TestEvaluateMissingMicrophonesEveryPresentRecords:
    """Every present audio device must record before missing microphones are accepted."""

    @staticmethod
    def _env_with_counts(usb_count: int, alsa_count: int) -> Any:
        from types import SimpleNamespace

        from silvasonic_slot.usb_audio import UsbAudioProbe

        return SimpleNamespace(
            probe_usb_audio=lambda: UsbAudioProbe(
                readable=True,
                audio_device_count=usb_count,
                root_hub_count=1,
                reason="ok",
            ),
            count_alsa_capture_cards=lambda: (alsa_count, "ok"),
        )

    def test_three_expected_two_present_one_recording_is_defect(self) -> None:
        from silvasonic_slot.confirm import evaluate_missing_microphones_d2

        is_missing, missing_count, detail = evaluate_missing_microphones_d2(
            env=self._env_with_counts(usb_count=2, alsa_count=2),
            expected_count=3,
            recording_instances=["mic-1"],
            defects={},
        )
        assert is_missing is False
        assert missing_count == 0
        assert "1 of 2" in detail

    def test_four_expected_three_present_two_recording_is_defect(self) -> None:
        from silvasonic_slot.confirm import evaluate_missing_microphones_d2

        is_missing, missing_count, detail = evaluate_missing_microphones_d2(
            env=self._env_with_counts(usb_count=3, alsa_count=3),
            expected_count=4,
            recording_instances=["mic-1", "mic-2"],
            defects={},
        )
        assert is_missing is False
        assert missing_count == 0
        assert "2 of 3" in detail

    def test_three_expected_two_present_two_recording_passes_with_missing_one(self) -> None:
        from silvasonic_slot.confirm import evaluate_missing_microphones_d2

        is_missing, missing_count, detail = evaluate_missing_microphones_d2(
            env=self._env_with_counts(usb_count=2, alsa_count=2),
            expected_count=3,
            recording_instances=["mic-1", "mic-2"],
            defects={},
        )
        assert is_missing is True
        assert missing_count == 1
        assert "1 microphone(s) missing" in detail
