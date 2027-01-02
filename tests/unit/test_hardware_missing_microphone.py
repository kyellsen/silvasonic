"""Unit tests for missing-microphone bench verdicts and inventory status (mic1 R4, R8).

Uses fixture trees and injected clocks — zero wall-clock sleeps.
"""

from __future__ import annotations

import json
import shutil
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
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})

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

    def test_failed_delayed_verification_sets_overall_fail_stops_timer_and_keeps_other_files(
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
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})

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
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})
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
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})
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
    """R11: build_image knows new units/timer/lib; limits checked; REQUIRED_SLOT_UNITS intact."""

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


# ── Review 1 Findings 3, 5, 7 & R8 udev hotplug evaluation ───────────────────


def _evaluate_run_udev_rules(
    rule_text: str,
    *,
    action: str,
    chain: list[tuple[str, str]],
    env: dict[str, str],
) -> list[str]:
    """Evaluate udev rule lines matching ACTION/SUBSYSTEM/KERNEL/SUBSYSTEMS/ENV -> RUN+=."""
    import fnmatch
    import re

    token_re = re.compile(
        r'(?P<key>[A-Z]+)(?:\{(?P<attr>[^}]+)\})?(?P<op>==|!=|\+=|=)"(?P<value>(?:\\.|[^"\\])*)"'
    )
    rules: list[list[tuple[str, str | None, str, str]]] = []
    labels: dict[str, int] = {}
    for raw_line in rule_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        toks = [
            (m.group("key"), m.group("attr"), m.group("op"), m.group("value"))
            for m in token_re.finditer(line)
        ]
        assert toks, f"unparsed rule line: {line!r}"
        if len(toks) == 1 and toks[0][0] == "LABEL":
            labels[toks[0][3]] = len(rules)
        rules.append(toks)

    def _match_pat(actual: str, pat: str) -> bool:
        return any(fnmatch.fnmatchcase(actual, branch) for branch in pat.split("|"))

    dev_subsys, dev_kernel = chain[0]
    runs: list[str] = []
    idx = 0
    while idx < len(rules):
        toks = rules[idx]
        if len(toks) == 1 and toks[0][0] == "LABEL":
            idx += 1
            continue
        matched = True
        for key, attr, op, val in toks:
            if key == "ACTION":
                ok = _match_pat(action, val)
            elif key == "SUBSYSTEM":
                ok = _match_pat(dev_subsys, val)
            elif key == "KERNEL":
                ok = _match_pat(dev_kernel, val)
            elif key == "SUBSYSTEMS":
                ok = any(_match_pat(sub, val) for sub, _k in chain)
            elif key == "ENV" and op in ("==", "!="):
                ok = _match_pat(env.get(attr or "", ""), val)
            else:
                continue
            if op == "!=":
                ok = not ok
            if not ok:
                matched = False
                break
        if not matched:
            idx += 1
            continue
        goto_label: str | None = None
        for key, _attr, op, val in toks:
            if key == "RUN" and op == "+=":
                runs.append(val)
            elif key == "GOTO" and op == "=":
                goto_label = val
        idx = labels[goto_label] if goto_label is not None else idx + 1
    return runs


class TestReview1HardwareFindings:
    """Tests for review_1 Findings 3, 5, 7, systemd timer condition, and R8 udev behaviour."""

    def test_sigterm_during_decode_does_not_record_fail_and_keeps_timer(
        self, tmp_path: Path
    ) -> None:
        """Finding 3: SIGTERM during verify_microphone decode leaves file untouched and timer on."""
        import os
        import signal
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "f3-sigterm")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_path)
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})
        before_bytes = hw_path.read_bytes()

        cmds_seen: list[list[str]] = []
        fx.cmd_handler = lambda cmd: (
            cmds_seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
        )
        env = fx.build_env()

        def _killed_analyzer(_seg: Path) -> dict[str, object]:
            os.kill(os.getpid(), signal.SIGTERM)
            raise RuntimeError("corrupt or unreadable audio segment (decoder exited -15)")

        env.signal_analyzer = _killed_analyzer
        outcome = verify_microphone(env, hardware_check_path=hw_path, install_signal_handlers=True)
        assert outcome["action"] == "interrupted", outcome
        assert hw_path.read_bytes() == before_bytes
        assert not any(
            cmd[:2] == ["systemctl", "stop"] and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in cmds_seen
        ), cmds_seen

    def test_verify_microphone_budget_shorter_than_unit_timeout_and_no_condition_stall(
        self,
    ) -> None:
        """Finding 3 & timer: internal budget < TimeoutStartSec and no ConditionPathExists."""
        import re

        from silvasonic_hardware import bench

        svc = (
            ROOT
            / "deploy"
            / "slot"
            / "etc"
            / "systemd"
            / "system"
            / "silvasonic-hardware-mic-verify.service"
        )
        svc_text = svc.read_text(encoding="utf-8")
        m = re.search(r"^TimeoutStartSec=(\d+)s?$", svc_text, re.MULTILINE)
        assert m is not None, svc_text
        timeout_s = float(m.group(1))
        assert hasattr(bench, "MIC_VERIFY_BUDGET_SECONDS")
        assert 0.0 < bench.MIC_VERIFY_BUDGET_SECONDS < timeout_s
        # Without ConditionPathExists=, OnUnitActiveSec=1min keeps re-arming before bench writes.
        active_lines = [
            ln.strip()
            for ln in svc_text.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        assert not any(ln.startswith("ConditionPathExists=") for ln in active_lines)

    def test_failed_mic_unplugged_then_replaced_with_good_mic_verifies_automatically(
        self, tmp_path: Path
    ) -> None:
        """Finding 5: durable fail -> unplug resets to missing + starts timer -> good mic -> ok."""
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "f5-replace")
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        doc = _seed_missing_hardware_check(hw_path)
        raw_checks = doc["checks"]
        assert isinstance(raw_checks, list)
        checks = list(raw_checks)
        for idx, item in enumerate(checks):
            if isinstance(item, dict) and item.get("name") == "microphone":
                checks[idx] = {
                    "name": "microphone",
                    "status": "fail",
                    "summary": "constant/stuck signal",
                    "remedy": "replace the microphone",
                    "details": {"expected_count": 1, "found_count": 1, "usb_audio_count": 1},
                }
        doc["checks"] = checks
        doc["overall"] = "fail"
        hw_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

        cmds_seen: list[list[str]] = []
        fx.cmd_handler = lambda cmd: (
            cmds_seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
        )

        # 1. While the bad microphone is STILL connected (1 USB audio device), do not loop/reset.
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        env = fx.build_env()
        still_plugged = verify_microphone(env, hardware_check_path=hw_path)
        assert still_plugged["action"] == "not_missing"
        assert json.loads(hw_path.read_text(encoding="utf-8"))["overall"] == "fail"

        # 2. Bad microphone is unplugged (0 USB audio devices) -> transitions back to missing.
        import shutil

        cmds_seen.clear()
        shutil.rmtree(fx.sys_root / "bus" / "usb" / "devices")
        _add_usb_root_hub(fx, audio_devices=())
        unplugged = verify_microphone(env, hardware_check_path=hw_path)
        assert unplugged["action"] == "reset_to_missing", unplugged
        mid_doc = json.loads(hw_path.read_text(encoding="utf-8"))
        assert mid_doc["overall"] == "warn"
        mid_mic = next(c for c in mid_doc["checks"] if c["name"] == "microphone")
        assert mid_mic["status"] == "warn"
        assert mid_mic["details"]["code"] == "microphone_missing"
        assert any(
            cmd[:2] == ["systemctl", "start"] and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in cmds_seen
        ), cmds_seen

        # 3. Good replacement microphone plugged in: old pre-unplug segment alone yields no
        # verdict (first tick sets arrival baseline, second still waits); once the replacement
        # promotes its own newer segment, verify_microphone proves ok and stops the timer.
        cmds_seen.clear()
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        assert verify_microphone(env, hardware_check_path=hw_path)["action"] == "waiting"
        assert verify_microphone(env, hardware_check_path=hw_path)["action"] == "waiting"
        assert json.loads(hw_path.read_text(encoding="utf-8"))["overall"] == "warn"

        fx.write_segment(
            DEFAULT_TEST_INSTANCE_ID,
            kind="sine",
            filename="20261229T121500Z_11223344_00000002.flac",
            mtime=float(fx.btime + 900),
        )
        verified = verify_microphone(env, hardware_check_path=hw_path)
        assert verified["action"] == "verified", verified
        assert verified["microphone_status"] == "ok"
        assert verified["overall"] == "ok"
        status_doc = json.loads((fx.run_dir / "status.json").read_text(encoding="utf-8"))
        assert status_doc["microphones"]["verified"] is True

    def test_validate_slot_root_units_and_check_root_static_catch_every_mic1_regression(
        self, tmp_path: Path
    ) -> None:
        """Finding 7: behavioral mutation tests proving R11 unit, limit, udev, and lib checks."""
        import shutil

        sys.path.insert(0, str(ROOT / "scripts"))
        import build_image
        from silvasonic_slot import units

        from tests.unit.test_build_image import _make_clean_fabricated_root

        base = _make_clean_fabricated_root(tmp_path / "r11-clean", arch="amd64")
        assert build_image.check_root_static(base, arch="amd64", check_fstab_generator=False) == []
        assert units.validate_slot_root_units(base) == []

        def _clone(name: str) -> Path:
            dest = tmp_path / name
            shutil.copytree(base, dest, symlinks=True)
            return dest

        svc_rel = Path("etc/systemd/system/silvasonic-hardware-mic-verify.service")

        # 1. Drop MemoryMax=
        r_mem = _clone("no-mem")
        (r_mem / svc_rel).write_text(
            "\n".join(
                ln
                for ln in (r_mem / svc_rel).read_text(encoding="utf-8").splitlines()
                if not ln.startswith("MemoryMax=")
            )
            + "\n",
            encoding="utf-8",
        )
        assert any("MemoryMax" in f for f in units.validate_slot_root_units(r_mem))
        assert any(
            "MemoryMax" in f
            for f in build_image.check_root_static(r_mem, arch="amd64", check_fstab_generator=False)
        )

        # 2. Drop CPUQuota= and CPUWeight=
        r_cpu = _clone("no-cpu")
        (r_cpu / svc_rel).write_text(
            "\n".join(
                ln
                for ln in (r_cpu / svc_rel).read_text(encoding="utf-8").splitlines()
                if not ln.startswith(("CPUQuota=", "CPUWeight="))
            )
            + "\n",
            encoding="utf-8",
        )
        assert any("CPU" in f for f in units.validate_slot_root_units(r_cpu))
        assert any(
            "CPU" in f
            for f in build_image.check_root_static(r_cpu, arch="amd64", check_fstab_generator=False)
        )

        # 3. Lower OOMScoreAdjust below 400
        r_oom = _clone("low-oom")
        (r_oom / svc_rel).write_text(
            (r_oom / svc_rel)
            .read_text(encoding="utf-8")
            .replace("OOMScoreAdjust=500", "OOMScoreAdjust=100"),
            encoding="utf-8",
        )
        assert any("OOMScoreAdjust" in f for f in units.validate_slot_root_units(r_oom))

        # 4. Add FailureAction=reboot
        r_fa = _clone("with-fa")
        (r_fa / svc_rel).write_text(
            (r_fa / svc_rel)
            .read_text(encoding="utf-8")
            .replace("[Unit]\n", "[Unit]\nFailureAction=reboot\n"),
            encoding="utf-8",
        )
        assert any("FailureAction" in f for f in units.validate_slot_root_units(r_fa))

        # 5. Add Before=silvasonic-recorder@.service
        r_bef = _clone("with-before")
        (r_bef / svc_rel).write_text(
            (r_bef / svc_rel)
            .read_text(encoding="utf-8")
            .replace("[Unit]\n", "[Unit]\nBefore=silvasonic-recorder@.service\n"),
            encoding="utf-8",
        )
        assert any("Before=" in f for f in units.validate_slot_root_units(r_bef))

        # 6. Remove timer unit
        r_tmr = _clone("no-timer")
        (r_tmr / "etc/systemd/system/silvasonic-hardware-mic-verify.timer").unlink()
        assert any(
            "silvasonic-hardware-mic-verify.timer" in f
            for f in build_image.check_root_static(r_tmr, arch="amd64", check_fstab_generator=False)
        )

        # 7. Remove timer enablement symlink
        r_lnk = _clone("no-timer-link")
        (
            r_lnk / "etc/systemd/system/timers.target.wants/silvasonic-hardware-mic-verify.timer"
        ).unlink()
        assert any(
            "silvasonic-hardware-mic-verify.timer" in f
            for f in build_image.check_root_static(r_lnk, arch="amd64", check_fstab_generator=False)
        )

        # 8. Remove udev rule
        r_udev = _clone("no-udev")
        (r_udev / "etc/udev/rules.d/95-silvasonic-hardware-inventory.rules").unlink()
        assert any(
            "95-silvasonic-hardware-inventory.rules" in f
            for f in build_image.check_root_static(
                r_udev, arch="amd64", check_fstab_generator=False
            )
        )

        # 9. Remove usb_audio.py
        r_lib = _clone("no-usb-lib")
        (r_lib / "usr/local/libexec/silvasonic_slot/usb_audio.py").unlink()
        assert any(
            "usb_audio.py" in f
            for f in build_image.check_root_static(r_lib, arch="amd64", check_fstab_generator=False)
        )

    def test_hotplug_udev_rule_matches_usb_audio_and_sound_cards_only(self) -> None:
        """R8 & Finding 5: udev rule triggers inventory (and mic-verify on remove) cleanly."""
        rule_path = (
            ROOT
            / "deploy"
            / "slot"
            / "etc"
            / "udev"
            / "rules.d"
            / "95-silvasonic-hardware-inventory.rules"
        )
        text = rule_path.read_text(encoding="utf-8")

        # 1. USB audio interface add -> inventory refresh only.
        runs_add = _evaluate_run_udev_rules(
            text,
            action="add",
            chain=[("usb", "1-1:1.0"), ("usb", "1-1"), ("usb", "usb1")],
            env={"DEVTYPE": "usb_interface", "INTERFACE": "1/1/0"},
        )
        assert any("silvasonic-hardware-inventory.service" in r for r in runs_add), runs_add

        # 2. USB audio interface remove -> inventory refresh AND mic-verify (for Finding 5 reset).
        runs_rem = _evaluate_run_udev_rules(
            text,
            action="remove",
            chain=[("usb", "1-1:1.0"), ("usb", "1-1"), ("usb", "usb1")],
            env={"DEVTYPE": "usb_interface", "INTERFACE": "1/1/0"},
        )
        assert any("silvasonic-hardware-inventory.service" in r for r in runs_rem), runs_rem
        assert any("silvasonic-hardware-mic-verify.service" in r for r in runs_rem), runs_rem

        # 3. Non-audio USB interface (HID class 3) -> ignored.
        runs_hid = _evaluate_run_udev_rules(
            text,
            action="add",
            chain=[("usb", "1-2:1.0"), ("usb", "1-2"), ("usb", "usb1")],
            env={"DEVTYPE": "usb_interface", "INTERFACE": "3/1/1"},
        )
        assert runs_hid == []

        # 4. USB sound card initialized -> inventory refresh.
        runs_snd = _evaluate_run_udev_rules(
            text,
            action="change",
            chain=[("sound", "card0"), ("usb", "1-1:1.0"), ("usb", "1-1"), ("usb", "usb1")],
            env={"SOUND_INITIALIZED": "1"},
        )
        assert any("silvasonic-hardware-inventory.service" in r for r in runs_snd), runs_snd

        # 5. Platform HDMI sound card -> ignored on add/change.
        runs_hdmi = _evaluate_run_udev_rules(
            text,
            action="change",
            chain=[("sound", "card1"), ("platform", "vc4-hdmi-0")],
            env={"SOUND_INITIALIZED": "1"},
        )
        assert runs_hdmi == []

        # 6. Sound card remove -> inventory refresh.
        runs_snd_rem = _evaluate_run_udev_rules(
            text,
            action="remove",
            chain=[("sound", "card0"), ("usb", "1-1:1.0")],
            env={},
        )
        assert any("silvasonic-hardware-inventory.service" in r for r in runs_snd_rem), runs_snd_rem


