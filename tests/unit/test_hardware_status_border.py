"""Border unit tests linking the station hardware status writer and Station API reader."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SLOT_LIB = ROOT / "deploy" / "slot" / "usr" / "local" / "libexec"
if str(SLOT_LIB) not in sys.path:
    sys.path.insert(0, str(SLOT_LIB))

from silvasonic.api.routes.station import read_expected_microphones  # noqa: E402
from silvasonic.core.schemas import microphone_judgement  # noqa: E402

from tests.unit.test_hardware_check import _make_pi5_4gb_sd_with_fan  # noqa: E402
from tests.unit.test_hardware_missing_microphone import (  # noqa: E402
    _add_usb_root_hub,
    _seed_missing_hardware_check,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("expected", [0, 1, 2])
@pytest.mark.parametrize("source", ["hardware_check", "provisioned_mark"])
def test_inventory_writer_to_station_api_expected_microphones(
    tmp_path: Path, expected: int, source: str
) -> None:
    """Station API reads microphones.expected written by silvasonic-hardware inventory."""
    from silvasonic_hardware.inventory import run_inventory

    fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / f"border-{source}-{expected}")
    _add_usb_root_hub(fx)
    update_dir = fx.data_dir / "update"
    update_dir.mkdir(parents=True, exist_ok=True)
    mark_path = update_dir / "provisioned.json"
    hw_path = update_dir / "hardware-check.json"
    mark_path.unlink(missing_ok=True)
    hw_path.unlink(missing_ok=True)

    if source == "hardware_check":
        _seed_missing_hardware_check(hw_path, expected_count=expected)
    else:
        mark_path.write_text(
            json.dumps({"schema_version": 1, "microphones_expected": expected}) + "\n",
            encoding="utf-8",
        )

    env = fx.build_env()
    out_path = env.run_dir / "status.json"
    run_inventory(env, output_path=out_path)

    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["microphones"]["expected"] == expected
    assert written["microphones"]["missing"] == expected

    api_expected = read_expected_microphones(out_path)
    assert api_expected == expected

    judgement = microphone_judgement.judge_missing_microphones(
        microphones=[], expected=api_expected
    )
    assert judgement.missing_count == expected


def test_inventory_writer_to_station_api_unknown_expectation(tmp_path: Path) -> None:
    """Without mark or hardware-check.json, Station API reads unknown (None) expectation."""
    from silvasonic_hardware.inventory import run_inventory

    fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "border-unknown")
    _add_usb_root_hub(fx)
    update_dir = fx.data_dir / "update"
    for name in ("provisioned.json", "hardware-check.json"):
        (update_dir / name).unlink(missing_ok=True)

    env = fx.build_env()
    out_path = env.run_dir / "status.json"
    run_inventory(env, output_path=out_path)

    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["microphones"]["expected"] is None
    assert read_expected_microphones(out_path) is None
