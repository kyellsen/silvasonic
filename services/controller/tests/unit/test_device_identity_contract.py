"""Device identity contract tests binding Controller and Rust udev-identify (ADR-0042, N-3, R2).

Runs every row of ``contracts/recorder-config/examples/device_identity_vectors.json``
through :attr:`DeviceInfo.stable_device_id` and verifies:
- accepted rows match ``expected_instance_id`` verbatim (case preserved) and pass
  ``INSTANCE_ID_PATTERN`` and ``status_dir_name``;
- refused rows with a serial produce a candidate that fails ``INSTANCE_ID_PATTERN``
  and ``status_dir_name`` (the Controller refuses them from stage 2);
- non-USB / incomplete rows lack USB vendor+product identity;
- the vector set covers serial present, serial absent (port-bound), refused serial,
  two identical microphones yielding distinct ids, and a non-USB card.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from silvasonic.controller.device_scanner import DeviceInfo
from silvasonic.core.runtime_status import status_dir_name
from silvasonic.core.schemas.recorder import INSTANCE_ID_PATTERN

REPO_ROOT = Path(__file__).resolve().parents[4]
VECTORS_PATH = (
    REPO_ROOT / "contracts" / "recorder-config" / "examples" / "device_identity_vectors.json"
)


def _load_vectors() -> dict[str, Any]:
    return json.loads(VECTORS_PATH.read_text(encoding="utf-8"))


@pytest.mark.unit
class TestDeviceIdentityContract:
    """Shared USB identity vectors bind Controller ``DeviceInfo`` and Rust ``udev-identify``."""

    def test_every_vector_matches_controller_stable_device_id(self) -> None:
        doc = _load_vectors()
        assert doc["instance_id_pattern"] == INSTANCE_ID_PATTERN
        pattern = re.compile(INSTANCE_ID_PATTERN)

        for case in doc["vectors"]:
            vendor = case["usb_vendor_id"]
            product = case["usb_product_id"]
            serial = case["usb_serial"] or None
            bus_path = case["usb_bus_path"]

            info = DeviceInfo(
                alsa_card_index=0,
                alsa_name="Synthetic",
                alsa_device="hw:0,0",
                usb_vendor_id=vendor,
                usb_product_id=product,
                usb_serial=serial,
                usb_bus_path=bus_path,
            )

            if case["expected_accepted"]:
                assert vendor and product, case["name"]
                got = info.stable_device_id
                assert got == case["expected_instance_id"], case["name"]
                assert pattern.fullmatch(got) is not None, case["name"]
                assert status_dir_name(got) == got, case["name"]
            else:
                assert case["expected_instance_id"] is None, case["name"]
                if vendor and product:
                    # Serial outside pattern: Controller's candidate fails the pattern.
                    got = info.stable_device_id
                    assert pattern.fullmatch(got) is None, case["name"]
                    assert status_dir_name(got) is None, case["name"]
                else:
                    # Non-USB or incomplete USB identity: DeviceScanner skips or marks unknown.
                    assert not (vendor and product), case["name"]
                    assert info.stable_device_id == "alsa-card0", case["name"]

    def test_vector_coverage_includes_all_required_categories(self) -> None:
        vectors = _load_vectors()["vectors"]

        has_serial = any(
            c["expected_accepted"] and bool(c["usb_serial"]) for c in vectors
        )
        has_port_bound = any(
            c["expected_accepted"] and not c["usb_serial"] and bool(c["usb_bus_path"])
            for c in vectors
        )
        has_refused_serial = any(
            not c["expected_accepted"]
            and bool(c["usb_vendor_id"])
            and bool(c["usb_product_id"])
            and bool(c["usb_serial"])
            for c in vectors
        )
        has_non_usb = any(
            not c["expected_accepted"]
            and c["usb_vendor_id"] is None
            and c["usb_product_id"] is None
            for c in vectors
        )

        # Two identical microphones (same VID/PID) must yield distinct accepted ids.
        ids_by_vid_pid: dict[tuple[str, str], set[str]] = {}
        for c in vectors:
            if c["expected_accepted"] and c["usb_vendor_id"] and c["usb_product_id"]:
                key = (c["usb_vendor_id"], c["usb_product_id"])
                ids_by_vid_pid.setdefault(key, set()).add(c["expected_instance_id"])
        has_two_identical_mics = any(len(ids) >= 2 for ids in ids_by_vid_pid.values())

        assert has_serial, "missing accepted vector with USB serial"
        assert has_port_bound, "missing accepted port-bound vector without serial"
        assert has_refused_serial, "missing refused vector with invalid serial"
        assert has_two_identical_mics, "missing two identical microphones with distinct ids"
        assert has_non_usb, "missing non-USB sound card vector"