# ── Review 2 Finding 1: Microphone plugged in while bench runs ───────────────


class TestReview2BenchMidRunHotplug:
    """Finding 1: a healthy microphone plugged in while run_bench executes must not fail."""

    @pytest.mark.parametrize("plugged_during_bench", [True, False])
    def test_mic_plugged_during_bench_passes_with_fresh_inventory(
        self, tmp_path: Path, plugged_during_bench: bool
    ) -> None:
        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / f"r2-f1-{plugged_during_bench}")
        if plugged_during_bench:
            # Start bench with ZERO microphones connected (no /proc/asound, 0 USB audio).
            import shutil

            shutil.rmtree(fx.proc_root / "asound")
            shutil.rmtree(fx.recorder_run_dir)
            shutil.rmtree(fx.recorder_data_dir)
            _add_usb_root_hub(fx, audio_devices=())
        else:
            _add_usb_root_hub(fx, audio_devices=("1-1",))

        env = fx.build_env()
        orig_load = env.load_runner

        def _load_plugs_mic_in(dur: float, stop: object) -> None:
            if plugged_during_bench:
                # Plug the microphone in during the 30 s thermal load step!
                _add_usb_root_hub(fx, audio_devices=("1-1",))
                fx.add_usb_mic(card=0)
                fx.set_recorder_status(
                    DEFAULT_TEST_INSTANCE_ID,
                    state="recording",
                    segments_promoted=1,
                )
                fx.write_segment(DEFAULT_TEST_INSTANCE_ID, kind="sine")
            if orig_load is not None:
                orig_load(dur, stop)

        env.load_runner = _load_plugs_mic_in
        result = run_bench(
            env,
            HardwareExpected(
                ram_gib_min=4,
                fan=True,
                medium="sd",
                network=("ethernet",),
                power="supply",
                microphone_profile="ultramic_384_evo",
                microphones_expected=1,
            ),
            output_path=fx.data_dir / "update" / "hardware-check.json",
        )
        by_name = {c["name"]: c for c in result["checks"]}
        assert by_name["microphone"]["status"] == "ok", by_name["microphone"]
        assert result["overall"] == "ok", result

    def test_one_of_two_mics_plugged_during_bench_passes(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r2-f1-one-of-two")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        env = fx.build_env()
        orig_load = env.load_runner

        def _load_plugs_second_mic(dur: float, stop: object) -> None:
            _add_usb_root_hub(fx, audio_devices=("1-1", "1-2"))
            fx.add_usb_mic(card=2)
            fx.set_recorder_status(
                "0869-0389-TEST0002",
                state="recording",
                segments_promoted=1,
            )
            fx.write_segment("0869-0389-TEST0002", kind="sine")
            if orig_load is not None:
                orig_load(dur, stop)

        env.load_runner = _load_plugs_second_mic
        result = run_bench(
            env,
            HardwareExpected(
                ram_gib_min=4,
                fan=True,
                medium="sd",
                network=("ethernet",),
                power="supply",
                microphone_profile="ultramic_384_evo",
                microphones_expected=2,
            ),
            output_path=fx.data_dir / "update" / "hardware-check.json",
        )
        by_name = {c["name"]: c for c in result["checks"]}
        assert by_name["microphone"]["status"] == "ok", by_name["microphone"]
        assert result["overall"] == "ok", result

    def test_mic_plugged_right_before_check_microphone_waits_for_alsa_and_segment(
        self, tmp_path: Path
    ) -> None:
        """USB arrives first, ALSA card appears 2 s later, segment promotes 4 s later -> ok."""
        import shutil

        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r2-f1-wait-alsa")
        shutil.rmtree(fx.proc_root / "asound")
        shutil.rmtree(fx.recorder_run_dir)
        shutil.rmtree(fx.recorder_data_dir)
        _add_usb_root_hub(fx, audio_devices=("1-1",))

        env = fx.build_env()
        ticks = {"n": 0}
        orig_sleep = env.sleep

        def _sleep_advances_arrival(sec: float) -> None:
            orig_sleep(sec)
            ticks["n"] += 1
            if ticks["n"] == 2:
                fx.add_usb_mic(card=0)
            elif ticks["n"] == 4:
                fx.set_recorder_status(
                    DEFAULT_TEST_INSTANCE_ID,
                    state="recording",
                    segments_promoted=1,
                )
                fx.write_segment(DEFAULT_TEST_INSTANCE_ID, kind="sine")

        env.sleep = _sleep_advances_arrival
        inv = collect_inventory(env)
        assert inv["audio_devices"] == []
        res = check_microphone(
            env,
            inv,
            HardwareExpected(
                microphone_profile="ultramic_384_evo",
                microphones_expected=1,
            ),
            deadline_m=env.monotonic() + 60.0,
        )
        assert res["status"] == "ok", res

    def test_mic_arriving_with_too_little_bench_budget_defers_instead_of_false_fail(
        self, tmp_path: Path
    ) -> None:
        """Mic arriving during bench with < settle budget left warns (deferred) instead of fail."""
        import shutil

        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r2-f1-low-budget")
        shutil.rmtree(fx.proc_root / "asound")
        shutil.rmtree(fx.recorder_run_dir)
        shutil.rmtree(fx.recorder_data_dir)
        _add_usb_root_hub(fx, audio_devices=())

        env = fx.build_env()
        # Consume 144 s during thermal load (leaving only ~2 s of the 150 s active budget),
        # and plug the USB microphone in right then before ALSA/Recorder has settled.
        env.load_duration_s = 144.0

        def _slow_load_plugs_mic_late(dur: float, _stop: object) -> None:
            fx.clock.sleep(dur)
            _add_usb_root_hub(fx, audio_devices=("1-1",))

        env.load_runner = _slow_load_plugs_mic_late
        result = run_bench(
            env,
            HardwareExpected(
                ram_gib_min=4,
                fan=True,
                medium="sd",
                network=("ethernet",),
                power="supply",
                microphone_profile="ultramic_384_evo",
                microphones_expected=1,
            ),
            output_path=fx.data_dir / "update" / "hardware-check.json",
        )
        by_name = {c["name"]: c for c in result["checks"]}
        assert by_name["microphone"]["status"] == "warn", by_name["microphone"]
        assert by_name["microphone"]["details"]["code"] == "microphone_missing"
        assert result["overall"] == "warn", result


# ── Round 4 Review Findings 1, 2, 3 (decisions.md) ──────────────────────────


class TestRound4ReviewFindings:
    """Tests moved from test_review_findings.py plus decision-matrix cases for Findings 1-3."""

    @staticmethod
    def _mic_check(hw_path: Path) -> dict[str, object]:
        doc = json.loads(hw_path.read_text(encoding="utf-8"))
        return next(c for c in doc["checks"] if c["name"] == "microphone")

    @staticmethod
    def _make_stuck_segment(fx: BoardFixture) -> None:
        for seg in fx.recorder_data_dir.rglob("*.flac"):
            seg.unlink()
        fx.write_segment(DEFAULT_TEST_INSTANCE_ID, kind="constant")

    def test_a_fail_of_present_mic_survives_while_other_is_missing_then_unplug_resets(
        self, tmp_path: Path
    ) -> None:
        """Finding 1: 2 expected, 1 stuck + 1 absent stays fail; unplugging defective -> missing."""
        import shutil
        import subprocess

        from silvasonic_hardware.bench import HardwareExpected, run_bench, verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r4-f1")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        self._make_stuck_segment(fx)
        hw = fx.data_dir / "update" / "hardware-check.json"
        exp = HardwareExpected(
            ram_gib_min=4,
            fan=True,
            medium="sd",
            network=("ethernet",),
            power="supply",
            microphone_profile="ultramic_384_evo",
            microphones_expected=2,
        )

        seen: list[list[str]] = []
        fx.cmd_handler = lambda c: seen.append(c) or subprocess.CompletedProcess(c, 0, "", "")

        doc = run_bench(fx.build_env(), exp, output_path=hw)
        assert doc["overall"] == "fail"
        mic0 = self._mic_check(hw)
        assert mic0["status"] == "fail"
        assert isinstance(mic0["details"], dict)
        assert mic0["details"].get("usb_audio_count") == 1

        # Next timer ticks while defective mic stays connected: fail MUST survive and timer stops.
        seen.clear()
        for _ in range(3):
            out = verify_microphone(fx.build_env(), hardware_check_path=hw)
            assert out["action"] == "not_missing", out
            assert self._mic_check(hw)["status"] == "fail"
            assert json.loads(hw.read_text(encoding="utf-8"))["overall"] == "fail"
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] in seen

        # Now unplug the defective mic (1 -> 0 < recorded 1 and < expected 2): returns to missing.
        seen.clear()
        shutil.rmtree(fx.sys_root / "bus" / "usb" / "devices")
        _add_usb_root_hub(fx, audio_devices=())
        unplugged = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert unplugged["action"] == "reset_to_missing", unplugged
        mic_after = self._mic_check(hw)
        assert mic_after["status"] == "warn"
        assert isinstance(mic_after["details"], dict)
        assert mic_after["details"].get("code") == "microphone_missing"
        assert mic_after["details"].get("usb_audio_count") == 0
        assert any(
            cmd[:2] == ["systemctl", "start"] and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in seen
        ), seen

    @pytest.mark.parametrize("initial_kind", ["ok", "warn"])
    def test_b_verified_ok_or_warn_unplugged_and_replaced_is_proved_again(
        self, tmp_path: Path, initial_kind: str
    ) -> None:
        """Finding 2: verified ok/warn -> re-enum no-op -> unplug -> stuck replacement -> fail."""
        import shutil
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / f"r4-f2-{initial_kind}")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        if initial_kind == "warn":
            for seg in fx.recorder_data_dir.rglob("*.flac"):
                seg.unlink()
            fx.write_segment(DEFAULT_TEST_INSTANCE_ID, kind="clipped")
        hw = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw)
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})

        seen: list[list[str]] = []
        fx.cmd_handler = lambda c: seen.append(c) or subprocess.CompletedProcess(c, 0, "", "")

        first = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert first["microphone_status"] == initial_kind, first
        mic_init = self._mic_check(hw)
        assert isinstance(mic_init["details"], dict)
        assert mic_init["details"].get("usb_audio_count") == 1

        # Short USB re-enumeration (device back when check runs): changes nothing, writes nothing.
        before_bytes = hw.read_bytes()
        before_mtime_ns = hw.stat().st_mtime_ns
        reenum = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert reenum["action"] == "not_missing", reenum
        assert hw.read_bytes() == before_bytes
        assert hw.stat().st_mtime_ns == before_mtime_ns

        # Unplug (running via udev remove, or absent at first tick after boot): returns to missing.
        seen.clear()
        shutil.rmtree(fx.sys_root / "bus" / "usb" / "devices")
        _add_usb_root_hub(fx, audio_devices=())
        unplugged = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert unplugged["action"] == "reset_to_missing", unplugged
        assert self._mic_check(hw)["status"] == "warn"
        assert any(
            cmd[:2] == ["systemctl", "start"] and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in seen
        ), seen

        # Plug in a stuck replacement microphone: arrival tick writes baseline, new segment -> fail.
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        assert verify_microphone(fx.build_env(), hardware_check_path=hw)["action"] == "waiting"
        fx.write_segment(
            DEFAULT_TEST_INSTANCE_ID,
            kind="constant",
            filename="20261229T121600Z_11223344_00000002.flac",
            mtime=float(fx.btime + 960),
        )
        replaced = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert replaced["action"] == "verified", replaced
        assert replaced["microphone_status"] == "fail"
        assert self._mic_check(hw)["status"] == "fail"
        assert json.loads(hw.read_text(encoding="utf-8"))["overall"] == "fail"

    @pytest.mark.parametrize(
        ("legacy_status", "expected_action", "expected_mic_status"),
        [
            ("ok", "reset_to_missing", "warn"),
            ("warn", "reset_to_missing", "warn"),
            ("fail", "not_missing", "fail"),
        ],
    )
    def test_legacy_file_without_usb_audio_count_falls_back_by_status(
        self,
        tmp_path: Path,
        legacy_status: str,
        expected_action: str,
        expected_mic_status: str,
    ) -> None:
        """Pre-mic1 files without details.usb_audio_count: ok/warn use expected; fail stays fail."""
        import shutil
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / f"r4-legacy-{legacy_status}")
        shutil.rmtree(fx.sys_root / "bus" / "usb" / "devices", ignore_errors=True)
        _add_usb_root_hub(fx, audio_devices=())
        hw = fx.data_dir / "update" / "hardware-check.json"
        doc = _seed_missing_hardware_check(hw)
        raw_checks = doc["checks"]
        assert isinstance(raw_checks, list)
        checks = list(raw_checks)
        for idx, item in enumerate(checks):
            if isinstance(item, dict) and item.get("name") == "microphone":
                checks[idx] = {
                    "name": "microphone",
                    "status": legacy_status,
                    "summary": f"legacy {legacy_status}",
                    "remedy": None if legacy_status == "ok" else "check microphone",
                    "details": {"expected_count": 1},  # no usb_audio_count
                }
        doc["checks"] = checks
        doc["overall"] = legacy_status
        hw.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

        seen: list[list[str]] = []
        fx.cmd_handler = lambda c: seen.append(c) or subprocess.CompletedProcess(c, 0, "", "")

        out = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert out["action"] == expected_action, out
        assert self._mic_check(hw)["status"] == expected_mic_status
        if expected_action == "not_missing":
            assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] in seen

    def test_c_station_without_hardware_check_or_unreadable_stops_timer_unless_mark_exists(
        self, tmp_path: Path
    ) -> None:
        """Finding 3: missing/unreadable hardware-check stops timer iff provisioned.json absent."""
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        # 1. No hardware-check.json and no provisioned.json -> stop timer.
        fx1 = BoardFixture(tmp_path / "r4-f3-nofile-nomark")
        fx1.init_dirs()
        seen1: list[list[str]] = []
        fx1.cmd_handler = lambda c: seen1.append(c) or subprocess.CompletedProcess(c, 0, "", "")
        hw1 = fx1.data_dir / "update" / "hardware-check.json"
        out1 = verify_microphone(fx1.build_env(), hardware_check_path=hw1)
        assert out1["action"] == "no_hardware_check"
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] in seen1

        # 2. No hardware-check.json while provisioned.json exists -> keep timer running.
        fx2 = BoardFixture(tmp_path / "r4-f3-nofile-mark")
        fx2.init_dirs()
        (fx2.data_dir / "update" / "provisioned.json").write_text(
            '{"schema_version": 1, "microphones_expected": 1, "state": "pending"}\n',
            encoding="utf-8",
        )
        seen2: list[list[str]] = []
        fx2.cmd_handler = lambda c: seen2.append(c) or subprocess.CompletedProcess(c, 0, "", "")
        hw2 = fx2.data_dir / "update" / "hardware-check.json"
        out2 = verify_microphone(fx2.build_env(), hardware_check_path=hw2)
        assert out2["action"] == "no_hardware_check"
        assert not any(
            cmd[:2] == ["systemctl", "stop"] and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in seen2
        ), seen2

        # 3. Unreadable/corrupt hardware-check.json and no provisioned.json -> stop timer.
        fx3 = BoardFixture(tmp_path / "r4-f3-corrupt-nomark")
        fx3.init_dirs()
        hw3 = fx3.data_dir / "update" / "hardware-check.json"
        hw3.write_text("{corrupt json", encoding="utf-8")
        seen3: list[list[str]] = []
        fx3.cmd_handler = lambda c: seen3.append(c) or subprocess.CompletedProcess(c, 0, "", "")
        out3 = verify_microphone(fx3.build_env(), hardware_check_path=hw3)
        assert out3["action"] == "unreadable"
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] in seen3

        # 4. Unreadable/corrupt hardware-check.json while provisioned.json exists -> keep running.
        fx4 = BoardFixture(tmp_path / "r4-f3-corrupt-mark")
        fx4.init_dirs()
        (fx4.data_dir / "update" / "provisioned.json").write_text(
            '{"schema_version": 1, "microphones_expected": 1, "state": "pending"}\n',
            encoding="utf-8",
        )
        hw4 = fx4.data_dir / "update" / "hardware-check.json"
        hw4.write_text("{corrupt json", encoding="utf-8")
        seen4: list[list[str]] = []
        fx4.cmd_handler = lambda c: seen4.append(c) or subprocess.CompletedProcess(c, 0, "", "")
        out4 = verify_microphone(fx4.build_env(), hardware_check_path=hw4)
        assert out4["action"] == "unreadable"
        assert not any(
            cmd[:2] == ["systemctl", "stop"] and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in seen4
        ), seen4


