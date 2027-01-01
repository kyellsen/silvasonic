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
