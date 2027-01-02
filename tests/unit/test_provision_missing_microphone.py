"""Unit tests for missing-microphone visibility in provisioning lifecycle commands (mic2 R6)."""

from __future__ import annotations

import datetime as dt
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from tests.unit._provision_fixtures import build_test_slot_bundle, write_test_ssh_pubkey

_PROVISION_DIR = Path(__file__).resolve().parents[2] / "deploy" / "provision"
if str(_PROVISION_DIR) not in sys.path:
    sys.path.insert(0, str(_PROVISION_DIR))


def _station_doc(
    station_id: str,
    *,
    name: str = "Meadow North",
    lifecycle: str = "prepared",
    state: str = "degraded",
    last_report_at: str = "2099-01-02T00:05:00Z",
    recording_count: int = 0,
    expected_count: int = 0,
    missing_count: int | None = 1,
    microphones: list[dict[str, Any]] | None = None,
    version: str = "0.14.0+12345678",
    slot: str = "b",
    slot_accepted: bool = True,
) -> dict[str, Any]:
    recording: dict[str, Any] = {
        "recording_count": recording_count,
        "expected_count": expected_count,
        "last_segment_at": None,
    }
    if missing_count is not None:
        recording["missing_count"] = missing_count
    return {
        "id": station_id,
        "name": name,
        "state": state,
        "lifecycle": lifecycle,
        "last_report_at": last_report_at,
        "first_report_at": last_report_at,
        "report": {
            "station": {
                "software": {
                    "version": version,
                    "api_version": "1.0.0-draft.1",
                    "slot": {"booted": slot, "accepted": slot_accepted},
                }
            },
            "status": {"state": state, "recording": recording},
            "microphones": microphones if microphones is not None else [],
        },
    }


def _setup_batch(
    tmp_path: Path,
    stations: list[tuple[str, int]],
) -> tuple[Path, dict[str, str]]:
    from _provision import ledger

    built = build_test_slot_bundle(tmp_path / "bsrc")
    ssh_pub = write_test_ssh_pubkey(tmp_path / "op.pub")
    batch_file = tmp_path / "batch.toml"
    st_blocks = "\n".join(
        f'[[stations]]\nname = "{name}"\nmicrophones_expected = {mics}\n' for name, mics in stations
    )
    batch_file.write_text(
        f'[batch]\nid = "b-mic2"\nbundle = "{built.bundle_path}"\n'
        f'fleet_url = "https://fleet.example.invalid"\n\n'
        "[defaults]\n"
        'gateway_login = "gw"\n'
        f'ssh_keys = ["{ssh_pub}"]\n\n'
        f"{st_blocks}",
        encoding="utf-8",
    )
    lp = ledger.ledger_path_for_batch(batch_file)
    sids: dict[str, str] = {}
    for name, _mics in stations:
        sid = ledger.generate_uuid7()
        sids[name] = sid
        host = f"silvasonic-{name.lower().replace(' ', '-')}"
        ledger.record_write_completed(
            lp,
            batch_id="b-mic2",
            station_id=sid,
            name=name,
            host=host,
            bundle_release=built.release,
            bundle_sha256=built.bundle_sha256,
            medium=ledger.MediumRecord(
                model="SD", size_bytes=64_000_000_000, serial="S1", gpt_guid=f"g-{name}"
            ),
            way="usb",
            board_serial_suffix="aa1111",
            token_id=ledger.generate_uuid7(),
            token_prefix="sft_abcd",
            token_status="minted",
        )
    return batch_file, sids