# ── Post-Round-4 Review 1 Findings 1, 2, 3 ──────────────────────────────────


class TestReview1PostRound4Findings:
    """Reproduce Review 1 Findings 1-3 (partial 2-mic proof, late segment defer, playback USB)."""

    @staticmethod
    def _mic_check(hw_path: Path) -> dict[str, object]:
        doc = json.loads(hw_path.read_text(encoding="utf-8"))
        return next(c for c in doc["checks"] if c["name"] == "microphone")

    @staticmethod
    def _make_stuck_segment(fx: BoardFixture, instance_id: str = DEFAULT_TEST_INSTANCE_ID) -> None:
        for seg in fx.recorder_data_dir.rglob("*.flac"):
            if instance_id in str(seg):
                seg.unlink()
        fx.write_segment(instance_id, kind="constant")

    def test_f1_two_expected_one_arrives_later_defective_is_proved_immediately(
        self, tmp_path: Path
    ) -> None:
        """Finding 1: 2 expected, 0 initially, 1 stuck mic arrives -> fail without waiting."""
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r4-f1-defective")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        self._make_stuck_segment(fx)
        hw = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw, expected_count=2)
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})

        seen: list[list[str]] = []
        fx.cmd_handler = lambda c: seen.append(c) or subprocess.CompletedProcess(c, 0, "", "")

        out = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert out["action"] == "verified", out
        assert out["microphone_status"] == "fail"
        mic = self._mic_check(hw)
        assert mic["status"] == "fail"
        assert isinstance(mic["details"], dict)
        assert mic["details"].get("usb_audio_count") == 1
        assert json.loads(hw.read_text(encoding="utf-8"))["overall"] == "fail"
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] in seen

    def test_f1_two_expected_partial_healthy_stored_no_redecode_then_replace_and_second(
        self, tmp_path: Path
    ) -> None:
        """Finding 1: 1 of 2 healthy stored once (no re-decode), unplug/replace & 2nd proved."""
        import shutil
        import subprocess

        from silvasonic_hardware.bench import _analyze_segment_subprocess, verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r4-f1-partial")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        hw = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw, expected_count=2)
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})

        seen: list[list[str]] = []
        fx.cmd_handler = lambda c: seen.append(c) or subprocess.CompletedProcess(c, 0, "", "")

        decode_calls = 0

        def _counting_analyzer(path: Path) -> dict[str, object]:
            nonlocal decode_calls
            decode_calls += 1
            return _analyze_segment_subprocess(fx.build_env(), path)

        # Tick 1: mic #1 arrives healthy -> verified_partial, stored, timer stays running.
        env1 = fx.build_env()
        env1.signal_analyzer = _counting_analyzer
        out1 = verify_microphone(env1, hardware_check_path=hw)
        assert out1["action"] == "verified_partial", out1
        assert decode_calls == 1
        mic1 = self._mic_check(hw)
        assert mic1["status"] == "warn"
        assert isinstance(mic1["details"], dict)
        assert mic1["details"].get("code") == "microphone_missing"
        assert mic1["details"].get("found_count") == 1
        assert mic1["details"].get("usb_audio_count") == 1
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] not in seen

        # Tick 2: still only mic #1 -> cheap waiting, zero extra decodes, file untouched.
        before_bytes = hw.read_bytes()
        env2 = fx.build_env()
        env2.signal_analyzer = _counting_analyzer
        out2 = verify_microphone(env2, hardware_check_path=hw)
        assert out2["action"] == "waiting", out2
        assert decode_calls == 1
        assert hw.read_bytes() == before_bytes

        # Unplug mic #1 while mic #2 is still absent -> drops recorded found_count back to 0.
        shutil.rmtree(fx.sys_root / "bus" / "usb" / "devices")
        _add_usb_root_hub(fx, audio_devices=())
        env3 = fx.build_env()
        env3.signal_analyzer = _counting_analyzer
        out3 = verify_microphone(env3, hardware_check_path=hw)
        assert out3["action"] == "reset_to_missing", out3
        mic3 = self._mic_check(hw)
        assert isinstance(mic3["details"], dict)
        assert mic3["details"].get("found_count") == 0
        assert mic3["details"].get("usb_audio_count") == 0

        # Plug in a stuck replacement mic #1 while mic #2 is still absent -> arrival tick + new seg.
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        env4a = fx.build_env()
        env4a.signal_analyzer = _counting_analyzer
        assert verify_microphone(env4a, hardware_check_path=hw)["action"] == "waiting"
        fx.write_segment(
            DEFAULT_TEST_INSTANCE_ID,
            kind="constant",
            filename="20261229T121700Z_11223344_00000002.flac",
            mtime=float(fx.btime + 1020),
        )
        env4 = fx.build_env()
        env4.signal_analyzer = _counting_analyzer
        out4 = verify_microphone(env4, hardware_check_path=hw)
        assert out4["action"] == "verified", out4
        assert out4["microphone_status"] == "fail"
        assert self._mic_check(hw)["status"] == "fail"

        # Now test healthy completion: reset to partial 1-of-2 healthy, then plug in healthy mic #2.
        for seg in fx.recorder_data_dir.rglob("*.flac"):
            seg.unlink()
        fx.write_segment(DEFAULT_TEST_INSTANCE_ID, kind="sine", mtime=float(fx.btime + 1100))
        _seed_missing_hardware_check(hw, expected_count=2)
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})
        seen.clear()
        out5 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert out5["action"] == "verified_partial", out5

        _add_usb_root_hub(fx, audio_devices=("1-1", "1-2"))
        fx.add_usb_mic(card=2)
        assert verify_microphone(fx.build_env(), hardware_check_path=hw)["action"] == "waiting"
        fx.write_segment(
            DEFAULT_TEST_INSTANCE_ID,
            kind="sine",
            filename="20261229T122000Z_11223344_00000003.flac",
            mtime=float(fx.btime + 1200),
        )
        fx.set_recorder_status("0869-0389-TEST0002", state="recording", segments_promoted=1)
        fx.write_segment("0869-0389-TEST0002", kind="sine", mtime=float(fx.btime + 1200))
        out6 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert out6["action"] == "verified", out6
        assert out6["microphone_status"] == "ok"
        assert json.loads(hw.read_text(encoding="utf-8"))["overall"] == "ok"
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] in seen

    def test_f2_healthy_mic_plugged_just_before_mic_check_defers_after_15s_wait(
        self, tmp_path: Path
    ) -> None:
        """Finding 2: mic plugged just before check_microphone (>15 s to 1st segment) defers."""
        import shutil
        import subprocess

        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r4-f2-defer")
        shutil.rmtree(fx.proc_root / "asound")
        shutil.rmtree(fx.recorder_run_dir)
        shutil.rmtree(fx.recorder_data_dir)
        _add_usb_root_hub(fx, audio_devices=())

        seen: list[list[str]] = []
        env = fx.build_env()
        orig_cmd_runner = env.cmd_runner

        def _recording_cmd_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            seen.append(cmd)
            if cmd and cmd[0] == "systemctl":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return orig_cmd_runner(cmd)

        env.cmd_runner = _recording_cmd_runner
        orig_load = env.load_runner

        def _plug_mic_without_segment_yet(dur: float, stop: object) -> None:
            # Mic is plugged right before check_microphone (ALSA up, first segment > 15 s away).
            _add_usb_root_hub(fx, audio_devices=("1-1",))
            fx.add_usb_mic(card=0)
            if orig_load is not None:
                orig_load(dur, stop)

        env.load_runner = _plug_mic_without_segment_yet
        result = run_bench(
            env,
            HardwareExpected(
                ram_gib_min=4,
                fan=True,
                medium="sd",
                network=("ethernet",),
                power="supply",
                microphone_profile="ultramic_384_evo",
                microphones_expected=1,
            ),
            output_path=fx.data_dir / "update" / "hardware-check.json",
        )
        by_name = {c["name"]: c for c in result["checks"]}
        assert by_name["microphone"]["status"] == "warn", by_name["microphone"]
        assert by_name["microphone"]["details"]["code"] == "microphone_missing"
        assert by_name["microphone"]["details"].get("deferred_late_arrival") is True
        assert result["overall"] == "warn", result
        assert any(
            cmd[:2] == ["systemctl", "start"] and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in seen
        ), seen

        # Control: a mic already present at bench start with no promoted segment still fails!
        fx_ctrl, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r4-f2-ctrl")
        shutil.rmtree(fx_ctrl.recorder_run_dir)
        shutil.rmtree(fx_ctrl.recorder_data_dir)
        _add_usb_root_hub(fx_ctrl, audio_devices=("1-1",))
        res_ctrl = run_bench(
            fx_ctrl.build_env(),
            HardwareExpected(
                ram_gib_min=4,
                fan=True,
                medium="sd",
                network=("ethernet",),
                power="supply",
                microphone_profile="ultramic_384_evo",
                microphones_expected=1,
            ),
            output_path=fx_ctrl.data_dir / "update" / "hardware-check.json",
        )
        by_name_ctrl = {c["name"]: c for c in res_ctrl["checks"]}
        assert by_name_ctrl["microphone"]["status"] == "fail", by_name_ctrl["microphone"]

    def test_f3_playback_only_usb_audio_beside_good_mic_passes_bench(self, tmp_path: Path) -> None:
        """Finding 3: playback-only USB audio card beside an expected healthy mic passes bench."""
        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r4-f3-playback")
        # 1 healthy capture USB mic (card1 on 1-1) + 1 playback-only USB audio card (card2 on 1-2).
        _add_usb_root_hub(fx, audio_devices=("1-1", "1-2"))
        card2_dir = fx.proc_root / "asound" / "card2"
        card2_dir.mkdir(parents=True, exist_ok=True)
        (card2_dir / "usbid").write_text("0d8c:0014\n", encoding="utf-8")
        (card2_dir / "id").write_text("USBSpeaker\n", encoding="utf-8")
        (card2_dir / "stream0").write_text(
            "USB Speaker at usb-0000:01:00.0-1.2, full speed : USB Audio\n\n"
            "Playback:\n  Status: Stop\n",
            encoding="utf-8",
        )

        result = run_bench(
            fx.build_env(),
            HardwareExpected(
                ram_gib_min=4,
                fan=True,
                medium="sd",
                network=("ethernet",),
                power="supply",
                microphone_profile="ultramic_384_evo",
                microphones_expected=1,
            ),
            output_path=fx.data_dir / "update" / "hardware-check.json",
        )
        by_name = {c["name"]: c for c in result["checks"]}
        assert by_name["microphone"]["status"] == "ok", by_name["microphone"]
        assert result["overall"] == "ok", result

        # Control: 0 capture cards with 1 USB audio device (expected 1) still fails as defect.
        import shutil

        fx_drv, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r4-f3-ctrl")
        shutil.rmtree(fx_drv.proc_root / "asound")
        shutil.rmtree(fx_drv.recorder_run_dir)
        shutil.rmtree(fx_drv.recorder_data_dir)
        _add_usb_root_hub(fx_drv, audio_devices=("1-1",))
        res_drv = run_bench(
            fx_drv.build_env(),
            HardwareExpected(
                ram_gib_min=4,
                fan=True,
                medium="sd",
                network=("ethernet",),
                power="supply",
                microphone_profile="ultramic_384_evo",
                microphones_expected=1,
            ),
            output_path=fx_drv.data_dir / "update" / "hardware-check.json",
        )
        by_name_drv = {c["name"]: c for c in res_drv["checks"]}
        assert by_name_drv["microphone"]["status"] == "fail", by_name_drv["microphone"]


