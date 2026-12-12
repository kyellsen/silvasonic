"""Device identity contract tests binding Controller and Rust udev-identify (ADR-0042, N-3, R2).

Runs every row of ``contracts/recorder-config/examples/device_identity_vectors.json``
through :class:`DeviceScanner` and :attr:`DeviceInfo.stable_device_id` and verifies:
- accepted rows appear in ``scan.devices`` with ``expected_instance_id`` verbatim
  (exact case preserved) and pass ``INSTANCE_ID_PATTERN`` and ``status_dir_name``;
- refused rows with an invalid serial are refused directly by ``DeviceScanner.scan()``
  (not in ``scan.devices``, not in ``scan.unknown_cards``, recorded in ``scan.refused_cards``,
  logged once per card and state change with the offending character or length overflow,
  and never blocking sibling microphones);
- non-USB / incomplete rows are skipped or marked unknown without appearing in ``scan.devices``;
- the vector set covers serial present, serial absent (port-bound), refused serial,
  two identical microphones yielding distinct ids, and a non-USB card.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.controller.device_scanner import (
    CardUnreadableError,
    DeviceInfo,
    DeviceScanner,
    UsbInfo,
)
from silvasonic.core.runtime_status import status_dir_name
from silvasonic.core.schemas.recorder import INSTANCE_ID_PATTERN
from structlog.testing import capture_logs

REPO_ROOT = Path(__file__).resolve().parents[4]
VECTORS_PATH = (
    REPO_ROOT / "contracts" / "recorder-config" / "examples" / "device_identity_vectors.json"
)


def _load_vectors() -> dict[str, Any]:
    return json.loads(VECTORS_PATH.read_text(encoding="utf-8"))


@pytest.mark.unit
class TestDeviceIdentityContract:
    """Shared USB identity vectors bind Controller ``DeviceScanner`` and Rust ``udev-identify``."""

    def test_every_vector_matches_controller_scanner_and_stable_device_id(
        self, tmp_path: Path
    ) -> None:
        doc = _load_vectors()
        assert doc["instance_id_pattern"] == INSTANCE_ID_PATTERN
        pattern = re.compile(INSTANCE_ID_PATTERN)

        for idx, case in enumerate(doc["vectors"]):
            vendor = case["usb_vendor_id"]
            product = case["usb_product_id"]
            serial = case["usb_serial"] or None
            bus_path = case["usb_bus_path"]
            cards_file = tmp_path / f"cards-{idx}"

            if case["rejection_reason"] == "non_usb_card":
                cards_file.write_text(
                    f" {idx} [PlatformAudio   ]: HDA-Intel - Built-in Audio\n",
                    encoding="utf-8",
                )
                scanner = DeviceScanner(cards_path=cards_file)
                result = scanner.scan()
                assert result.devices == [], case["name"]
                assert result.unknown_cards == [], case["name"]
                assert result.refused_cards == [], case["name"]
                continue

            cards_file.write_text(
                f" {idx} [SyntheticMic    ]: USB-Audio - Synthetic USB Mic\n",
                encoding="utf-8",
            )
            scanner = DeviceScanner(cards_path=cards_file)

            if case["rejection_reason"] == "missing_usb_identity":
                with patch(
                    "silvasonic.controller.device_scanner._get_usb_info_for_card",
                    side_effect=CardUnreadableError(f"card{idx}: missing USB ids"),
                ):
                    result = scanner.scan()
                assert result.devices == [], case["name"]
                assert result.unknown_cards == [idx], case["name"]
                assert result.refused_cards == [], case["name"]
                continue

            usb = UsbInfo(
                vendor_id=vendor,
                product_id=product,
                serial=serial,
                bus_path=bus_path,
            )
            with (
                patch(
                    "silvasonic.controller.device_scanner._get_usb_info_for_card",
                    return_value=usb,
                ),
                capture_logs() as logs,
            ):
                result = scanner.scan()

            if case["expected_accepted"]:
                assert vendor and product, case["name"]
                assert len(result.devices) == 1, case["name"]
                got = result.devices[0].stable_device_id
                assert got == case["expected_instance_id"], case["name"]
                assert pattern.fullmatch(got) is not None, case["name"]
                assert status_dir_name(got) == got, case["name"]
                assert result.unknown_cards == [], case["name"]
                assert result.refused_cards == [], case["name"]
            else:
                assert case["expected_instance_id"] is None, case["name"]
                assert result.devices == [], case["name"]
                assert result.unknown_cards == [], (
                    f"{case['name']}: refused serial must not block other mics as unknown_cards"
                )
                assert result.refused_cards == [idx], case["name"]
                assert idx in result.refused_reasons, case["name"]
                refusal_logs = [e for e in logs if e["event"] == "device_scanner.serial_refused"]
                assert len(refusal_logs) == 1, case["name"]
                assert refusal_logs[0]["log_level"] == "warning", case["name"]
                if case["name"] == "reject_serial_with_colon_and_space":
                    assert refusal_logs[0].get("offending_char") == ":"
                elif case["name"] == "reject_serial_with_path_separator":
                    assert refusal_logs[0].get("offending_char") == "/"
                elif case["name"] == "reject_serial_exceeding_128_char_instance_id_limit":
                    assert refusal_logs[0].get("reason") == "exceeds_max_length"

                # Direct DeviceInfo candidate still fails pattern/status_dir_name.
                info = DeviceInfo(
                    alsa_card_index=idx,
                    alsa_name="Synthetic",
                    alsa_device=f"hw:{idx},0",
                    usb_vendor_id=vendor,
                    usb_product_id=product,
                    usb_serial=serial,
                    usb_bus_path=bus_path,
                )
                assert pattern.fullmatch(info.stable_device_id) is None, case["name"]
                assert status_dir_name(info.stable_device_id) is None, case["name"]

    def test_refused_serial_logs_once_per_card_and_state_change_and_never_blocks_siblings(
        self, tmp_path: Path
    ) -> None:
        """Chief addendum #4: log once per card+state change; sibling mics keep scanning."""
        cards_file = tmp_path / "cards"
        cards_both = (
            " 1 [GoodMic         ]: USB-Audio - Good USB Mic\n"
            " 2 [BadMic          ]: USB-Audio - Bad Serial Mic\n"
        )
        cards_good_only = " 1 [GoodMic         ]: USB-Audio - Good USB Mic\n"
        cards_file.write_text(cards_both, encoding="utf-8")

        good_usb = UsbInfo(
            vendor_id="0869",
            product_id="0389",
            serial="00000000BeEf",
            bus_path="1-1.1",
        )
        bad_serial_one = UsbInfo(
            vendor_id="0869",
            product_id="0389",
            serial="SN:00 12",
            bus_path="1-1.2",
        )
        bad_serial_two = UsbInfo(
            vendor_id="0869",
            product_id="0389",
            serial="UNIT/01",
            bus_path="1-1.2",
        )

        active_bad = bad_serial_one

        def lookup(card_index: int) -> UsbInfo:
            return good_usb if card_index == 1 else active_bad

        scanner = DeviceScanner(cards_path=cards_file)
        with (
            patch(
                "silvasonic.controller.device_scanner._get_usb_info_for_card",
                side_effect=lookup,
            ),
            capture_logs() as logs,
        ):
            # Cycle 1: good mic accepted with exact case; bad mic refused and logged once.
            r1 = scanner.scan()
            assert [d.stable_device_id for d in r1.devices] == ["0869-0389-00000000BeEf"]
            assert r1.unknown_cards == []
            assert r1.refused_cards == [2]

            # Cycle 2: identical bad card still present -> no repeat warning.
            r2 = scanner.scan()
            assert [d.stable_device_id for d in r2.devices] == ["0869-0389-00000000BeEf"]
            assert r2.refused_cards == [2]

            # Cycle 3: bad card unplugged -> cleared once.
            cards_file.write_text(cards_good_only, encoding="utf-8")
            r3 = scanner.scan()
            assert [d.stable_device_id for d in r3.devices] == ["0869-0389-00000000BeEf"]
            assert r3.refused_cards == []

            # Cycle 4: bad card replugged -> state changed, warned once again.
            cards_file.write_text(cards_both, encoding="utf-8")
            r4 = scanner.scan()
            assert r4.refused_cards == [2]

            # Cycle 5: different bad serial on same card index -> state changed, warned once.
            active_bad = bad_serial_two
            r5 = scanner.scan()
            assert r5.refused_cards == [2]

        refused_events = [e for e in logs if e["event"] == "device_scanner.serial_refused"]
        cleared_events = [e for e in logs if e["event"] == "device_scanner.refused_card_cleared"]
        assert len(refused_events) == 3
        assert [e.get("offending_char") for e in refused_events] == [":", ":", "/"]
        assert len(cleared_events) == 1
        assert cleared_events[0]["card_index"] == 2

    def test_vector_coverage_includes_all_required_categories(self) -> None:
        vectors = _load_vectors()["vectors"]

        has_serial = any(c["expected_accepted"] and bool(c["usb_serial"]) for c in vectors)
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