@pytest.mark.unit
class TestProvisionMissingMicrophoneR6:
    """R6: status, status --follow, write --follow, and deliver name missing microphones."""

    def test_status_and_deliver_name_missing_microphone_and_preserve_legacy_text(
        self, tmp_path: Path
    ) -> None:
        from _provision import lifecycle

        batch_file, sids = _setup_batch(
            tmp_path,
            [
                ("Missing One", 1),
                ("Missing Two", 2),
                ("One Of Two", 2),
                ("Legacy Station", 1),
            ],
        )
        docs = [
            _station_doc(
                sids["Missing One"],
                name="Missing One",
                recording_count=0,
                expected_count=0,
                missing_count=1,
            ),
            _station_doc(
                sids["Missing Two"],
                name="Missing Two",
                recording_count=0,
                expected_count=0,
                missing_count=2,
            ),
            _station_doc(
                sids["One Of Two"],
                name="One Of Two",
                recording_count=1,
                expected_count=1,
                missing_count=1,
            ),
            _station_doc(
                sids["Legacy Station"],
                name="Legacy Station",
                recording_count=0,
                expected_count=0,
                missing_count=None,
            ),
        ]

        def _transport(
            method: str,
            url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            assert method == "GET"
            if "/alerts" in url:
                return 200, {}, json.dumps({"items": [], "next_cursor": None}).encode("utf-8")
            return 200, {}, json.dumps({"items": docs, "next_cursor": None}).encode("utf-8")

        now_dt = dt.datetime(2099, 1, 2, 0, 12, 0, tzinfo=dt.UTC)
        report = lifecycle.inspect_batch_status(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            now=now_dt,
        )
        by_name = {row.name: row for row in report.stations}
        assert report.exit_code == lifecycle.EXIT_ATTENTION

        assert by_name["Missing One"].recording is False
        assert by_name["Missing One"].missing_count == 1
        assert "microphone missing (0 of 1)" in (by_name["Missing One"].action or "")
        assert "check microphone and recorder" not in (by_name["Missing One"].action or "")

        assert by_name["Missing Two"].missing_count == 2
        assert "2 microphones missing (0 of 2)" in (by_name["Missing Two"].action or "")

        assert by_name["One Of Two"].recording is False
        assert by_name["One Of Two"].missing_count == 1
        assert "microphone missing (1 of 2)" in (by_name["One Of Two"].action or "")

        # Legacy station without missing_count keeps the text of today.
        assert by_name["Legacy Station"].missing_count is None
        assert "seen but not recording (0/0)" in (by_name["Legacy Station"].action or "")
        assert "check microphone and recorder" in (by_name["Legacy Station"].action or "")

        formatted = lifecycle.format_status_report(report)
        assert "no, missing (0/1)" in formatted
        assert "microphone missing (0 of 1)" in formatted

        # deliver refuses every one of them; missing-mic stations name the missing mic instead
        # of "check microphone and recorder", while legacy keeps today's text.
        deliver_res = lifecycle.deliver_batch(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            confirm_fn=lambda _p: "y",
            now=now_dt,
        )
        assert deliver_res.exit_code == lifecycle.EXIT_ATTENTION
        outcomes = {o.name: o for o in deliver_res.outcomes}
        assert outcomes["Missing One"].status == "stayed_behind"
        assert "microphone missing (0 of 1)" in (outcomes["Missing One"].reason or "")
        assert "check microphone and recorder" not in (outcomes["Missing One"].reason or "")

        assert outcomes["Missing Two"].status == "stayed_behind"
        assert "2 microphones missing (0 of 2)" in (outcomes["Missing Two"].reason or "")
        assert "check microphone and recorder" not in (outcomes["Missing Two"].reason or "")

        assert outcomes["One Of Two"].status == "stayed_behind"
        assert "microphone missing (1 of 2)" in (outcomes["One Of Two"].reason or "")
        assert "check microphone and recorder" not in (outcomes["One Of Two"].reason or "")

        assert outcomes["Legacy Station"].status == "stayed_behind"
        assert "check microphone and recorder" in (outcomes["Legacy Station"].reason or "")

    def test_follow_ends_accepted_with_exact_missing_microphone_message(self) -> None:
        from _provision import ledger, lifecycle

        sid = ledger.generate_uuid7()
        doc = _station_doc(
            sid,
            name="Bench Alpha",
            recording_count=0,
            expected_count=0,
            missing_count=1,
            slot="b",
            slot_accepted=True,
        )

        def _transport(
            _method: str,
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            return 200, {}, json.dumps(doc).encode("utf-8")

        emitted: list[str] = []
        res = lifecycle.follow_station_first_boot(
            station_name="Bench Alpha",
            station_id=sid,
            host="silvasonic-bench-alpha",
            written_at="2027-01-01T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            min_expected_mics=1,
            fleet_transport=_transport,
            progress_fn=emitted.append,
            install_sigint_handler=False,
        )
        assert res.outcome == "accepted"
        assert res.recording is False
        assert res.missing_count == 1
        assert any(
            "accepted, microphone missing (0 of 1); connect it before delivery" in line
            for line in emitted
        ), emitted

    def test_follow_legacy_station_without_missing_count_keeps_existing_text(self) -> None:
        from _provision import ledger, lifecycle

        sid = ledger.generate_uuid7()
        doc = _station_doc(
            sid,
            name="Old Bench",
            recording_count=0,
            expected_count=0,
            missing_count=None,
            slot="b",
            slot_accepted=True,
        )

        def _transport(
            _method: str,
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            return 200, {}, json.dumps(doc).encode("utf-8")

        emitted: list[str] = []
        res = lifecycle.follow_station_first_boot(
            station_name="Old Bench",
            station_id=sid,
            host="silvasonic-old-bench",
            written_at="2027-01-01T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            min_expected_mics=1,
            fleet_transport=_transport,
            progress_fn=emitted.append,
            install_sigint_handler=False,
        )
        assert res.outcome == "accepted"
        assert res.missing_count is None
        assert any("not recording (0/0)" in line for line in emitted), emitted
        assert any("accepted (version 0.14.0+12345678, slot b)" in line for line in emitted), (
            emitted
        )
        assert not any("microphone missing" in line for line in emitted)

    def test_follow_plural_missing_microphones_message(self) -> None:
        from _provision import ledger, lifecycle

        sid = ledger.generate_uuid7()
        doc = _station_doc(
            sid,
            name="Bench Dual",
            recording_count=0,
            expected_count=0,
            missing_count=2,
            slot="a",
            slot_accepted=True,
        )

        def _transport(
            _method: str,
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            return 200, {}, json.dumps(doc).encode("utf-8")

        emitted: list[str] = []
        res = lifecycle.follow_station_first_boot(
            station_name="Bench Dual",
            station_id=sid,
            host="silvasonic-bench-dual",
            written_at="2027-01-01T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            min_expected_mics=2,
            fleet_transport=_transport,
            progress_fn=emitted.append,
            install_sigint_handler=False,
        )
        assert res.outcome == "accepted"
        assert res.missing_count == 2
        assert any(
            "accepted, 2 microphones missing (0 of 2); connect them before delivery" in line
            for line in emitted
        ), emitted

    def test_batch_follow_summary_lists_stations_with_missing_microphone(
        self, tmp_path: Path
    ) -> None:
        from _provision import lifecycle

        batch_file, sids = _setup_batch(tmp_path, [("Ready One", 1), ("No Mic Yet", 1)])
        docs = [
            _station_doc(
                sids["Ready One"],
                name="Ready One",
                state="ok",
                recording_count=1,
                expected_count=1,
                missing_count=0,
                slot="a",
                slot_accepted=True,
            ),
            _station_doc(
                sids["No Mic Yet"],
                name="No Mic Yet",
                state="degraded",
                recording_count=0,
                expected_count=0,
                missing_count=1,
                slot="a",
                slot_accepted=True,
            ),
        ]

        def _transport(
            _method: str,
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            return 200, {}, json.dumps({"items": docs, "next_cursor": None}).encode("utf-8")

        emitted: list[str] = []
        bres = lifecycle.follow_batch_first_boots(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            progress_fn=emitted.append,
            install_sigint_handler=False,
        )
        assert bres.outcome == "accepted"
        assert any(
            "No Mic Yet: accepted, microphone missing (0 of 1); connect it before delivery" in line
            for line in emitted
        ), emitted
        assert any(
            "microphone missing" in line.lower()
            and "No Mic Yet" in line
            and "Ready One" not in line
            and "Batch b-mic2:" in line
            for line in emitted
        ), emitted
        assert bres.to_dict()["microphone_missing"] == ["No Mic Yet"]

    def test_status_table_and_action_use_same_total_when_batch_expects_two(
        self, tmp_path: Path
    ) -> None:
        from _provision import lifecycle

        batch_file, sids = _setup_batch(tmp_path, [("Two Expected", 2)])
        docs = [
            _station_doc(
                sids["Two Expected"],
                name="Two Expected",
                recording_count=0,
                expected_count=0,
                missing_count=1,
            ),
        ]

        def _transport(
            method: str,
            url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            assert method == "GET"
            if "/alerts" in url:
                return 200, {}, json.dumps({"items": [], "next_cursor": None}).encode("utf-8")
            return 200, {}, json.dumps({"items": docs, "next_cursor": None}).encode("utf-8")

        report = lifecycle.inspect_batch_status(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            now=dt.datetime(2099, 1, 2, 0, 12, 0, tzinfo=dt.UTC),
        )
        formatted = lifecycle.format_status_report(report)
        assert "no, missing (0/2)" in formatted
        assert "microphone missing (0 of 2)" in formatted
        assert "no, missing (0/1)" not in formatted

    def test_deliver_names_unplugged_known_mic_and_batch_shortfall_without_generic_hint(
        self, tmp_path: Path
    ) -> None:
        from _provision import lifecycle

        batch_file, sids = _setup_batch(
            tmp_path,
            [("Unplugged Bench", 1), ("Shortfall Bench", 2)],
        )
        docs = [
            _station_doc(
                sids["Unplugged Bench"],
                name="Unplugged Bench",
                recording_count=0,
                expected_count=0,
                missing_count=0,
                microphones=[
                    {
                        "id": "01900000-0000-7000-8000-000000000001",
                        "name": "Mic A",
                        "enabled": True,
                        "enrollment_state": "enrolled",
                        "connection_state": "disconnected",
                        "recording": {"state": "stopped", "last_segment_at": None},
                    }
                ],
            ),
            _station_doc(
                sids["Shortfall Bench"],
                name="Shortfall Bench",
                state="ok",
                recording_count=1,
                expected_count=1,
                missing_count=0,
                microphones=[
                    {
                        "id": "01900000-0000-7000-8000-000000000002",
                        "name": "Mic B",
                        "enabled": True,
                        "enrollment_state": "enrolled",
                        "connection_state": "connected",
                        "recording": {
                            "state": "recording",
                            "last_segment_at": "2027-01-02T00:04:50Z",
                        },
                    }
                ],
            ),
        ]

        def _transport(
            method: str,
            url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            assert method == "GET"
            if "/alerts" in url:
                return 200, {}, json.dumps({"items": [], "next_cursor": None}).encode("utf-8")
            return 200, {}, json.dumps({"items": docs, "next_cursor": None}).encode("utf-8")

        deliver_res = lifecycle.deliver_batch(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            confirm_fn=lambda _p: "y",
            now=dt.datetime(2099, 1, 2, 0, 12, 0, tzinfo=dt.UTC),
        )
        assert deliver_res.exit_code == lifecycle.EXIT_ATTENTION
        outcomes = {o.name: o for o in deliver_res.outcomes}

        assert outcomes["Unplugged Bench"].status == "stayed_behind"
        assert "microphone not connected (0 of 1)" in (outcomes["Unplugged Bench"].reason or "")
        assert "check microphone and recorder" not in (outcomes["Unplugged Bench"].reason or "")

        assert outcomes["Shortfall Bench"].status == "stayed_behind"
        assert "microphone missing (1 of 2)" in (outcomes["Shortfall Bench"].reason or "")
        assert "check microphone and recorder" not in (outcomes["Shortfall Bench"].reason or "")

    def test_follow_and_series_summary_name_unplugged_known_mic_and_batch_shortfall(
        self, tmp_path: Path
    ) -> None:
        from _provision import lifecycle

        batch_file, sids = _setup_batch(
            tmp_path,
            [("Unplugged Bench", 1), ("Shortfall Bench", 2)],
        )
        unplugged_doc = _station_doc(
            sids["Unplugged Bench"],
            name="Unplugged Bench",
            recording_count=0,
            expected_count=0,
            missing_count=0,
            slot="b",
            slot_accepted=True,
            microphones=[
                {
                    "id": "01900000-0000-7000-8000-000000000001",
                    "name": "Mic A",
                    "enabled": True,
                    "enrollment_state": "enrolled",
                    "connection_state": "disconnected",
                    "recording": {"state": "stopped", "last_segment_at": None},
                }
            ],
        )
        shortfall_doc = _station_doc(
            sids["Shortfall Bench"],
            name="Shortfall Bench",
            state="ok",
            recording_count=1,
            expected_count=1,
            missing_count=0,
            slot="b",
            slot_accepted=True,
            microphones=[
                {
                    "id": "01900000-0000-7000-8000-000000000002",
                    "name": "Mic B",
                    "enabled": True,
                    "enrollment_state": "enrolled",
                    "connection_state": "connected",
                    "recording": {
                        "state": "recording",
                        "last_segment_at": "2027-01-02T00:04:50Z",
                    },
                }
            ],
        )

        # Single-station follow for each case.
        unplugged_lines: list[str] = []
        res_unplugged = lifecycle.follow_station_first_boot(
            station_name="Unplugged Bench",
            station_id=sids["Unplugged Bench"],
            host="silvasonic-unplugged-bench",
            written_at="2027-01-01T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            min_expected_mics=1,
            fleet_transport=lambda _m, _u, _h, _b, _t: (
                200,
                {},
                json.dumps(unplugged_doc).encode("utf-8"),
            ),
            progress_fn=unplugged_lines.append,
            install_sigint_handler=False,
        )
        assert res_unplugged.outcome == "accepted"
        assert any(
            "accepted, microphone not connected (0 of 1); reconnect it before delivery" in line
            for line in unplugged_lines
        ), unplugged_lines

        shortfall_lines: list[str] = []
        res_shortfall = lifecycle.follow_station_first_boot(
            station_name="Shortfall Bench",
            station_id=sids["Shortfall Bench"],
            host="silvasonic-shortfall-bench",
            written_at="2027-01-01T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            min_expected_mics=2,
            fleet_transport=lambda _m, _u, _h, _b, _t: (
                200,
                {},
                json.dumps(shortfall_doc).encode("utf-8"),
            ),
            progress_fn=shortfall_lines.append,
            install_sigint_handler=False,
        )
        assert res_shortfall.outcome == "accepted"
        assert any(
            "accepted, microphone missing (1 of 2); connect it before delivery" in line
            for line in shortfall_lines
        ), shortfall_lines

        # Series follow names both in accepted lines, summary line, and JSON.
        batch_lines: list[str] = []
        bres = lifecycle.follow_batch_first_boots(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=lambda _m, _u, _h, _b, _t: (
                200,
                {},
                json.dumps({"items": [unplugged_doc, shortfall_doc], "next_cursor": None}).encode(
                    "utf-8"
                ),
            ),
            progress_fn=batch_lines.append,
            install_sigint_handler=False,
        )
        assert bres.outcome == "accepted"
        assert any(
            "Unplugged Bench: accepted, microphone not connected (0 of 1); "
            "reconnect it before delivery" in line
            for line in batch_lines
        ), batch_lines
        assert any(
            "Shortfall Bench: accepted, microphone missing (1 of 2); connect it before delivery"
            in line
            for line in batch_lines
        ), batch_lines
        assert any(
            "Batch b-mic2:" in line and "Unplugged Bench" in line and "Shortfall Bench" in line
            for line in batch_lines
        ), batch_lines
        assert bres.to_dict()["microphone_missing"] == ["Unplugged Bench", "Shortfall Bench"]

    @pytest.mark.parametrize(
        ("enabled", "enrolment", "expected_state", "expected_step"),
        [
            (True, "pending", "not enrolled", "enrol"),
            (True, "ignored", "not enrolled", "enrol"),
            (False, "enrolled", "switched off", "switch"),
        ],
    )
    def test_known_plugged_in_mic_is_not_missing(
        self,
        tmp_path: Path,
        enabled: bool,
        enrolment: str,
        expected_state: str,
        expected_step: str,
    ) -> None:
        from _provision import lifecycle

        batch_file, sids = _setup_batch(tmp_path, [("Bench", 1)])
        doc = _station_doc(
            sids["Bench"],
            name="Bench",
            missing_count=0,
            slot="b",
            slot_accepted=True,
            microphones=[
                {
                    "id": "01900000-0000-7000-8000-000000000001",
                    "name": "Mic",
                    "enabled": enabled,
                    "enrollment_state": enrolment,
                    "connection_state": "connected",
                    "recording": {"state": "stopped", "last_segment_at": None},
                }
            ],
        )

        def _transport(
            _method: str,
            url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            if "/alerts" in url:
                return 200, {}, json.dumps({"items": [], "next_cursor": None}).encode("utf-8")
            if f"/stations/{sids['Bench']}" in url:
                return 200, {}, json.dumps(doc).encode("utf-8")
            return 200, {}, json.dumps({"items": [doc], "next_cursor": None}).encode("utf-8")

        now_dt = dt.datetime(2099, 1, 2, 0, 12, tzinfo=dt.UTC)
        status_rep = lifecycle.inspect_batch_status(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            now=now_dt,
        )
        status_action = (status_rep.stations[0].action or "").lower()
        assert "missing" not in status_action
        assert "connect the" not in status_action
        assert expected_state in status_action
        assert expected_step in status_action

        deliver_res = lifecycle.deliver_batch(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            confirm_fn=lambda _p: "y",
            now=now_dt,
        )
        assert deliver_res.outcomes[0].status == "stayed_behind"
        deliver_reason = (deliver_res.outcomes[0].reason or "").lower()
        assert "missing" not in deliver_reason
        assert "connect the" not in deliver_reason
        assert expected_state in deliver_reason
        assert expected_step in deliver_reason

        single_lines: list[str] = []
        single_res = lifecycle.follow_station_first_boot(
            station_name="Bench",
            station_id=sids["Bench"],
            host="silvasonic-bench",
            written_at="2027-01-01T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            min_expected_mics=1,
            fleet_transport=_transport,
            progress_fn=single_lines.append,
            install_sigint_handler=False,
        )
        assert single_res.outcome == "accepted"
        assert any(
            "accepted," in line.lower()
            and expected_state in line.lower()
            and expected_step in line.lower()
            and "missing" not in line.lower()
            and "connect it" not in line.lower()
            and "connect them" not in line.lower()
            for line in single_lines
        ), single_lines

        batch_lines: list[str] = []
        bres = lifecycle.follow_batch_first_boots(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            progress_fn=batch_lines.append,
            install_sigint_handler=False,
        )
        assert bres.outcome == "accepted"
        assert bres.to_dict()["microphone_missing"] == []
        assert not any("missing" in line.lower() for line in batch_lines), batch_lines
        assert not any(
            "connect it" in line.lower() or "connect before delivery" in line.lower()
            for line in batch_lines
        ), batch_lines
        assert any(
            "Batch b-mic2:" in line
            and "Bench" in line
            and expected_state in line.lower()
            and expected_step in line.lower()
            for line in batch_lines
        ), batch_lines

    def test_switched_off_unplugged_mic_is_accounted_and_not_missing(self, tmp_path: Path) -> None:
        from _provision import lifecycle

        batch_file, sids = _setup_batch(tmp_path, [("Off Bench", 1)])
        doc = _station_doc(
            sids["Off Bench"],
            name="Off Bench",
            missing_count=0,
            slot="b",
            slot_accepted=True,
            microphones=[
                {
                    "id": "01900000-0000-7000-8000-000000000001",
                    "name": "Mic",
                    "enabled": False,
                    "enrollment_state": "enrolled",
                    "connection_state": "disconnected",
                    "recording": {"state": "stopped", "last_segment_at": None},
                }
            ],
        )

        def _transport(
            _method: str,
            url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            if "/alerts" in url:
                return 200, {}, json.dumps({"items": [], "next_cursor": None}).encode("utf-8")
            return 200, {}, json.dumps({"items": [doc], "next_cursor": None}).encode("utf-8")

        deliver_res = lifecycle.deliver_batch(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            confirm_fn=lambda _p: "y",
            now=dt.datetime(2099, 1, 2, 0, 12, tzinfo=dt.UTC),
        )
        assert deliver_res.outcomes[0].status == "stayed_behind"
        assert "missing" not in (deliver_res.outcomes[0].reason or "").lower()

        bres = lifecycle.follow_batch_first_boots(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            install_sigint_handler=False,
        )
        assert bres.to_dict()["microphone_missing"] == []

    def test_bench_accounted_count_matches_core_judge_missing_microphones_over_r1_table(
        self,
    ) -> None:
        from types import SimpleNamespace

        from _provision import lifecycle
        from silvasonic.core.schemas.microphone_judgement import judge_missing_microphones

        def _mic(enabled: bool, enrolment: str, connection: str) -> SimpleNamespace:
            return SimpleNamespace(
                enabled=enabled,
                enrollment_state=enrolment,
                connection_state=connection,
            )

        r1_cases: list[tuple[str, tuple[SimpleNamespace, ...], int | None]] = [
            ("new station unknown", (), None),
            ("new station expects 1", (), 1),
            ("new station expects 2", (), 2),
            ("new station expects 0", (), 0),
            ("one of two connected", (_mic(True, "enrolled", "connected"),), 2),
            ("two of two connected", (_mic(True, "enrolled", "connected"),) * 2, 2),
            ("known enrolled unplugged", (_mic(True, "enrolled", "disconnected"),), 1),
            ("known unplugged of two", (_mic(True, "enrolled", "disconnected"),), 2),
            ("connected pending", (_mic(True, "pending", "connected"),), 1),
            ("connected ignored", (_mic(True, "ignored", "connected"),), 1),
            ("disconnected pending", (_mic(True, "pending", "disconnected"),), 1),
            ("disconnected ignored", (_mic(True, "ignored", "disconnected"),), 1),
            (
                "replaced device",
                (_mic(True, "enrolled", "disconnected"), _mic(True, "pending", "connected")),
                1,
            ),
            ("switched off plugged in", (_mic(False, "enrolled", "connected"),), 1),
            ("switched off unplugged", (_mic(False, "enrolled", "disconnected"),), 1),
            ("switched off pending unplugged", (_mic(False, "pending", "disconnected"),), 1),
            ("switched off ignored unplugged", (_mic(False, "ignored", "disconnected"),), 1),
            (
                "old switched off + new connected",
                (_mic(False, "enrolled", "disconnected"), _mic(True, "enrolled", "connected")),
                2,
            ),
            ("unknown with one connected", (_mic(True, "enrolled", "connected"),), None),
            ("unknown with one disconnected", (_mic(True, "enrolled", "disconnected"),), None),
            ("expected 0 with disconnected", (_mic(True, "pending", "disconnected"),), 0),
        ]

        for case_id, mics, expected in r1_cases:
            raw_mics = [
                {
                    "enabled": mic.enabled,
                    "enrollment_state": mic.enrollment_state,
                    "connection_state": mic.connection_state,
                }
                for mic in mics
            ]
            accounted = lifecycle._count_accounted_microphones(raw_mics)
            target = (1 if len(raw_mics) == 0 else 0) if expected is None else expected
            bench_missing = max(0, target - accounted)
            core_result = judge_missing_microphones(mics, expected=expected)
            assert accounted == core_result.accounted, case_id
            assert bench_missing == core_result.missing_count, case_id

    def test_disconnected_enrolled_mic_named_alongside_connected_failed_mic(
        self, tmp_path: Path
    ) -> None:
        from _provision import lifecycle

        batch_file, sids = _setup_batch(tmp_path, [("Mixed Fail", 2)])
        doc = _station_doc(
            sids["Mixed Fail"],
            name="Mixed Fail",
            state="error",
            recording_count=0,
            expected_count=1,
            missing_count=0,
            slot="b",
            slot_accepted=True,
            microphones=[
                {
                    "id": "01900000-0000-7000-8000-000000000001",
                    "name": "Mic Unplugged",
                    "enabled": True,
                    "enrollment_state": "enrolled",
                    "connection_state": "disconnected",
                    "recording": {"state": "stopped", "last_segment_at": None},
                },
                {
                    "id": "01900000-0000-7000-8000-000000000002",
                    "name": "Mic Failed",
                    "enabled": True,
                    "enrollment_state": "enrolled",
                    "connection_state": "connected",
                    "recording": {"state": "failed", "last_segment_at": None},
                },
            ],
        )

        def _transport(
            _method: str,
            url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            if "/alerts" in url:
                return 200, {}, json.dumps({"items": [], "next_cursor": None}).encode("utf-8")
            if f"/stations/{sids['Mixed Fail']}" in url:
                return 200, {}, json.dumps(doc).encode("utf-8")
            return 200, {}, json.dumps({"items": [doc], "next_cursor": None}).encode("utf-8")

        now_dt = dt.datetime(2099, 1, 2, 0, 12, tzinfo=dt.UTC)
        status_rep = lifecycle.inspect_batch_status(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            now=now_dt,
        )
        status_action = (status_rep.stations[0].action or "").lower()
        assert "not connected" in status_action
        assert "not recording" in status_action

        deliver_res = lifecycle.deliver_batch(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            confirm_fn=lambda _p: "y",
            now=now_dt,
        )
        assert deliver_res.outcomes[0].status == "stayed_behind"
        deliver_reason = (deliver_res.outcomes[0].reason or "").lower()
        assert "not connected" in deliver_reason
        assert "not recording" in deliver_reason

        single_lines: list[str] = []
        single_res = lifecycle.follow_station_first_boot(
            station_name="Mixed Fail",
            station_id=sids["Mixed Fail"],
            host="silvasonic-mixed-fail",
            written_at="2027-01-01T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            min_expected_mics=2,
            fleet_transport=_transport,
            progress_fn=single_lines.append,
            install_sigint_handler=False,
        )
        assert single_res.outcome == "accepted"
        assert any(
            "accepted," in line.lower()
            and "not connected" in line.lower()
            and "not recording" in line.lower()
            for line in single_lines
        ), single_lines

        batch_lines: list[str] = []
        bres = lifecycle.follow_batch_first_boots(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            progress_fn=batch_lines.append,
            install_sigint_handler=False,
        )
        assert bres.outcome == "accepted"
        assert bres.to_dict()["microphone_missing"] == ["Mixed Fail"]
        assert any("Batch b-mic2:" in line and "Mixed Fail" in line for line in batch_lines), (
            batch_lines
        )

    @pytest.mark.parametrize(
        ("extra_label", "extra_mic"),
        [
            (
                "switched_off",
                {
                    "id": "01900000-0000-7000-8000-000000000002",
                    "name": "Extra Off",
                    "enabled": False,
                    "enrollment_state": "enrolled",
                    "connection_state": "connected",
                    "recording": {"state": "stopped", "last_segment_at": None},
                },
            ),
            (
                "pending",
                {
                    "id": "01900000-0000-7000-8000-000000000002",
                    "name": "Extra Pending",
                    "enabled": True,
                    "enrollment_state": "pending",
                    "connection_state": "connected",
                    "recording": {"state": "stopped", "last_segment_at": None},
                },
            ),
            (
                "ignored",
                {
                    "id": "01900000-0000-7000-8000-000000000002",
                    "name": "Extra Ignored",
                    "enabled": True,
                    "enrollment_state": "ignored",
                    "connection_state": "connected",
                    "recording": {"state": "stopped", "last_segment_at": None},
                },
            ),
            (
                "disconnected_old",
                {
                    "id": "01900000-0000-7000-8000-000000000002",
                    "name": "Old Unplugged",
                    "enabled": True,
                    "enrollment_state": "enrolled",
                    "connection_state": "disconnected",
                    "recording": {"state": "stopped", "last_segment_at": None},
                },
            ),
        ],
    )
    def test_follow_stays_plain_accepted_when_expected_microphone_records(
        self,
        tmp_path: Path,
        extra_label: str,
        extra_mic: dict[str, Any],
    ) -> None:
        from _provision import lifecycle

        batch_file, sids = _setup_batch(tmp_path, [("Alpha", 1)])
        doc = _station_doc(
            sids["Alpha"],
            name="Alpha",
            state="ok" if extra_label != "disconnected_old" else "degraded",
            recording_count=1,
            expected_count=1,
            missing_count=0,
            slot="a",
            slot_accepted=True,
            microphones=[
                {
                    "id": "01900000-0000-7000-8000-000000000001",
                    "name": "Primary Mic",
                    "enabled": True,
                    "enrollment_state": "enrolled",
                    "connection_state": "connected",
                    "recording": {
                        "state": "recording",
                        "last_segment_at": "2099-01-02T00:04:50Z",
                    },
                },
                extra_mic,
            ],
        )

        def _transport(
            _method: str,
            url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            if "/alerts" in url:
                return 200, {}, json.dumps({"items": [], "next_cursor": None}).encode("utf-8")
            if f"/stations/{sids['Alpha']}" in url:
                return 200, {}, json.dumps(doc).encode("utf-8")
            return 200, {}, json.dumps({"items": [doc], "next_cursor": None}).encode("utf-8")

        status_rep = lifecycle.inspect_batch_status(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            now=dt.datetime(2099, 1, 2, 0, 12, tzinfo=dt.UTC),
        )
        assert status_rep.stations[0].recording is True
        assert status_rep.stations[0].action is None

        single_lines: list[str] = []
        single_res = lifecycle.follow_station_first_boot(
            station_name="Alpha",
            station_id=sids["Alpha"],
            host="silvasonic-alpha",
            written_at="2027-01-01T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            min_expected_mics=1,
            fleet_transport=_transport,
            progress_fn=single_lines.append,
            install_sigint_handler=False,
        )
        assert single_res.outcome == "accepted"
        assert "Alpha: accepted (version 0.14.0+12345678, slot a)" in single_lines, single_lines
        assert not any("before delivery" in line for line in single_lines), single_lines

        batch_lines: list[str] = []
        bres = lifecycle.follow_batch_first_boots(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            progress_fn=batch_lines.append,
            install_sigint_handler=False,
        )
        assert bres.outcome == "accepted"
        assert "Alpha: accepted (version 0.14.0+12345678, slot a)" in batch_lines, batch_lines
        assert not any("before delivery" in line for line in batch_lines), batch_lines
        assert not any("Batch b-mic2:" in line for line in batch_lines), batch_lines
        assert bres.to_dict()["microphone_missing"] == []

    def test_missing_microphone_also_names_disconnected_enrolled_microphone(
        self, tmp_path: Path
    ) -> None:
        from _provision import lifecycle

        batch_file, sids = _setup_batch(tmp_path, [("Both Absent", 2)])
        doc = _station_doc(
            sids["Both Absent"],
            name="Both Absent",
            state="degraded",
            recording_count=0,
            expected_count=0,
            missing_count=1,
            slot="b",
            slot_accepted=True,
            microphones=[
                {
                    "id": "01900000-0000-7000-8000-000000000001",
                    "name": "Known Unplugged",
                    "enabled": True,
                    "enrollment_state": "enrolled",
                    "connection_state": "disconnected",
                    "recording": {"state": "stopped", "last_segment_at": None},
                }
            ],
        )

        def _transport(
            _method: str,
            url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            if "/alerts" in url:
                return 200, {}, json.dumps({"items": [], "next_cursor": None}).encode("utf-8")
            if f"/stations/{sids['Both Absent']}" in url:
                return 200, {}, json.dumps(doc).encode("utf-8")
            return 200, {}, json.dumps({"items": [doc], "next_cursor": None}).encode("utf-8")

        now_dt = dt.datetime(2099, 1, 2, 0, 12, tzinfo=dt.UTC)
        status_rep = lifecycle.inspect_batch_status(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            now=now_dt,
        )
        status_action = (status_rep.stations[0].action or "").lower()
        assert "microphone missing (0 of 2)" in status_action
        assert "not connected" in status_action
        assert "reconnect" in status_action

        deliver_res = lifecycle.deliver_batch(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            confirm_fn=lambda _p: "y",
            now=now_dt,
        )
        assert deliver_res.outcomes[0].status == "stayed_behind"
        deliver_reason = (deliver_res.outcomes[0].reason or "").lower()
        assert "microphone missing (0 of 2)" in deliver_reason
        assert "not connected" in deliver_reason
        assert "reconnect" in deliver_reason

        single_lines: list[str] = []
        single_res = lifecycle.follow_station_first_boot(
            station_name="Both Absent",
            station_id=sids["Both Absent"],
            host="silvasonic-both-absent",
            written_at="2027-01-01T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            min_expected_mics=2,
            fleet_transport=_transport,
            progress_fn=single_lines.append,
            install_sigint_handler=False,
        )
        assert single_res.outcome == "accepted"
        assert any(
            "accepted," in line.lower()
            and "microphone missing (0 of 2)" in line.lower()
            and "not connected" in line.lower()
            and "reconnect" in line.lower()
            for line in single_lines
        ), single_lines

        batch_lines: list[str] = []
        bres = lifecycle.follow_batch_first_boots(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            progress_fn=batch_lines.append,
            install_sigint_handler=False,
        )
        assert bres.outcome == "accepted"
        assert bres.to_dict()["microphone_missing"] == ["Both Absent"]
        assert any(
            "Both Absent: accepted," in line
            and "microphone missing (0 of 2)" in line.lower()
            and "not connected" in line.lower()
            for line in batch_lines
        ), batch_lines

    @pytest.mark.parametrize("missing_count", [None, 0, 1])
    def test_zero_expected_microphones_station_is_deliverable_and_not_missing(
        self, tmp_path: Path, missing_count: int | None
    ) -> None:
        from _provision import lifecycle

        batch_file, sids = _setup_batch(tmp_path, [("Zero", 0)])
        doc = _station_doc(
            sids["Zero"],
            name="Zero",
            state="ok" if not missing_count else "degraded",
            recording_count=0,
            expected_count=0,
            missing_count=missing_count,
            slot="a",
            slot_accepted=True,
            microphones=[],
        )

        def _transport(
            method: str,
            url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            if method == "PATCH":
                delivered = dict(doc, lifecycle="delivered")
                return 200, {}, json.dumps(delivered).encode("utf-8")
            if "/alerts" in url:
                return 200, {}, json.dumps({"items": [], "next_cursor": None}).encode("utf-8")
            if f"/stations/{sids['Zero']}" in url:
                return 200, {}, json.dumps(doc).encode("utf-8")
            return 200, {}, json.dumps({"items": [doc], "next_cursor": None}).encode("utf-8")

        now_dt = dt.datetime(2099, 1, 2, 0, 12, tzinfo=dt.UTC)
        status_rep = lifecycle.inspect_batch_status(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            now=now_dt,
        )
        assert status_rep.exit_code == lifecycle.EXIT_OK
        assert status_rep.stations[0].recording is True
        assert status_rep.stations[0].action is None

        single_lines: list[str] = []
        single_res = lifecycle.follow_station_first_boot(
            station_name="Zero",
            station_id=sids["Zero"],
            host="silvasonic-zero",
            written_at="2027-01-01T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            min_expected_mics=0,
            fleet_transport=_transport,
            progress_fn=single_lines.append,
            install_sigint_handler=False,
        )
        assert single_res.outcome == "accepted"
        assert "Zero: accepted (version 0.14.0+12345678, slot a)" in single_lines, single_lines
        assert not any("missing" in line.lower() for line in single_lines), single_lines

        batch_lines: list[str] = []
        bres = lifecycle.follow_batch_first_boots(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            progress_fn=batch_lines.append,
            install_sigint_handler=False,
        )
        assert bres.outcome == "accepted"
        assert "Zero: accepted (version 0.14.0+12345678, slot a)" in batch_lines, batch_lines
        assert not any("Batch b-mic2:" in line for line in batch_lines), batch_lines
        assert bres.to_dict()["microphone_missing"] == []

        deliver_res = lifecycle.deliver_batch(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            confirm_fn=lambda _p: "y",
            now=now_dt,
        )
        assert deliver_res.exit_code == lifecycle.EXIT_OK
        assert deliver_res.outcomes[0].status == "delivered"

    @pytest.mark.parametrize(
        (
            "case_id",
            "min_expected",
            "rec_count",
            "exp_count",
            "missing_count",
            "mics",
            "expected_fragments",
        ),
        [
            (
                "replaced_pending",
                1,
                0,
                0,
                0,
                [
                    {
                        "id": "01900000-0000-7000-8000-000000000001",
                        "name": "Old Mic",
                        "enabled": True,
                        "enrollment_state": "enrolled",
                        "connection_state": "disconnected",
                        "recording": {"state": "stopped", "last_segment_at": None},
                    },
                    {
                        "id": "01900000-0000-7000-8000-000000000002",
                        "name": "Replacement Mic",
                        "enabled": True,
                        "enrollment_state": "pending",
                        "connection_state": "connected",
                        "recording": {"state": "stopped", "last_segment_at": None},
                    },
                ],
                ("not connected", "not enrolled", "enrol"),
            ),
            (
                "missing_and_pending",
                2,
                0,
                0,
                1,
                [
                    {
                        "id": "01900000-0000-7000-8000-000000000001",
                        "name": "Pending Mic",
                        "enabled": True,
                        "enrollment_state": "pending",
                        "connection_state": "connected",
                        "recording": {"state": "stopped", "last_segment_at": None},
                    },
                ],
                ("microphone missing (0 of 2)", "not enrolled", "connect", "enrol"),
            ),
            (
                "missing_and_switched_off",
                2,
                0,
                0,
                1,
                [
                    {
                        "id": "01900000-0000-7000-8000-000000000001",
                        "name": "Off Mic",
                        "enabled": False,
                        "enrollment_state": "enrolled",
                        "connection_state": "connected",
                        "recording": {"state": "stopped", "last_segment_at": None},
                    },
                ],
                ("microphone missing (0 of 2)", "switched off", "connect", "switch"),
            ),
            (
                "shortfall_and_failed",
                2,
                0,
                1,
                0,
                [
                    {
                        "id": "01900000-0000-7000-8000-000000000001",
                        "name": "Failed Mic",
                        "enabled": True,
                        "enrollment_state": "enrolled",
                        "connection_state": "connected",
                        "recording": {"state": "failed", "last_segment_at": None},
                    },
                ],
                ("microphone missing (0 of 2)", "not recording", "connect", "check the recorder"),
            ),
        ],
    )
    def test_combined_bench_microphone_causes_name_all_steps(
        self,
        tmp_path: Path,
        case_id: str,
        min_expected: int,
        rec_count: int,
        exp_count: int,
        missing_count: int,
        mics: list[dict[str, Any]],
        expected_fragments: tuple[str, ...],
    ) -> None:
        from _provision import lifecycle

        batch_file, sids = _setup_batch(tmp_path, [(f"Bench {case_id}", min_expected)])
        st_name = f"Bench {case_id}"
        doc = _station_doc(
            sids[st_name],
            name=st_name,
            state="degraded",
            recording_count=rec_count,
            expected_count=exp_count,
            missing_count=missing_count,
            slot="b",
            slot_accepted=True,
            microphones=mics,
        )

        def _transport(
            _method: str,
            url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            if "/alerts" in url:
                return 200, {}, json.dumps({"items": [], "next_cursor": None}).encode("utf-8")
            if f"/stations/{sids[st_name]}" in url:
                return 200, {}, json.dumps(doc).encode("utf-8")
            return 200, {}, json.dumps({"items": [doc], "next_cursor": None}).encode("utf-8")

        deliver_res = lifecycle.deliver_batch(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            confirm_fn=lambda _p: "y",
            now=dt.datetime(2099, 1, 2, 0, 12, tzinfo=dt.UTC),
        )
        assert deliver_res.outcomes[0].status == "stayed_behind"
        reason = (deliver_res.outcomes[0].reason or "").lower()
        for fragment in expected_fragments:
            assert fragment in reason, (case_id, fragment, reason)

        single_lines: list[str] = []
        single_res = lifecycle.follow_station_first_boot(
            station_name=st_name,
            station_id=sids[st_name],
            host=f"silvasonic-{case_id}",
            written_at="2027-01-01T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            min_expected_mics=min_expected,
            fleet_transport=_transport,
            progress_fn=single_lines.append,
            install_sigint_handler=False,
        )
        assert single_res.outcome == "accepted"
        accepted_lines = [line.lower() for line in single_lines if "accepted," in line.lower()]
        assert accepted_lines, single_lines
        for fragment in expected_fragments:
            assert fragment in accepted_lines[0], (case_id, fragment, accepted_lines[0])

    def test_station_reported_missing_blocks_when_batch_expects_fewer(self, tmp_path: Path) -> None:
        from _provision import lifecycle

        batch_file, sids = _setup_batch(tmp_path, [("Two On Station", 1)])
        doc = _station_doc(
            sids["Two On Station"],
            name="Two On Station",
            state="degraded",
            recording_count=1,
            expected_count=1,
            missing_count=1,
            slot="b",
            slot_accepted=True,
            microphones=[
                {
                    "id": "01900000-0000-7000-8000-000000000001",
                    "name": "Mic 1",
                    "enabled": True,
                    "enrollment_state": "enrolled",
                    "connection_state": "connected",
                    "recording": {"state": "recording", "last_segment_at": "2099-01-02T00:04:50Z"},
                }
            ],
        )

        is_recording, rec_count, exp_count = lifecycle._extract_recording_info(doc, min_expected=1)
        assert is_recording is False
        assert (rec_count, exp_count) == (1, 1)

        def _transport(
            _method: str,
            url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            if "/alerts" in url:
                return 200, {}, json.dumps({"items": [], "next_cursor": None}).encode("utf-8")
            return 200, {}, json.dumps({"items": [doc], "next_cursor": None}).encode("utf-8")

        deliver_res = lifecycle.deliver_batch(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            confirm_fn=lambda _p: "y",
            now=dt.datetime(2099, 1, 2, 0, 12, tzinfo=dt.UTC),
        )
        assert deliver_res.exit_code == lifecycle.EXIT_ATTENTION
        assert deliver_res.outcomes[0].status == "stayed_behind"
        assert "microphone missing (1 of 2)" in (deliver_res.outcomes[0].reason or "").lower()