# ── Post-Round-4 Review 2 Findings 1 & 2 ────────────────────────────────────


class TestReview2PostRound4Findings:
    """Reproduce Review 2 Findings 1-2 (2nd mic starting up, unplug good of 2 hides bad)."""

    @staticmethod
    def _mic_check(hw_path: Path) -> dict[str, object]:
        doc = json.loads(hw_path.read_text(encoding="utf-8"))
        return next(c for c in doc["checks"] if c["name"] == "microphone")

    def test_f1_second_healthy_mic_still_starting_defers_then_ok_and_broken_fails_at_limit(
        self, tmp_path: Path
    ) -> None:
        """Finding 1 (segment): 2nd healthy mic starting (>15 s) defers -> ok; broken fails."""
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        # Part A: healthy 2nd mic whose first segment arrives after tick 1 (>15 s).
        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r4-r2-f1-seg-ok")
        _add_usb_root_hub(fx, audio_devices=("1-1", "1-2"))
        fx.add_usb_mic(card=2)  # 2nd ALSA card up, but no promoted segment yet
        hw = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw, expected_count=2)
        _seed_mic_verify_baseline(fx, usb_audio_count=2, workspaces={})

        seen: list[list[str]] = []
        fx.cmd_handler = lambda c: seen.append(c) or subprocess.CompletedProcess(c, 0, "", "")

        # Tick 1: mic #1 ready, mic #2 still starting -> defer (warn), timer stays running.
        out1 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert out1["action"] == "verified_partial", out1
        mic1 = self._mic_check(hw)
        assert mic1["status"] == "warn", mic1
        assert isinstance(mic1["details"], dict)
        assert mic1["details"].get("code") == "microphone_missing"
        assert mic1["details"].get("deferred_late_arrival") is True
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] not in seen

        # Mic #2 finishes starting and promotes its first sine segment -> tick 2 verifies ok!
        fx.set_recorder_status("0869-0389-TEST0002", state="recording", segments_promoted=1)
        fx.write_segment("0869-0389-TEST0002", kind="sine")
        out2 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert out2["action"] == "verified", out2
        assert out2["microphone_status"] == "ok"
        assert json.loads(hw.read_text(encoding="utf-8"))["overall"] == "ok"
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] in seen

        # Part B: broken 2nd mic that NEVER promotes a segment must eventually fail at limit.
        fx_brk, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r4-r2-f1-seg-brk")
        _add_usb_root_hub(fx_brk, audio_devices=("1-1", "1-2"))
        fx_brk.add_usb_mic(card=2)
        hw_brk = fx_brk.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_brk, expected_count=2)
        _seed_mic_verify_baseline(fx_brk, usb_audio_count=2, workspaces={})
        seen_brk: list[list[str]] = []
        fx_brk.cmd_handler = lambda c: (
            seen_brk.append(c) or subprocess.CompletedProcess(c, 0, "", "")
        )

        # Defer bounded (2 ticks), then fail on tick 3 and stop timer.
        t1 = verify_microphone(fx_brk.build_env(), hardware_check_path=hw_brk)
        t2 = verify_microphone(fx_brk.build_env(), hardware_check_path=hw_brk)
        assert t1["action"] == "verified_partial", t1
        assert t2["action"] == "verified_partial", t2
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] not in seen_brk
        t3 = verify_microphone(fx_brk.build_env(), hardware_check_path=hw_brk)
        assert t3["action"] == "verified", t3
        assert t3["microphone_status"] == "fail"
        assert self._mic_check(hw_brk)["status"] == "fail"
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] in seen_brk

    def test_f1_second_mic_alsa_still_registering_defers_then_ok_and_broken_fails_at_limit(
        self, tmp_path: Path
    ) -> None:
        """Finding 1 (ALSA): 2nd USB audio without ALSA yet defers -> ok; driver defect fails."""
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        # Part A: 2nd mic on USB, ALSA card arrives after tick 1 -> tick 2 verifies ok.
        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r4-r2-f1-alsa-ok")
        _add_usb_root_hub(fx, audio_devices=("1-1", "1-2"))
        hw = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw, expected_count=2)
        _seed_mic_verify_baseline(fx, usb_audio_count=2, workspaces={})
        seen: list[list[str]] = []
        fx.cmd_handler = lambda c: seen.append(c) or subprocess.CompletedProcess(c, 0, "", "")

        out1 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert out1["action"] == "verified_partial", out1
        assert self._mic_check(hw)["status"] == "warn"
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] not in seen

        # ALSA card #2 registers and promotes a sine segment -> tick 2 verifies ok.
        fx.add_usb_mic(card=2)
        fx.set_recorder_status("0869-0389-TEST0002", state="recording", segments_promoted=1)
        fx.write_segment("0869-0389-TEST0002", kind="sine")
        out2 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert out2["action"] == "verified", out2
        assert out2["microphone_status"] == "ok"
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] in seen

        # Part B: 2nd USB audio device NEVER gets an ALSA card -> fails after grace limit.
        fx_drv, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r4-r2-f1-alsa-brk")
        _add_usb_root_hub(fx_drv, audio_devices=("1-1", "1-2"))
        hw_drv = fx_drv.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_drv, expected_count=2)
        _seed_mic_verify_baseline(fx_drv, usb_audio_count=2, workspaces={})
        seen_drv: list[list[str]] = []
        fx_drv.cmd_handler = lambda c: (
            seen_drv.append(c) or subprocess.CompletedProcess(c, 0, "", "")
        )

        assert verify_microphone(fx_drv.build_env(), hardware_check_path=hw_drv)["action"] == (
            "verified_partial"
        )
        assert verify_microphone(fx_drv.build_env(), hardware_check_path=hw_drv)["action"] == (
            "verified_partial"
        )
        t3 = verify_microphone(fx_drv.build_env(), hardware_check_path=hw_drv)
        assert t3["action"] == "verified", t3
        assert t3["microphone_status"] == "fail"
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] in seen_drv

    def test_f2_unplugging_good_mic_of_two_rechecks_remaining_bad_mic_back_to_fail(
        self, tmp_path: Path
    ) -> None:
        """Finding 2: A stuck + B good -> unplug B resets found_count=0 -> next tick fails A."""
        import shutil
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r4-r2-f2-bad-stays")
        _add_usb_root_hub(fx, audio_devices=("1-1", "1-2"))
        # Make mic A (DEFAULT_TEST_INSTANCE_ID on card1) stuck; add healthy mic B on card2.
        for seg in fx.recorder_data_dir.rglob("*.flac"):
            seg.unlink()
        fx.write_segment(DEFAULT_TEST_INSTANCE_ID, kind="constant")
        fx.add_usb_mic(card=2)
        fx.set_recorder_status("0869-0389-TEST0002", state="recording", segments_promoted=1)
        fx.write_segment("0869-0389-TEST0002", kind="sine")
        hw = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw, expected_count=2)
        _seed_mic_verify_baseline(fx, usb_audio_count=2, workspaces={})

        seen: list[list[str]] = []
        fx.cmd_handler = lambda c: seen.append(c) or subprocess.CompletedProcess(c, 0, "", "")

        # Initial verification catches mic A's stuck signal -> fail with usb_audio_count=2.
        first = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert first["action"] == "verified", first
        assert first["microphone_status"] == "fail"
        mic0 = self._mic_check(hw)
        assert isinstance(mic0["details"], dict)
        assert mic0["details"].get("usb_audio_count") == 2

        # Operator unplugs GOOD mic B (2 -> 1), leaving BAD mic A connected!
        seen.clear()
        shutil.rmtree(fx.sys_root / "bus" / "usb" / "devices")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        shutil.rmtree(fx.proc_root / "asound" / "card2")
        shutil.rmtree(fx.recorder_run_dir / "0869-0389-TEST0002")
        shutil.rmtree(fx.recorder_data_dir / "0869-0389-TEST0002")

        # Run 1 (udev remove): resets to missing with found_count=0 and writes baseline (usb=1).
        r1 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert r1["action"] == "reset_to_missing", r1
        mic1 = self._mic_check(hw)
        assert isinstance(mic1["details"], dict)
        assert mic1["details"].get("found_count") == 0

        # Remaining mic A promotes its next stuck segment -> Run 2 restores fail and stops timer!
        fx.write_segment(
            DEFAULT_TEST_INSTANCE_ID,
            kind="constant",
            filename="20261229T121800Z_11223344_00000002.flac",
            mtime=float(fx.btime + 1080),
        )
        r2 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert r2["action"] == "verified", r2
        assert r2["microphone_status"] == "fail"
        assert self._mic_check(hw)["status"] == "fail"
        assert json.loads(hw.read_text(encoding="utf-8"))["overall"] == "fail"
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] in seen

        # Control: if instead BAD mic A was unplugged leaving GOOD mic B -> Run 2 verifies partial.
        fx2, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r4-r2-f2-good-stays")
        _add_usb_root_hub(fx2, audio_devices=("1-1", "1-2"))
        fx2.add_usb_mic(card=2)
        fx2.set_recorder_status("0869-0389-TEST0002", state="recording", segments_promoted=1)
        fx2.write_segment("0869-0389-TEST0002", kind="constant")
        hw2 = fx2.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw2, expected_count=2)
        _seed_mic_verify_baseline(fx2, usb_audio_count=2, workspaces={})
        fx2.cmd_handler = lambda c: subprocess.CompletedProcess(c, 0, "", "")
        assert verify_microphone(fx2.build_env(), hardware_check_path=hw2)["microphone_status"] == (
            "fail"
        )
        # Unplug bad mic on card2/1-2, leaving healthy DEFAULT_TEST_INSTANCE_ID on card1/1-1.
        shutil.rmtree(fx2.sys_root / "bus" / "usb" / "devices")
        _add_usb_root_hub(fx2, audio_devices=("1-1",))
        shutil.rmtree(fx2.proc_root / "asound" / "card2")
        shutil.rmtree(fx2.recorder_run_dir / "0869-0389-TEST0002")
        shutil.rmtree(fx2.recorder_data_dir / "0869-0389-TEST0002")
        assert verify_microphone(fx2.build_env(), hardware_check_path=hw2)["action"] == (
            "reset_to_missing"
        )
        fx2.write_segment(
            DEFAULT_TEST_INSTANCE_ID,
            kind="sine",
            filename="20261229T121900Z_11223344_00000002.flac",
            mtime=float(fx2.btime + 1140),
        )
        r_good = verify_microphone(fx2.build_env(), hardware_check_path=hw2)
        assert r_good["action"] == "verified_partial", r_good
        mic_good = self._mic_check(hw2)
        assert isinstance(mic_good["details"], dict)
        assert mic_good["details"].get("found_count") == 1


