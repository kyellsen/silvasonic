"""Unit tests for missing-microphone bench verdicts and inventory status (mic1 R4, R8).

Uses fixture trees and injected clocks — zero wall-clock sleeps.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SLOT_LIB = ROOT / "deploy" / "slot" / "usr" / "local" / "libexec"
if str(SLOT_LIB) not in sys.path:
    sys.path.insert(0, str(SLOT_LIB))

from tests.unit.test_hardware_check import (  # noqa: E402
    DEFAULT_TEST_INSTANCE_ID,
    BoardFixture,
    _make_pi5_4gb_sd_with_fan,
)

pytestmark = pytest.mark.unit


def _add_usb_root_hub(fx: BoardFixture, *, audio_devices: tuple[str, ...] = ()) -> None:
    usb_dir = fx.sys_root / "bus" / "usb" / "devices"
    usb_dir.mkdir(parents=True, exist_ok=True)
    (usb_dir / "usb1").mkdir(exist_ok=True)
    hub_if = usb_dir / "1-0:1.0"
    hub_if.mkdir(exist_ok=True)
    (hub_if / "bInterfaceClass").write_text("09\n", encoding="utf-8")
    for dev in audio_devices:
        (usb_dir / dev).mkdir(exist_ok=True)
        for idx in (0, 1):
            iface = usb_dir / f"{dev}:1.{idx}"
            iface.mkdir(exist_ok=True)
            (iface / "bInterfaceClass").write_text("01\n", encoding="utf-8")


# ── R4: Bench checks with missing microphones ────────────────────────────────


class TestR4BenchMissingMicrophones:
    """R4: check_microphone and check_recording_continuity with missing vs defective mics."""

    def test_missing_microphone_is_warn_with_exact_code_counts_and_remedy(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        fx = BoardFixture(tmp_path / "r4-missing")
        fx.init_dirs()
        _add_usb_root_hub(fx, audio_devices=())
        env = fx.build_env()
        inv = collect_inventory(env)
        assert inv["audio_devices"] == []

        res = check_microphone(
            env,
            inv,
            HardwareExpected(microphones_expected=1, microphone_profile="ultramic_384_evo"),
        )
        assert res["status"] == "warn", res
        assert res["details"]["code"] == "microphone_missing"
        assert res["details"]["expected_count"] == 1
        assert res["details"]["found_count"] == 0
        assert res["remedy"] == "connect the microphone; recording starts by itself"

    def test_usb_audio_present_without_alsa_card_stays_fail(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        fx = BoardFixture(tmp_path / "r4-driver-fail")
        fx.init_dirs()
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        env = fx.build_env()
        inv = collect_inventory(env)

        res = check_microphone(
            env,
            inv,
            HardwareExpected(microphones_expected=1, microphone_profile="generic_usb"),
        )
        assert res["status"] == "fail", res

    def test_too_many_devices_stays_fail(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r4-too-many")
        _add_usb_root_hub(fx, audio_devices=("1-1", "1-2"))
        fx.add_usb_mic(card=3)
        env = fx.build_env()
        res = check_microphone(
            env,
            collect_inventory(env),
            HardwareExpected(microphones_expected=1, microphone_profile="generic_usb"),
        )
        assert res["status"] == "fail"

    def test_partial_present_and_missing_checks_present_fully_and_fail_wins(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        # 1. Expected 2, 1 present & healthy, 1 missing -> warn with microphone_missing
        fx_ok, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r4-partial-ok")
        _add_usb_root_hub(fx_ok, audio_devices=("1-1",))
        env_ok = fx_ok.build_env()
        res_ok = check_microphone(
            env_ok,
            collect_inventory(env_ok),
            HardwareExpected(microphones_expected=2, microphone_profile="ultramic_384_evo"),
        )
        assert res_ok["status"] == "warn", res_ok
        assert res_ok["details"]["code"] == "microphone_missing"
        assert res_ok["details"]["expected_count"] == 2
        assert res_ok["details"]["found_count"] == 1
        assert "connect the microphone; recording starts by itself" in (res_ok["remedy"] or "")

        # 2. Expected 2, 1 present with wrong profile, 1 missing -> fail wins!
        res_wrong = check_microphone(
            env_ok,
            collect_inventory(env_ok),
            HardwareExpected(microphones_expected=2, microphone_profile="rode_nt_usb"),
        )
        assert res_wrong["status"] == "fail", res_wrong

        # 3. Expected 2, 1 present with silent/constant segment, 1 missing -> fail wins!
        fx_silent, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r4-partial-silent")
        _add_usb_root_hub(fx_silent, audio_devices=("1-1",))
        for seg in fx_silent.recorder_data_dir.rglob("*.flac"):
            seg.unlink()
        fx_silent.write_segment(DEFAULT_TEST_INSTANCE_ID, kind="constant")
        env_silent = fx_silent.build_env()
        res_silent = check_microphone(
            env_silent,
            collect_inventory(env_silent),
            HardwareExpected(microphones_expected=2, microphone_profile="ultramic_384_evo"),
        )
        assert res_silent["status"] == "fail", res_silent

        # 4. Expected 2, 1 present with no promoted segment, 1 missing -> fail wins!
        fx_noseg, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r4-partial-noseg")
        _add_usb_root_hub(fx_noseg, audio_devices=("1-1",))
        for seg in fx_noseg.recorder_data_dir.rglob("*.flac"):
            seg.unlink()
        env_noseg = fx_noseg.build_env()
        res_noseg = check_microphone(
            env_noseg,
            collect_inventory(env_noseg),
            HardwareExpected(microphones_expected=2, microphone_profile="ultramic_384_evo"),
        )
        assert res_noseg["status"] == "fail", res_noseg

    def test_recording_continuity_skipped_when_all_mics_missing_and_full_bench_warns(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware.bench import (
            HardwareExpected,
            check_recording_continuity,
            run_bench,
        )

        # Direct unit check: skipped when all_microphones_missing=True, warn otherwise.
        exp1 = HardwareExpected(microphones_expected=1)
        r_skip = check_recording_continuity({}, {}, expected=exp1, all_microphones_missing=True)
        assert r_skip["status"] == "skipped"
        assert "missing" in r_skip["summary"].lower()

        r_warn = check_recording_continuity({}, {}, expected=exp1, all_microphones_missing=False)
        assert r_warn["status"] == "warn"

        # Full run_bench with missing mic: other checks still run, overall is warn (not fail).
        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r4-full-bench-missing")
        # Remove audio card, recorder status, and segments; add readable USB root hub with 0 mics.
        for card in (fx.proc_root / "asound").glob("card*"):
            for f in card.iterdir():
                f.unlink()
            card.rmdir()
        (fx.proc_root / "asound").rmdir()
        for inst_dir in fx.recorder_run_dir.iterdir():
            for f in inst_dir.iterdir():
                f.unlink()
            inst_dir.rmdir()
        _add_usb_root_hub(fx, audio_devices=())
        env = fx.build_env()
        out_path = fx.data_dir / "update" / "hardware-check.json"

        doc = run_bench(
            env,
            HardwareExpected(
                ram_gib_min=4,
                fan=False,
                medium="any",
                network=("ethernet",),
                power="supply",
                microphone_profile="ultramic_384_evo",
                microphones_expected=1,
            ),
            output_path=out_path,
        )
        assert doc["overall"] == "warn", doc["checks"]
        by_name = {c["name"]: c for c in doc["checks"]}
        assert by_name["bootloader"]["status"] == "ok"
        assert by_name["memory"]["status"] == "ok"
        assert by_name["medium"]["status"] == "ok"
        assert by_name["thermal"]["status"] == "ok"
        assert by_name["power"]["status"] == "ok"
        assert by_name["network"]["status"] == "ok"
        assert by_name["microphone"]["status"] == "warn"
        assert by_name["microphone"]["details"]["code"] == "microphone_missing"
        assert by_name["recording"]["status"] == "skipped"


# ── R8: Runtime hardware inventory status.json ───────────────────────────────


class TestR8HardwareInventoryMicrophonesAndAudioDevices:
    """R8: microphones object (expected, present, missing, verified) and audio_devices []."""

    def test_audio_devices_empty_list_when_no_sound_card_and_null_when_unreadable(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware.inventory import collect_inventory

        # 1. Readable /proc and /sys/class, absent /proc/asound, no sysfs cards -> []
        fx_empty = BoardFixture(tmp_path / "r8-no-card")
        fx_empty.init_dirs()
        doc_empty = collect_inventory(fx_empty.build_env())
        assert doc_empty["audio_devices"] == []

        # 2. Absent /proc/asound while /sys/class/sound/card0 exists -> None (error!)
        fx_conflict = BoardFixture(tmp_path / "r8-conflict")
        fx_conflict.init_dirs()
        (fx_conflict.sys_root / "class" / "sound" / "card0").mkdir(parents=True)
        doc_conflict = collect_inventory(fx_conflict.build_env())
        assert doc_conflict["audio_devices"] is None

        # 3. Missing /proc completely -> None
        fx_unreadable = BoardFixture(tmp_path / "r8-unreadable")
        doc_unreadable = collect_inventory(fx_unreadable.build_env())
        assert doc_unreadable["audio_devices"] is None

    def test_microphones_object_survives_mark_removal_and_tracks_verified_flag(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware.inventory import collect_inventory

        fx = BoardFixture(tmp_path / "r8-mics")
        fx.init_dirs()
        _add_usb_root_hub(fx, audio_devices=())
        env = fx.build_env()

        # 1. Expected comes from provisioned.json while mark exists.
        mark_path = fx.data_dir / "update" / "provisioned.json"
        mark_path.write_text(
            json.dumps({"schema_version": 1, "microphones_expected": 2, "state": "pending"}),
            encoding="utf-8",
        )
        doc1 = collect_inventory(env)
        assert doc1["schema_version"] == 1
        assert doc1["microphones"] == {
            "expected": 2,
            "present": 0,
            "missing": 2,
            "verified": False,
        }

        # 2. After mark is removed, expected survives via hardware-check.json's expected section.
        mark_path.unlink()
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        hw_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "overall": "warn",
                    "expected": {"microphones_expected": 2},
                    "checks": [
                        {
                            "name": "microphone",
                            "status": "warn",
                            "summary": "missing",
                            "remedy": "connect the microphone; recording starts by itself",
                            "details": {"code": "microphone_missing"},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        doc2 = collect_inventory(env)
        assert doc2["microphones"] == {
            "expected": 2,
            "present": 1,
            "missing": 1,
            "verified": False,
        }

        # 3. Warn for clipping (NOT microphone_missing) counts as verified=True.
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
                            "summary": "clipped",
                            "remedy": "check gain",
                            "details": {"expected_count": 1},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        doc3 = collect_inventory(env)
        assert doc3["microphones"] == {
            "expected": 1,
            "present": 1,
            "missing": 0,
            "verified": True,
        }

        # 4. Fail counts as verified=False; ok counts as verified=True.
        hw_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "overall": "fail",
                    "expected": {"microphones_expected": 1},
                    "checks": [{"name": "microphone", "status": "fail", "details": {}}],
                }
            ),
            encoding="utf-8",
        )
        assert collect_inventory(env)["microphones"]["verified"] is False

        hw_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "overall": "ok",
                    "expected": {"microphones_expected": 1},
                    "checks": [{"name": "microphone", "status": "ok", "details": {}}],
                }
            ),
            encoding="utf-8",
        )
        assert collect_inventory(env)["microphones"]["verified"] is True


# ── R5: Delayed microphone verification ──────────────────────────────────────


def _seed_missing_hardware_check(
    path: Path,
    *,
    expected_count: int = 1,
    profile: str | None = "ultramic_384_evo",
    other_check_status: str = "ok",
) -> dict[str, object]:
    doc = {
        "schema_version": 1,
        "checked_at": "2027-01-01T10:00:00Z",
        "duration_s": 42.0,
        "overall": "warn",
        "expected_source": "provisioned.json",
        "expected": {
            "ram_gib_min": 4,
            "fan": True,
            "medium": "any",
            "network": ["ethernet"],
            "power": "supply",
            "microphone_profile": profile,
            "microphones_expected": expected_count,
        },
        "checks": [
            {
                "name": "bootloader",
                "status": other_check_status,
                "summary": "bootloader date 2025-05-08 (>= 2025-03-10)",
                "remedy": None,
                "details": {},
            },
            {
                "name": "fan",
                "status": "ok",
                "summary": "1100 rpm idle, 3200 rpm at max state",
                "remedy": None,
                "details": {"idle_rpm": 1100, "peak_rpm": 3200},
            },
            {
                "name": "microphone",
                "status": "warn",
                "summary": f"missing (0 of {expected_count} connected)",
                "remedy": "connect the microphone; recording starts by itself",
                "details": {
                    "code": "microphone_missing",
                    "expected_count": expected_count,
                    "found_count": 0,
                    "missing_count": expected_count,
                },
            },
            {
                "name": "recording",
                "status": "skipped",
                "summary": "no active Recorders before bench (all expected microphones missing)",
                "remedy": None,
                "details": {"code": "microphone_missing"},
            },
        ],
        "inventory": {"schema_version": 1},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return doc


class TestR5DelayedMicrophoneProof:
    """R5: cheap check while missing, single mic check on arrival, locking, stop on verify."""

    def test_cheap_noop_when_still_missing_does_no_decode_and_no_release_python(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware.bench import verify_microphone

        fx = BoardFixture(tmp_path / "r5-noop")
        fx.init_dirs()
        _add_usb_root_hub(fx, audio_devices=())
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_path)
        before_bytes = hw_path.read_bytes()

        decode_calls = 0

        def _forbid_decode(_seg: Path) -> dict[str, object]:
            nonlocal decode_calls
            decode_calls += 1
            raise AssertionError("must not decode while microphone is still missing")

        env = fx.build_env()
        env.signal_analyzer = _forbid_decode
        outcome = verify_microphone(env, hardware_check_path=hw_path)
        assert outcome["action"] == "waiting"
        assert decode_calls == 0
        assert hw_path.read_bytes() == before_bytes

    def test_verifies_microphone_alone_rewrites_only_mic_check_stops_timer_and_refreshes_status(
        self, tmp_path: Path
    ) -> None:
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r5-arrive-ok")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_path)

        # Ensure mark / state files stay completely untouched.
        mark_path = fx.data_dir / "update" / "provisioned.json"
        mark_path.write_text('{"schema_version":1,"microphones_expected":1}\n', encoding="utf-8")
        mark_before = mark_path.read_bytes()

        cmds_seen: list[list[str]] = []

        def _cmd_handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            cmds_seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        fx.cmd_handler = _cmd_handler
        env = fx.build_env()

        # Poison fan & load to prove verify_microphone runs NEITHER fan NOR load NOR medium write!
        env.load_runner = lambda _d, _s: (_ for _ in ()).throw(
            AssertionError("load test must not run")
        )
        fan_rpm_path = fx.sys_root / "class" / "hwmon" / "hwmon1" / "fan1_input"
        fan_rpm_path.unlink()

        outcome = verify_microphone(env, hardware_check_path=hw_path)
        assert outcome["action"] == "verified", outcome
        assert outcome["microphone_status"] == "ok"
        assert outcome["overall"] == "ok"

        updated = json.loads(hw_path.read_text(encoding="utf-8"))
        assert updated["overall"] == "ok"
        by_name = {c["name"]: c for c in updated["checks"]}
        # Other checks preserved verbatim!
        assert by_name["fan"]["details"] == {"idle_rpm": 1100, "peak_rpm": 3200}
        assert by_name["bootloader"]["status"] == "ok"
        assert by_name["microphone"]["status"] == "ok"
        # Mark untouched.
        assert mark_path.read_bytes() == mark_before
        # Timer stopped after non-missing result.
        assert any(
            cmd[:2] == ["systemctl", "stop"] and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in cmds_seen
        ), cmds_seen
        # Runtime status.json refreshed with verified=True!
        status_doc = json.loads((fx.run_dir / "status.json").read_text(encoding="utf-8"))
        assert status_doc["microphones"]["verified"] is True
        assert status_doc["microphones"]["present"] == 1
        assert status_doc["microphones"]["missing"] == 0

        # Next invocation sees non-missing result and does nothing (stops repetition).
        env.signal_analyzer = lambda _p: (_ for _ in ()).throw(
            AssertionError("must not decode after already verified")
        )
        again = verify_microphone(env, hardware_check_path=hw_path)
        assert again["action"] == "not_missing"

    def test_failed_delayed_verification_updates_overall_to_fail_stops_timer_and_touches_nothing_else(
        self, tmp_path: Path
    ) -> None:
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r5-arrive-fail")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        for seg in fx.recorder_data_dir.rglob("*.flac"):
            seg.unlink()
        fx.write_segment(DEFAULT_TEST_INSTANCE_ID, kind="constant")
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_path)

        cmds_seen: list[list[str]] = []
        fx.cmd_handler = lambda cmd: (
            cmds_seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
        )
        env = fx.build_env()

        outcome = verify_microphone(env, hardware_check_path=hw_path)
        assert outcome["action"] == "verified"
        assert outcome["microphone_status"] == "fail"
        assert outcome["overall"] == "fail"

        updated = json.loads(hw_path.read_text(encoding="utf-8"))
        assert updated["overall"] == "fail"
        by_name = {c["name"]: c for c in updated["checks"]}
        assert by_name["microphone"]["status"] == "fail"
        assert by_name["fan"]["status"] == "ok"
        assert any(
            cmd[:2] == ["systemctl", "stop"] and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in cmds_seen
        )

    def test_writer_lock_prevents_concurrent_bench_and_verify_from_overwriting_each_other(
        self, tmp_path: Path
    ) -> None:
        import fcntl

        from silvasonic_hardware.bench import (
            hardware_check_lock_path,
            verify_microphone,
        )

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r5-lock")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_path)
        before_bytes = hw_path.read_bytes()

        # Hold the hardware-check lock as a running manual `bench` would.
        lock_file = hardware_check_lock_path(hw_path)
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        with lock_file.open("w", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                outcome = verify_microphone(fx.build_env(), hardware_check_path=hw_path)
                assert outcome["action"] == "lock_busy"
                assert hw_path.read_bytes() == before_bytes
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

        # Once the lock is released, verify_microphone runs and updates cleanly.
        outcome2 = verify_microphone(fx.build_env(), hardware_check_path=hw_path)
        assert outcome2["action"] == "verified"
        assert outcome2["microphone_status"] == "ok"

    def test_power_cut_during_atomic_write_leaves_old_valid_file_intact(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os

        from silvasonic_hardware import io_utils
        from silvasonic_hardware.bench import verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r5-power-cut")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_path)
        old_bytes = hw_path.read_bytes()

        def _fail_replace(*_args: object, **_kwargs: object) -> None:
            raise OSError("simulated power cut before os.replace")

        monkeypatch.setattr(os, "replace", _fail_replace)
        with pytest.raises(OSError, match="simulated power cut"):
            verify_microphone(fx.build_env(), hardware_check_path=hw_path)

        # Old file stays byte-for-byte valid JSON, and no leftover temp files remain.
        assert hw_path.read_bytes() == old_bytes
        assert json.loads(hw_path.read_text(encoding="utf-8"))["overall"] == "warn"
        assert list(hw_path.parent.glob(f".{hw_path.name}.tmp.*")) == []
        _ = io_utils


# ── R11: Units, limits, build_image, and backward compatibility ──────────────


class TestR11UnitsBuildImageAndCompatibility:
    """R11: build_image knows new units/timer/lib, limits enforced, REQUIRED_SLOT_UNITS unchanged."""

    def test_required_slot_units_not_extended_and_older_image_remains_armable(
        self, tmp_path: Path
    ) -> None:
        import shutil

        from silvasonic_slot import units

        assert units.REQUIRED_SLOT_UNITS == (
            "silvasonic-slot-guard.service",
            "silvasonic-slot-confirm.service",
            "silvasonic-slot-deadline.timer",
            "silvasonic-slot-deadline.service",
            "silvasonic-slot-outer-deadline.timer",
            "silvasonic-slot-outer-deadline.service",
        )

        # Copy deploy/slot and remove the new mic-verify units -> older slot root stays valid!
        old_root = tmp_path / "pre-mic1-root"
        shutil.copytree(ROOT / "deploy" / "slot", old_root, symlinks=True)
        for rel in (
            "etc/systemd/system/silvasonic-hardware-mic-verify.service",
            "etc/systemd/system/silvasonic-hardware-mic-verify.timer",
            "etc/systemd/system/timers.target.wants/silvasonic-hardware-mic-verify.timer",
        ):
            p = old_root / rel
            if p.exists() or p.is_symlink():
                p.unlink()
        assert units.validate_slot_root_units(old_root) == []

    def test_new_mic_verify_unit_has_adr0020_limits_and_build_image_knows_all_artifacts(
        self,
    ) -> None:
        import os

        sys.path.insert(0, str(ROOT / "scripts"))
        import build_image
        from silvasonic_slot import units

        slot_root = ROOT / "deploy" / "slot"
        svc = slot_root / "etc" / "systemd" / "system" / "silvasonic-hardware-mic-verify.service"
        tmr = slot_root / "etc" / "systemd" / "system" / "silvasonic-hardware-mic-verify.timer"
        wants = (
            slot_root
            / "etc"
            / "systemd"
            / "system"
            / "timers.target.wants"
            / "silvasonic-hardware-mic-verify.timer"
        )
        udev = slot_root / "etc" / "udev" / "rules.d" / "95-silvasonic-hardware-inventory.rules"

        assert svc.is_file(), "missing silvasonic-hardware-mic-verify.service"
        assert tmr.is_file(), "missing silvasonic-hardware-mic-verify.timer"
        assert wants.is_symlink()
        assert os.readlink(wants) == "../silvasonic-hardware-mic-verify.timer"
        assert udev.is_file(), "missing udev rule for hotplug inventory refresh"

        svc_text = svc.read_text(encoding="utf-8")
        assert "MemoryMax=" in svc_text
        assert "CPUQuota=" in svc_text or "CPUWeight=" in svc_text
        assert "OOMScoreAdjust=500" in svc_text
        assert "FailureAction=" not in svc_text
        assert "Before=" not in svc_text
        assert "verify-microphone" in svc_text

        tmr_text = tmr.read_text(encoding="utf-8")
        assert "OnUnitActiveSec=1min" in tmr_text
        assert "Unit=silvasonic-hardware-mic-verify.service" in tmr_text

        assert units.validate_slot_root_units(slot_root) == []

        assert "silvasonic-hardware-mic-verify.service" in build_image.REQUIRED_HARDWARE_UNITS
        assert "silvasonic-hardware-mic-verify.timer" in build_image.REQUIRED_HARDWARE_UNITS
        assert (
            build_image.REQUIRED_HARDWARE_ENABLED_UNITS.get("silvasonic-hardware-mic-verify.timer")
            == "timers.target.wants"
        )
        assert (
            "usr/local/libexec/silvasonic_slot/usb_audio.py" in build_image._REQUIRED_SLOT_LIB_FILES
        )