# ── Round 5 Review Findings 1 & 2 (decisions.md) ────────────────────────────


def _seed_mic_verify_baseline(
    fx: BoardFixture,
    *,
    usb_audio_count: int,
    workspaces: dict[str, dict[str, object] | None] | None = None,
) -> Path:
    """Seed /run/silvasonic-hardware/mic-verify.json as left by a prior arrival tick."""
    path = fx.run_dir / "mic-verify.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "schema_version": 1,
        "usb_audio_count": usb_audio_count,
        "workspaces": workspaces if workspaces is not None else {},
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


class TestRound5ReviewFindings:
    """Reproduce Round 5 Findings 1-2 (segment baseline after replug, lock_busy timer start)."""

    @staticmethod
    def _mic_check(hw_path: Path) -> dict[str, object]:
        doc = json.loads(hw_path.read_text(encoding="utf-8"))
        return next(c for c in doc["checks"] if c["name"] == "microphone")

    @staticmethod
    def _unplug_usb_device(fx: BoardFixture, dev: str = "1-1") -> None:
        for p in (fx.sys_root / "bus" / "usb" / "devices").glob(f"{dev}*"):
            shutil.rmtree(p)

    @pytest.mark.parametrize(
        ("before_kind", "after_kind", "want_status"),
        [("constant", "sine", "ok"), ("sine", "constant", "fail")],
    )
    def test_f1_replug_both_directions_judged_only_on_segment_after_replug(
        self, tmp_path: Path, before_kind: str, after_kind: str, want_status: str
    ) -> None:
        """Finding 1 scenarios A & B: replugged mic ignores pre-unplug segment, proves new one."""
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / f"r5-f1-{before_kind}-{after_kind}")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        for seg in fx.recorder_data_dir.rglob("*.flac"):
            seg.unlink()
        fx.write_segment(kind=before_kind, mtime=float(fx.btime + 60))
        hw = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw, expected_count=1)
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})

        seen: list[list[str]] = []
        fx.cmd_handler = lambda c: seen.append(c) or subprocess.CompletedProcess(c, 0, "", "")

        # Initial verification produces before_kind verdict (fail or ok).
        o0 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert o0["action"] == "verified", o0
        assert self._mic_check(hw)["status"] == ("fail" if before_kind == "constant" else "ok")

        # Unplug -> Recorder enters standby keeping cumulative segments_promoted.
        self._unplug_usb_device(fx, "1-1")
        card = next((fx.proc_root / "asound").glob("card[0-9]*"))
        saved_card = tmp_path / f"card-{before_kind}"
        shutil.move(str(card), str(saved_card))
        fx.set_recorder_status(DEFAULT_TEST_INSTANCE_ID, state="standby", segments_promoted=5)

        o1 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert o1["action"] == "reset_to_missing", o1
        assert self._mic_check(hw)["status"] == "warn"
        baseline_path = fx.run_dir / "mic-verify.json"
        assert baseline_path.is_file()

        # Still unplugged: cheap waiting, baseline not rewritten.
        b_mtime_unplug = baseline_path.stat().st_mtime_ns
        o1b = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert o1b["action"] == "waiting", o1b
        assert baseline_path.stat().st_mtime_ns == b_mtime_unplug

        # Replug: recording resumes with cumulative counter, NO new segment yet!
        shutil.move(str(saved_card), str(card))
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        fx.set_recorder_status(DEFAULT_TEST_INSTANCE_ID, state="recording", segments_promoted=5)
        seen.clear()

        def _forbid_decode(_seg: Path) -> dict[str, object]:
            raise AssertionError("must not decode pre-unplug segment after replug")

        # Tick 1 after replug: USB count changed (0 -> 1), writes new baseline, judges nothing.
        env_replug1 = fx.build_env()
        env_replug1.signal_analyzer = _forbid_decode
        o2a = verify_microphone(env_replug1, hardware_check_path=hw)
        assert o2a["action"] == "waiting", o2a
        assert self._mic_check(hw)["status"] == "warn"
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] not in seen

        # Tick 2 still with ONLY old segment: cheap waiting, no decode, no deferral used.
        b_bytes_replug = baseline_path.read_bytes()
        b_mtime_replug = baseline_path.stat().st_mtime_ns
        env_replug2 = fx.build_env()
        env_replug2.signal_analyzer = _forbid_decode
        o2b = verify_microphone(env_replug2, hardware_check_path=hw)
        assert o2b["action"] == "waiting", o2b
        assert baseline_path.read_bytes() == b_bytes_replug
        assert baseline_path.stat().st_mtime_ns == b_mtime_replug
        mic_mid = self._mic_check(hw)
        assert isinstance(mic_mid["details"], dict)
        assert mic_mid["details"].get("pending_arrival_attempts") is None

        # First new segment of replugged mic arrives -> verified strictly on new audio!
        fx.write_segment(
            kind=after_kind,
            filename="20261229T120950Z_11223344_00000002.flac",
            mtime=float(fx.btime + 600),
        )
        fx.set_recorder_status(DEFAULT_TEST_INSTANCE_ID, state="recording", segments_promoted=6)
        o3 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert o3["action"] == "verified", o3
        assert self._mic_check(hw)["status"] == want_status
        assert ["systemctl", "stop", "silvasonic-hardware-mic-verify.timer"] in seen

    def test_f1_second_of_two_mics_replaced_while_first_keeps_recording(
        self, tmp_path: Path
    ) -> None:
        """Finding 1 (2-mic): mic #2 replaced while mic #1 keeps recording ignores old mic #2."""
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r5-f1-two-mics")
        _add_usb_root_hub(fx, audio_devices=("1-1", "1-2"))
        for seg in fx.recorder_data_dir.rglob("*.flac"):
            seg.unlink()
        fx.write_segment(
            DEFAULT_TEST_INSTANCE_ID,
            kind="sine",
            filename="20261229T120000Z_11223344_00000001.flac",
            mtime=float(fx.btime + 60),
        )
        fx.add_usb_mic(card=2)
        fx.set_recorder_status("0869-0389-TEST0002", state="recording", segments_promoted=3)
        fx.write_segment(
            "0869-0389-TEST0002",
            kind="sine",
            filename="20261229T120000Z_22334455_00000001.flac",
            mtime=float(fx.btime + 60),
        )
        hw = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw, expected_count=2)
        _seed_mic_verify_baseline(fx, usb_audio_count=2, workspaces={})
        seen: list[list[str]] = []
        fx.cmd_handler = lambda c: seen.append(c) or subprocess.CompletedProcess(c, 0, "", "")

        assert verify_microphone(fx.build_env(), hardware_check_path=hw)["microphone_status"] == (
            "ok"
        )

        # Unplug mic #2 (2 -> 1); mic #1 keeps recording and promotes newer segments.
        self._unplug_usb_device(fx, "1-2")
        saved_card2 = tmp_path / "card2"
        shutil.move(str(fx.proc_root / "asound" / "card2"), str(saved_card2))
        fx.set_recorder_status("0869-0389-TEST0002", state="standby", segments_promoted=3)
        assert verify_microphone(fx.build_env(), hardware_check_path=hw)["action"] == (
            "reset_to_missing"
        )

        # Mic #1 continues recording while mic #2 is away.
        fx.write_segment(
            DEFAULT_TEST_INSTANCE_ID,
            kind="sine",
            filename="20261229T120100Z_11223344_00000002.flac",
            mtime=float(fx.btime + 120),
        )
        fx.set_recorder_status(DEFAULT_TEST_INSTANCE_ID, state="recording", segments_promoted=4)

        # Replug broken replacement mic #2 (same workspace); mic #2 has NOT promoted yet.
        shutil.move(str(saved_card2), str(fx.proc_root / "asound" / "card2"))
        _add_usb_root_hub(fx, audio_devices=("1-1", "1-2"))
        fx.set_recorder_status("0869-0389-TEST0002", state="recording", segments_promoted=3)

        # Tick 1 after replug: USB count changed (1 -> 2), sets baseline, judges nothing.
        assert verify_microphone(fx.build_env(), hardware_check_path=hw)["action"] == "waiting"

        # Mic #1 promotes yet another segment, but mic #2 still only has its pre-unplug file!
        fx.write_segment(
            DEFAULT_TEST_INSTANCE_ID,
            kind="sine",
            filename="20261229T120200Z_11223344_00000003.flac",
            mtime=float(fx.btime + 180),
        )
        fx.set_recorder_status(DEFAULT_TEST_INSTANCE_ID, state="recording", segments_promoted=5)
        o_wait = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert o_wait["action"] == "waiting", o_wait
        assert self._mic_check(hw)["status"] == "warn"

        # Now replacement mic #2 promotes its first new (stuck) segment -> caught as fail!
        fx.write_segment(
            "0869-0389-TEST0002",
            kind="constant",
            filename="20261229T120210Z_22334455_00000002.flac",
            mtime=float(fx.btime + 190),
        )
        fx.set_recorder_status("0869-0389-TEST0002", state="recording", segments_promoted=4)
        o_fail = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert o_fail["action"] == "verified", o_fail
        assert o_fail["microphone_status"] == "fail"
        assert self._mic_check(hw)["status"] == "fail"

    def test_f1_reboot_between_unplug_and_replug_sets_baseline_before_judging(
        self, tmp_path: Path
    ) -> None:
        """Finding 1 (reboot): /run baseline is gone after reboot; first tick baselines only."""
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r5-f1-reboot")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        for seg in fx.recorder_data_dir.rglob("*.flac"):
            seg.unlink()
        fx.write_segment(kind="sine", mtime=float(fx.btime + 60))
        hw = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw, expected_count=1)
        fx.cmd_handler = lambda c: subprocess.CompletedProcess(c, 0, "", "")

        # Simulate reboot: /run/silvasonic-hardware/mic-verify.json does NOT exist.
        assert not (fx.run_dir / "mic-verify.json").exists()

        # First tick after boot writes baseline (usb_audio_count=1, old sine seg) and waits.
        o1 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert o1["action"] == "waiting", o1
        assert (fx.run_dir / "mic-verify.json").is_file()
        assert self._mic_check(hw)["status"] == "warn"

        # New (constant) segment recorded after baseline -> next tick proves fail!
        fx.write_segment(
            kind="constant",
            filename="20261229T121000Z_11223344_00000002.flac",
            mtime=float(fx.btime + 600),
        )
        o2 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert o2["action"] == "verified", o2
        assert o2["microphone_status"] == "fail"

    def test_f1_malformed_and_symlink_baseline_handled_safely(self, tmp_path: Path) -> None:
        """Finding 1: malformed baseline -> rewritten & waits; symlink baseline -> refused."""
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        # Part A: malformed JSON treated as "none" -> rewrites valid baseline and waits.
        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r5-f1-malformed")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        for seg in fx.recorder_data_dir.rglob("*.flac"):
            seg.unlink()
        fx.write_segment(kind="sine", mtime=float(fx.btime + 60))
        hw = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw, expected_count=1)
        fx.cmd_handler = lambda c: subprocess.CompletedProcess(c, 0, "", "")

        bpath = fx.run_dir / "mic-verify.json"
        bpath.parent.mkdir(parents=True, exist_ok=True)
        bpath.write_text("{not valid json", encoding="utf-8")
        o1 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert o1["action"] == "waiting", o1
        parsed = json.loads(bpath.read_text(encoding="utf-8"))
        assert parsed["usb_audio_count"] == 1

        fx.write_segment(
            kind="constant",
            filename="20261229T121100Z_11223344_00000002.flac",
            mtime=float(fx.btime + 660),
        )
        o2 = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert o2["action"] == "verified", o2
        assert o2["microphone_status"] == "fail"

        # Part B: symlink at mic-verify.json is refused on read and never overwritten/followed.
        fx2, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r5-f1-symlink")
        _add_usb_root_hub(fx2, audio_devices=("1-1",))
        hw2 = fx2.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw2, expected_count=1)
        fx2.cmd_handler = lambda c: subprocess.CompletedProcess(c, 0, "", "")

        target = tmp_path / "outside.json"
        target.write_text("do not touch", encoding="utf-8")
        bpath2 = fx2.run_dir / "mic-verify.json"
        bpath2.parent.mkdir(parents=True, exist_ok=True)
        bpath2.symlink_to(target)
        o_sym = verify_microphone(fx2.build_env(), hardware_check_path=hw2)
        assert o_sym["action"] == "waiting", o_sym
        assert target.read_text(encoding="utf-8") == "do not touch"
        assert self._mic_check(hw2)["status"] == "warn"

    def test_f1_manual_bench_right_after_replug_defers_instead_of_stale_verdict(
        self, tmp_path: Path
    ) -> None:
        """Finding 1 (manual bench): bench after replug defers (neither ok nor fail)."""
        import subprocess

        from silvasonic_hardware.bench import HardwareExpected, run_bench, verify_microphone

        fx, fan_rpm_path = _make_pi5_4gb_sd_with_fan(tmp_path / "r5-f1-manual-bench")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        for seg in fx.recorder_data_dir.rglob("*.flac"):
            seg.unlink()
        fx.write_segment(kind="sine", mtime=float(fx.btime + 60))
        hw = fx.data_dir / "update" / "hardware-check.json"
        exp = HardwareExpected(
            ram_gib_min=4,
            fan=True,
            medium="sd",
            network=("ethernet",),
            power="supply",
            microphone_profile="ultramic_384_evo",
            microphones_expected=1,
        )

        # First boot (no baseline, no prior hardware-check.json) -> ok as before.
        first_doc = run_bench(fx.build_env(), exp, output_path=hw)
        assert first_doc["overall"] == "ok", first_doc

        # Unplug -> reset_to_missing writes baseline (usb_audio_count=0, old sine seg).
        self._unplug_usb_device(fx, "1-1")
        card = next((fx.proc_root / "asound").glob("card[0-9]*"))
        saved_card = tmp_path / "card-manual"
        shutil.move(str(card), str(saved_card))
        fx.set_recorder_status(DEFAULT_TEST_INSTANCE_ID, state="standby", segments_promoted=5)
        env_unplug = fx.build_env()
        env_unplug.cmd_runner = lambda c: subprocess.CompletedProcess(c, 0, "", "")
        assert verify_microphone(env_unplug, hardware_check_path=hw)["action"] == "reset_to_missing"

        # Replug broken mic (no new segment yet), then run manual bench immediately!
        shutil.move(str(saved_card), str(card))
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        fx.set_recorder_status(DEFAULT_TEST_INSTANCE_ID, state="recording", segments_promoted=5)
        fan_rpm_path.write_text("1100\n", encoding="utf-8")
        bench_doc = run_bench(fx.build_env(), exp, output_path=hw)
        mic_after_bench = next(c for c in bench_doc["checks"] if c["name"] == "microphone")
        assert mic_after_bench["status"] == "warn", mic_after_bench
        assert mic_after_bench["details"]["code"] == "microphone_missing"
        assert mic_after_bench["details"].get("deferred_late_arrival") is True
        assert bench_doc["overall"] == "warn"

        # Once the replugged mic promotes its new (stuck) segment -> later proof catches fail!
        fx.write_segment(
            kind="constant",
            filename="20261229T121200Z_11223344_00000002.flac",
            mtime=float(fx.btime + 720),
        )
        fx.set_recorder_status(DEFAULT_TEST_INSTANCE_ID, state="recording", segments_promoted=6)
        env_final = fx.build_env()
        env_final.cmd_runner = lambda c: subprocess.CompletedProcess(c, 0, "", "")
        final = verify_microphone(env_final, hardware_check_path=hw)
        assert final["action"] == "verified", final
        assert final["microphone_status"] == "fail"

    def test_f2_unplug_while_manual_bench_holds_lock_starts_timer(self, tmp_path: Path) -> None:
        """Finding 2: unplug during locked manual bench starts timer before returning lock_busy."""
        import subprocess

        from silvasonic_hardware.bench import _acquire_hardware_check_lock, verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r5-f2-lock-busy")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        hw = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw, expected_count=1)
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})
        seen: list[list[str]] = []
        fx.cmd_handler = lambda c: seen.append(c) or subprocess.CompletedProcess(c, 0, "", "")

        verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert self._mic_check(hw)["status"] == "ok"

        seen.clear()
        self._unplug_usb_device(fx, "1-1")
        with _acquire_hardware_check_lock(hw, blocking=True):
            outcome = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert outcome["action"] == "lock_busy", outcome
        assert any(
            cmd[:2] == ["systemctl", "start"]
            and "--no-block" in cmd
            and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in seen
        ), seen


# ── Post-Round-5 Review 1 Findings 1, 2, 3 ──────────────────────────────────


class TestPostRound5Review1Findings:
    """Reproduce Review 1 Findings 1-3 (O(1) segment scan, dead mic bench, bounded lock wait)."""

    def test_f1_segment_scan_uses_constant_memory_and_skips_walk_when_idle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 1: O(1) memory across 5,000 segments and zero walk when idle with 1 of 2."""
        import os
        import subprocess
        import tracemalloc

        from silvasonic_hardware.bench import (
            _capture_mic_verify_baseline,
            _find_promoted_segments_since_boot,
            _workspace_has_segment_after_baseline,
            verify_microphone,
        )

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r5-f1-oom")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        raw_day = fx.recorder_data_dir / DEFAULT_TEST_INSTANCE_ID / "data" / "raw" / "2026-12-29"
        raw_day.mkdir(parents=True, exist_ok=True)
        for seg in fx.recorder_data_dir.rglob("*.flac"):
            seg.unlink()
        base_t = float(fx.btime + 60)
        for i in range(5000):
            p = raw_day / f"20261229T120000Z_11223344_{i:08d}.flac"
            p.write_bytes(b"f")
            os.utime(p, (base_t + i * 0.01, base_t + i * 0.01))

        env = fx.build_env()
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            bl = _capture_mic_verify_baseline(env, usb_audio_count=1)
            _, peak_capture = tracemalloc.get_traced_memory()

            tracemalloc.reset_peak()
            has_new = _workspace_has_segment_after_baseline(
                env, DEFAULT_TEST_INSTANCE_ID, baseline=bl, btime=fx.btime
            )
            _, peak_ready = tracemalloc.get_traced_memory()

            tracemalloc.reset_peak()
            found = _find_promoted_segments_since_boot(env)
            _, peak_find = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert has_new is False
        assert len(found) == 1
        # Streaming os.scandir holds O(1) entries (< 1 MiB) instead of ~10+ MiB for 5,000 Paths.
        limit_bytes = 1 * 1024 * 1024
        assert peak_capture < limit_bytes, f"capture peak={peak_capture} bytes"
        assert peak_ready < limit_bytes, f"ready peak={peak_ready} bytes"
        assert peak_find < limit_bytes, f"find peak={peak_find} bytes"

        # Scenario B: 2 expected, 1 already verified (found_count=1) -> idle tick walks nothing.
        hw = fx.data_dir / "update" / "hardware-check.json"
        doc = _seed_missing_hardware_check(hw, expected_count=2)
        raw_checks = doc["checks"]
        assert isinstance(raw_checks, list)
        for item in raw_checks:
            if isinstance(item, dict) and item.get("name") == "microphone":
                item["details"]["found_count"] = 1
                item["details"]["missing_count"] = 1
                item["details"]["usb_audio_count"] = 1
        hw.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})
        fx.cmd_handler = lambda c: subprocess.CompletedProcess(c, 0, "", "")

        orig_scandir = os.scandir
        orig_rglob = Path.rglob
        rec_root_str = str(fx.recorder_data_dir)
        walk_hits = 0

        def _forbid_scandir(path: str | bytes | os.PathLike[str] = ".") -> object:
            nonlocal walk_hits
            if rec_root_str in str(path):
                walk_hits += 1
            return orig_scandir(path)

        def _forbid_rglob(self_p: Path, pattern: str) -> object:
            nonlocal walk_hits
            if rec_root_str in str(self_p):
                walk_hits += 1
            return orig_rglob(self_p, pattern)

        monkeypatch.setattr(os, "scandir", _forbid_scandir)
        monkeypatch.setattr(Path, "rglob", _forbid_rglob)
        out = verify_microphone(fx.build_env(), hardware_check_path=hw)
        assert out["action"] == "waiting", out
        assert walk_hits == 0, f"idle verify_microphone walked recorder_data_dir {walk_hits} times"

    def test_f1_reset_to_missing_starts_timer_before_capturing_baseline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 1: timer must be started BEFORE baseline capture so an OOM/error keeps timer."""
        import subprocess

        from silvasonic_hardware import bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r5-f1-timer-order")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        hw = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw, expected_count=1)
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})
        seen: list[list[str]] = []
        fx.cmd_handler = lambda c: seen.append(c) or subprocess.CompletedProcess(c, 0, "", "")

        assert bench.verify_microphone(fx.build_env(), hardware_check_path=hw)["action"] == (
            "verified"
        )
        seen.clear()
        for p in (fx.sys_root / "bus" / "usb" / "devices").glob("1-1*"):
            shutil.rmtree(p)

        def _boom(*_args: object, **_kwargs: object) -> object:
            raise RuntimeError("simulated baseline capture failure")

        monkeypatch.setattr(bench, "_capture_mic_verify_baseline", _boom)
        with pytest.raises(RuntimeError, match="simulated baseline capture failure"):
            bench.verify_microphone(fx.build_env(), hardware_check_path=hw)

        assert any(
            cmd[:2] == ["systemctl", "start"]
            and "--no-block" in cmd
            and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in seen
        ), f"timer was not started before baseline capture: {seen}"

    @pytest.mark.parametrize(
        ("prior_missing", "rec_state"),
        [(False, "failed"), (True, "failed"), (True, "recording")],
    )
    def test_f2_manual_bench_present_dead_mic_fails_instead_of_endless_warn(
        self, tmp_path: Path, prior_missing: bool, rec_state: str
    ) -> None:
        """Finding 2: manual bench on a present dead mic with usb=1 baseline must fail, not warn."""
        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, fan_rpm_path = _make_pi5_4gb_sd_with_fan(
            tmp_path / f"post-r5-f2-{prior_missing}-{rec_state}"
        )
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        for seg in fx.recorder_data_dir.rglob("*.flac"):
            seg.unlink()
        fx.set_recorder_status(DEFAULT_TEST_INSTANCE_ID, state=rec_state, segments_promoted=0)
        hw = fx.data_dir / "update" / "hardware-check.json"
        if prior_missing:
            _seed_missing_hardware_check(hw, expected_count=1)
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})

        exp = HardwareExpected(
            ram_gib_min=4,
            fan=True,
            medium="sd",
            network=("ethernet",),
            power="supply",
            microphone_profile="ultramic_384_evo",
            microphones_expected=1,
        )

        statuses: list[str] = []
        for _ in range(3):
            fan_rpm_path.write_text("1100\n", encoding="utf-8")
            doc = run_bench(fx.build_env(), exp, output_path=hw)
            mic = next(c for c in doc["checks"] if c["name"] == "microphone")
            statuses.append(str(mic["status"]))
        assert "fail" in statuses, f"expected fail for dead mic, got {statuses}"
        if rec_state == "failed" or not prior_missing:
            assert statuses[0] == "fail", statuses

    def test_f3_run_bench_bounds_writer_lock_wait_with_injected_clock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 3: run_bench must bound waiting for hardware-check.json lock (< 30 s)."""
        import fcntl

        from silvasonic_hardware.bench import (
            HardwareExpected,
            _acquire_hardware_check_lock,
            _HardwareCheckLockBusyError,
            run_bench,
        )

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "post-r5-f3-lock-wait")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        hw = fx.data_dir / "update" / "hardware-check.json"
        exp = HardwareExpected(
            ram_gib_min=4,
            fan=True,
            medium="sd",
            network=("ethernet",),
            power="supply",
            microphone_profile="ultramic_384_evo",
            microphones_expected=1,
        )

        orig_flock = fcntl.flock

        def _guarded_flock(fd: int, operation: int) -> None:
            if (operation & fcntl.LOCK_EX) and not (operation & fcntl.LOCK_NB):
                raise AssertionError("run_bench used unbounded blocking flock")
            orig_flock(fd, operation)

        t0 = fx.clock.monotonic()
        with _acquire_hardware_check_lock(hw, blocking=True):
            monkeypatch.setattr(fcntl, "flock", _guarded_flock)
            with pytest.raises(_HardwareCheckLockBusyError):
                run_bench(fx.build_env(), exp, output_path=hw)
        elapsed = fx.clock.monotonic() - t0
        assert 0.0 < elapsed < 30.0, f"expected bounded lock wait < 30 s, waited {elapsed} s"


class TestVerifyMicrophoneInterruptionAndRemoval:
    """Interrupted or superseded verify_microphone runs never write stale results."""

    def test_verify_microphone_interrupted_during_decode_writes_nothing(
        self, tmp_path: Path
    ) -> None:
        """SIGTERM delivered while decoding leaves hardware-check.json and timer untouched."""
        import os
        import signal
        import subprocess

        from silvasonic_hardware.bench import (
            MIC_VERIFY_BASELINE_FILENAME,
            verify_microphone,
        )

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "sigterm-clean-decode")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_path)
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})
        before_bytes = hw_path.read_bytes()

        cmds_seen: list[list[str]] = []
        fx.cmd_handler = lambda cmd: (
            cmds_seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
        )
        env = fx.build_env()

        def _interrupted_analyzer(_seg: Path) -> dict[str, object]:
            os.kill(os.getpid(), signal.SIGTERM)
            return {
                "sample_rate": 384000,
                "channels": 1,
                "samples": 384000,
                "peak": 0.2,
                "rms": 0.05,
                "clip_ratio": 0.0,
            }

        env.signal_analyzer = _interrupted_analyzer
        outcome = verify_microphone(env, hardware_check_path=hw_path, install_signal_handlers=True)
        assert outcome["action"] == "interrupted", outcome
        assert hw_path.read_bytes() == before_bytes
        assert (fx.run_dir / MIC_VERIFY_BASELINE_FILENAME).is_file()
        assert not any(
            cmd[:2] == ["systemctl", "stop"] and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in cmds_seen
        ), cmds_seen

    def test_verify_microphone_does_not_resurrect_unlinked_hardware_check(
        self, tmp_path: Path
    ) -> None:
        """If hardware-check.json disappears while decoding, verify_microphone writes nothing."""
        import subprocess

        from silvasonic_hardware.bench import verify_microphone

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "unlinked-mid-decode")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_path)
        _seed_mic_verify_baseline(fx, usb_audio_count=1, workspaces={})

        cmds_seen: list[list[str]] = []
        fx.cmd_handler = lambda cmd: (
            cmds_seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
        )
        env = fx.build_env()

        def _unlink_during_decode(_seg: Path) -> dict[str, object]:
            hw_path.unlink()
            return {
                "sample_rate": 384000,
                "channels": 1,
                "samples": 384000,
                "peak": 0.2,
                "rms": 0.05,
                "clip_ratio": 0.0,
            }

        env.signal_analyzer = _unlink_during_decode
        outcome = verify_microphone(env, hardware_check_path=hw_path)
        assert outcome["action"] == "no_hardware_check", outcome
        assert not hw_path.exists()
        assert not any(
            cmd[:2] == ["systemctl", "stop"] and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in cmds_seen
        ), cmds_seen

    @pytest.mark.parametrize("mode", ["from_ok", "from_partial"])
    def test_reset_to_missing_does_not_resurrect_unlinked_hardware_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
    ) -> None:
        """Unlinking hardware-check.json during a reset_to_missing branch never resurrects it."""
        import subprocess

        from silvasonic_hardware import bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / f"reset-unlink-{mode}")
        _add_usb_root_hub(fx, audio_devices=())
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        if mode == "from_ok":
            _seed_missing_hardware_check(hw_path, expected_count=1)
            doc = json.loads(hw_path.read_text(encoding="utf-8"))
            doc["overall"] = "ok"
            for item in doc["checks"]:
                if item.get("name") == "microphone":
                    item.update(
                        status="ok",
                        summary="1 capture device(s) verified",
                        remedy=None,
                        details={"expected_count": 1, "usb_audio_count": 1},
                    )
            hw_path.write_text(json.dumps(doc), encoding="utf-8")
        else:
            _seed_missing_hardware_check(hw_path, expected_count=2)
            doc = json.loads(hw_path.read_text(encoding="utf-8"))
            for item in doc["checks"]:
                if item.get("name") == "microphone":
                    item["details"]["found_count"] = 1
                    item["details"]["missing_count"] = 1
                    item["details"]["usb_audio_count"] = 1
            hw_path.write_text(json.dumps(doc), encoding="utf-8")

        cmds_seen: list[list[str]] = []
        fx.cmd_handler = lambda cmd: (
            cmds_seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
        )

        real_probe = bench.probe_usb_audio
        probe_calls = 0

        def _unlink_on_locked_probe(sys_root: Path) -> object:
            nonlocal probe_calls
            probe_calls += 1
            # Second probe runs inside the lock right before writing reset_to_missing.
            if probe_calls == 2:
                hw_path.unlink(missing_ok=True)
            return real_probe(sys_root)

        monkeypatch.setattr(bench, "probe_usb_audio", _unlink_on_locked_probe)
        outcome = bench.verify_microphone(fx.build_env(), hardware_check_path=hw_path)
        assert outcome["action"] == "no_hardware_check", outcome
        assert not hw_path.exists()
        assert not any("start" in cmd for cmd in cmds_seen), cmds_seen


class TestVerifyMicrophoneLockedTimerStop:
    """Stopping the mic-verify timer for a non-missing result requires the writer lock."""

    def test_non_missing_does_not_stop_timer_if_bench_writes_missing_before_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If a bench records microphone_missing before the lock is acquired, keep timer on."""
        import subprocess

        from silvasonic_hardware import bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r2-race-missing")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_path, expected_count=1)
        missing_text = hw_path.read_text(encoding="utf-8")

        ok_doc = json.loads(missing_text)
        ok_doc["overall"] = "ok"
        for item in ok_doc["checks"]:
            if item.get("name") == "microphone":
                item.update(
                    status="ok",
                    summary="1 capture device(s) verified",
                    remedy=None,
                    details={"expected_count": 1, "usb_audio_count": 1},
                )
        hw_path.write_text(json.dumps(ok_doc), encoding="utf-8")

        stop_calls: list[list[str]] = []
        fx.cmd_handler = lambda cmd: (
            (stop_calls.append(cmd) if "systemctl" in cmd else None)
            or subprocess.CompletedProcess(cmd, 0, "", "")
        )

        real_probe = bench.probe_usb_audio

        def _probe_while_bench_writes_missing(sys_root: Path) -> object:
            hw_path.write_text(missing_text, encoding="utf-8")
            return real_probe(sys_root)

        monkeypatch.setattr(bench, "probe_usb_audio", _probe_while_bench_writes_missing)

        outcome = bench.verify_microphone(fx.build_env(), hardware_check_path=hw_path)
        assert outcome["action"] != "not_missing", outcome
        assert not any(
            cmd[:2] == ["systemctl", "stop"] and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in stop_calls
        ), stop_calls

    def test_non_missing_stops_timer_while_holding_writer_lock(self, tmp_path: Path) -> None:
        """Stopping the timer on a non-missing document must hold the writer lock."""
        import fcntl
        import os
        import subprocess

        from silvasonic_hardware.bench import (
            hardware_check_lock_path,
            verify_microphone,
        )

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r2-held-lock")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_path, expected_count=1)
        ok_doc = json.loads(hw_path.read_text(encoding="utf-8"))
        ok_doc["overall"] = "ok"
        for item in ok_doc["checks"]:
            if item.get("name") == "microphone":
                item.update(
                    status="ok",
                    summary="1 capture device(s) verified",
                    remedy=None,
                    details={"expected_count": 1, "usb_audio_count": 1},
                )
        hw_path.write_text(json.dumps(ok_doc), encoding="utf-8")

        lock_held_during_stop: list[bool] = []
        lock_file = hardware_check_lock_path(hw_path)

        def _check_lock_on_stop(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["systemctl", "stop"] and "silvasonic-hardware-mic-verify.timer" in cmd:
                if not lock_file.exists():
                    lock_held_during_stop.append(False)
                else:
                    fd = os.open(lock_file, os.O_RDWR)
                    try:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            lock_held_during_stop.append(True)
                        else:
                            fcntl.flock(fd, fcntl.LOCK_UN)
                            lock_held_during_stop.append(False)
                    finally:
                        os.close(fd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        fx.cmd_handler = _check_lock_on_stop
        outcome = verify_microphone(fx.build_env(), hardware_check_path=hw_path)
        assert outcome["action"] == "not_missing", outcome
        assert lock_held_during_stop == [True], lock_held_during_stop

    def test_non_missing_keeps_timer_running_when_writer_lock_is_busy(self, tmp_path: Path) -> None:
        """When the writer lock is held, a non-missing read leaves the timer running."""
        import subprocess

        from silvasonic_hardware.bench import (
            _acquire_hardware_check_lock,
            verify_microphone,
        )

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r2-lock-busy")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_path, expected_count=1)
        ok_doc = json.loads(hw_path.read_text(encoding="utf-8"))
        ok_doc["overall"] = "ok"
        for item in ok_doc["checks"]:
            if item.get("name") == "microphone":
                item.update(
                    status="ok",
                    summary="1 capture device(s) verified",
                    remedy=None,
                    details={"expected_count": 1, "usb_audio_count": 1},
                )
        hw_path.write_text(json.dumps(ok_doc), encoding="utf-8")

        cmds_seen: list[list[str]] = []
        fx.cmd_handler = lambda cmd: (
            cmds_seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
        )

        with _acquire_hardware_check_lock(hw_path, blocking=True):
            outcome = verify_microphone(fx.build_env(), hardware_check_path=hw_path)

        assert outcome["action"] == "lock_busy", outcome
        assert not any(
            cmd[:2] == ["systemctl", "stop"] and "silvasonic-hardware-mic-verify.timer" in cmd
            for cmd in cmds_seen
        ), cmds_seen

    def test_zero_expected_branch_requires_lock_and_fresh_read(self, tmp_path: Path) -> None:
        """Zero-expected stop also checks the writer lock and re-reads before stopping."""
        import fcntl
        import os
        import subprocess

        from silvasonic_hardware.bench import (
            _acquire_hardware_check_lock,
            hardware_check_lock_path,
            verify_microphone,
        )

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r2-zero-expected")
        _add_usb_root_hub(fx, audio_devices=())
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_path, expected_count=0)

        cmds_seen: list[list[str]] = []
        fx.cmd_handler = lambda cmd: (
            cmds_seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
        )
        with _acquire_hardware_check_lock(hw_path, blocking=True):
            busy = verify_microphone(fx.build_env(), hardware_check_path=hw_path)
        assert busy["action"] == "lock_busy", busy
        assert not any("stop" in cmd for cmd in cmds_seen), cmds_seen

        lock_held: list[bool] = []
        lock_file = hardware_check_lock_path(hw_path)

        def _check_lock(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["systemctl", "stop"] and "silvasonic-hardware-mic-verify.timer" in cmd:
                fd = os.open(lock_file, os.O_RDWR)
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        lock_held.append(True)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                        lock_held.append(False)
                finally:
                    os.close(fd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        fx.cmd_handler = _check_lock
        done = verify_microphone(fx.build_env(), hardware_check_path=hw_path)
        assert done["action"] == "not_missing", done
        assert lock_held == [True], lock_held

    def test_non_missing_returns_lock_error_when_lock_file_unwritable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unwritable lock directory (e.g. read-only /data) returns lock_error, not OSError."""
        import errno
        import os
        import subprocess

        from silvasonic_hardware import bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "r2-readonly-lock")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        hw_path = fx.data_dir / "update" / "hardware-check.json"
        _seed_missing_hardware_check(hw_path, expected_count=1)
        ok_doc = json.loads(hw_path.read_text(encoding="utf-8"))
        ok_doc["overall"] = "ok"
        for item in ok_doc["checks"]:
            if item.get("name") == "microphone":
                item.update(
                    status="ok",
                    summary="1 capture device(s) verified",
                    remedy=None,
                    details={"expected_count": 1, "usb_audio_count": 1},
                )
        hw_path.write_text(json.dumps(ok_doc), encoding="utf-8")

        cmds_seen: list[list[str]] = []
        fx.cmd_handler = lambda cmd: (
            cmds_seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
        )

        # 1. Real unwritable directory when running non-root (mirrors read-only /data).
        if os.geteuid() != 0:
            hw_path.parent.chmod(0o555)
            try:
                outcome_ro = bench.verify_microphone(fx.build_env(), hardware_check_path=hw_path)
            finally:
                hw_path.parent.chmod(0o755)
            assert outcome_ro["action"] == "lock_error", outcome_ro
            assert isinstance(outcome_ro.get("detail"), str) and outcome_ro["detail"]
            assert not any("stop" in cmd for cmd in cmds_seen), cmds_seen

        # 2. Explicit EROFS error (covers root environments too).
        def _erofs_lock(*_args: object, **_kwargs: object) -> object:
            raise OSError(errno.EROFS, "Read-only file system")

        monkeypatch.setattr(bench, "_acquire_hardware_check_lock", _erofs_lock)
        outcome_erofs = bench.verify_microphone(fx.build_env(), hardware_check_path=hw_path)
        assert outcome_erofs["action"] == "lock_error", outcome_erofs
        assert "read-only" in str(outcome_erofs.get("detail", "")).lower()
        assert not any("stop" in cmd for cmd in cmds_seen), cmds_seen


class TestInterruptedBenchMicrophoneCheck:
    """An interrupted hardware bench must never record an undecoded microphone as verified."""

    @pytest.mark.parametrize("sig", [None, "SIGTERM", "SIGHUP"])
    def test_interrupted_run_bench_never_records_undecoded_microphone_as_ok(
        self, tmp_path: Path, sig: str | None
    ) -> None:
        """SIGTERM or SIGHUP before check_microphone must fail the check, never report ok."""
        import os
        import signal

        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / f"bench-int-{sig or 'none'}")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        for seg in fx.recorder_data_dir.rglob("*.flac"):
            seg.unlink()
        fx.write_segment(DEFAULT_TEST_INSTANCE_ID, kind="constant")
        hw_path = fx.data_dir / "update" / "hardware-check.json"

        env = fx.build_env()

        if sig is not None:
            sig_num = getattr(signal, sig)

            def _interrupt_during_load(_dur: float, _stop: object) -> None:
                os.kill(os.getpid(), sig_num)

            env.load_runner = _interrupt_during_load

        exp = HardwareExpected(
            ram_gib_min=4,
            fan=False,
            medium="sd",
            network=(),
            power="supply",
            microphone_profile="ultramic_384_evo",
            microphones_expected=1,
        )
        doc = run_bench(env, exp, output_path=hw_path, install_signal_handlers=True)
        mic = next(c for c in doc["checks"] if c["name"] == "microphone")
        assert mic["status"] == "fail", mic
        assert "verified" not in str(mic.get("summary") or "").lower(), mic
        if sig is None:
            assert len(mic["details"].get("segments", [])) == 1, mic
        else:
            assert "interrupted" in str(mic.get("summary") or "").lower(), mic

    def test_interrupted_partial_microphone_check_never_marks_present_verified(
        self, tmp_path: Path
    ) -> None:
        """With 1 of 2 mics present, interruption fails instead of storing found_count=1."""
        from silvasonic_hardware.bench import HardwareExpected, StopFlag, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "bench-int-partial")
        _add_usb_root_hub(fx, audio_devices=("1-1",))
        env = fx.build_env()
        stop = StopFlag()
        stop.requested = True

        res = check_microphone(
            env,
            collect_inventory(env),
            HardwareExpected(microphones_expected=2, microphone_profile="ultramic_384_evo"),
            stop_flag=stop,
        )
        assert res["status"] == "fail", res
        assert "interrupted" in str(res.get("summary") or "").lower(), res
