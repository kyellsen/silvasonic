"""Unit tests for first-boot following after write --usb and status --follow (R7a)."""

from __future__ import annotations

import json
import os
import signal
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
    last_report_at: str | None = None,
    recording_count: int | None = None,
    expected_count: int | None = None,
    version: str | None = None,
    slot: str | None = None,
    slot_accepted: bool | None = None,
) -> dict[str, Any]:
    report: dict[str, Any] | None = None
    if last_report_at is not None:
        software: dict[str, Any] = {"version": version or "0.14.0+12345678", "api_version": "1"}
        if slot is not None and slot_accepted is not None:
            software["slot"] = {"booted": slot, "accepted": slot_accepted}
        report = {
            "station": {"software": software},
            "status": {
                "recording": {
                    "recording_count": recording_count if recording_count is not None else 0,
                    "expected_count": expected_count if expected_count is not None else 1,
                }
            },
            "microphones": [],
        }
    return {
        "id": station_id,
        "name": name,
        "lifecycle": lifecycle,
        "last_report_at": last_report_at,
        "report": report,
    }


@pytest.mark.unit
class TestFirstBootFollowR7a:
    """R7a: follow first boot using status's client, one line per change, timeouts, and Ctrl-C."""

    def test_follow_emits_one_line_per_state_change_until_accepted(self) -> None:
        from _provision import ledger, lifecycle

        sid = ledger.generate_uuid7()
        written_at = "2026-12-30T00:00:00Z"

        # Sequence of server responses:
        # 1-2: registered (duplicate poll must NOT emit a second line!)
        # 3: first seen, not recording, slot a unaccepted
        # 4: recording 1/1, slot a unaccepted
        # 5: recording 1/1, slot b accepted -> DONE!
        responses = [
            _station_doc(sid, lifecycle="prepared", last_report_at=None),
            _station_doc(sid, lifecycle="prepared", last_report_at=None),
            _station_doc(
                sid,
                lifecycle="prepared",
                last_report_at="2026-12-30T00:01:00Z",
                recording_count=0,
                expected_count=1,
                version="0.14.0+12345678",
                slot="a",
                slot_accepted=False,
            ),
            _station_doc(
                sid,
                lifecycle="prepared",
                last_report_at="2026-12-30T00:02:00Z",
                recording_count=1,
                expected_count=1,
                version="0.14.0+12345678",
                slot="a",
                slot_accepted=False,
            ),
            _station_doc(
                sid,
                lifecycle="prepared",
                last_report_at="2026-12-30T00:05:00Z",
                recording_count=1,
                expected_count=1,
                version="0.14.0+12345678",
                slot="b",
                slot_accepted=True,
            ),
        ]
        idx = {"n": 0}
        now = {"t": 0.0}

        def _transport(
            method: str,
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            assert method == "GET"
            doc = responses[min(idx["n"], len(responses) - 1)]
            idx["n"] += 1
            return 200, {}, json.dumps(doc).encode("utf-8")

        def _sleep(dt_s: float) -> None:
            now["t"] += max(dt_s, 1.0)

        emitted: list[str] = []
        res = lifecycle.follow_station_first_boot(
            station_name="Meadow North",
            station_id=sid,
            host="silvasonic-meadow-north",
            written_at=written_at,
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            min_expected_mics=1,
            fleet_transport=_transport,
            progress_fn=emitted.append,
            poll_interval_s=5.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
        )
        assert res.outcome == "accepted"
        assert res.version == "0.14.0+12345678"
        assert res.slot == "b"
        assert res.slot_accepted is True
        assert res.recording is True
        # Exactly one line for registered despite two identical polls!
        assert sum("registered" in line for line in emitted) == 1
        assert any("first seen" in line for line in emitted)
        assert any("recording (1/1)" in line for line in emitted)
        assert any("accepted" in line and "slot b" in line for line in emitted)

    def test_follow_warns_after_10_minutes_unseen_and_stops_at_30_minutes(self) -> None:
        from _provision import ledger, lifecycle

        sid = ledger.generate_uuid7()
        now = {"t": 0.0}

        def _transport(
            _method: str,
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            return 200, {}, json.dumps(_station_doc(sid, last_report_at=None)).encode("utf-8")

        def _sleep(dt_s: float) -> None:
            now["t"] += max(dt_s, 1.0)

        emitted: list[str] = []
        res = lifecycle.follow_station_first_boot(
            station_name="Silent Bench",
            station_id=sid,
            host="silvasonic-silent-bench",
            written_at="2026-12-30T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            fleet_transport=_transport,
            progress_fn=emitted.append,
            poll_interval_s=60.0,
            timeout_s=1800.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
        )
        assert res.outcome == "timeout"
        assert now["t"] >= 1800.0
        warn_lines = [line for line in emitted if "10 minutes" in line]
        assert len(warn_lines) == 1
        assert "bootloader" in warn_lines[0].lower()
        assert "power" in warn_lines[0].lower()
        assert "network" in warn_lines[0].lower()
        assert "microphone" in warn_lines[0].lower()

    def test_follow_without_fleet_server_names_station_own_page(self) -> None:
        from _provision import ledger, lifecycle

        sid = ledger.generate_uuid7()
        emitted: list[str] = []
        res = lifecycle.follow_station_first_boot(
            station_name="Offline Box",
            station_id=sid,
            host="silvasonic-offline-box",
            written_at="2026-12-30T00:00:00Z",
            fleet_url=None,
            fleet_admin_url=None,
            token_status=None,
            progress_fn=emitted.append,
            install_sigint_handler=False,
        )
        assert res.outcome == "no_fleet"
        assert len(emitted) == 1
        assert "cannot follow" in emitted[0].lower()
        assert "http://silvasonic-offline-box.local/" in emitted[0]

    def test_follow_sigint_handler_sets_flag_never_raises_and_stops_cleanly(self) -> None:
        from _provision import ledger, lifecycle

        sid = ledger.generate_uuid7()
        now = {"t": 0.0}
        polls = {"n": 0}

        def _transport(
            _method: str,
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            polls["n"] += 1
            if polls["n"] == 2:
                # Deliver real SIGINT to our own process: handler must set flag & never raise!
                os.kill(os.getpid(), signal.SIGINT)
            return 200, {}, json.dumps(_station_doc(sid, last_report_at=None)).encode("utf-8")

        def _sleep(dt_s: float) -> None:
            now["t"] += max(dt_s, 1.0)

        emitted: list[str] = []
        res = lifecycle.follow_station_first_boot(
            station_name="CtrlC Box",
            station_id=sid,
            host="silvasonic-ctrlc-box",
            written_at="2026-12-30T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            fleet_transport=_transport,
            progress_fn=emitted.append,
            poll_interval_s=5.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=True,
        )
        assert res.outcome == "interrupted"
        assert any("stopped following" in line.lower() for line in emitted)

    def test_status_follow_cli_and_write_usb_no_follow_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import provision
        from _provision import ledger, lifecycle, writer

        built = build_test_slot_bundle(tmp_path / "bsrc")
        ssh_pub = write_test_ssh_pubkey(tmp_path / "op.pub")
        batch_file = tmp_path / "batch.toml"
        batch_file.write_text(
            f'[batch]\nid = "b-follow"\nbundle = "{built.bundle_path}"\n'
            f'fleet_url = "https://fleet.example.invalid"\n\n'
            "[defaults]\n"
            'gateway_login = "gw"\n'
            f'ssh_keys = ["{ssh_pub}"]\n\n'
            '[[stations]]\nname = "Meadow North"\n',
            encoding="utf-8",
        )
        sid = ledger.generate_uuid7()
        lp = ledger.ledger_path_for_batch(batch_file)
        ledger.record_write_completed(
            lp,
            batch_id="b-follow",
            station_id=sid,
            name="Meadow North",
            host="silvasonic-meadow-north",
            bundle_release=built.release,
            bundle_sha256=built.bundle_sha256,
            medium=ledger.MediumRecord(
                model="SD", size_bytes=64_000_000_000, serial="S1", gpt_guid="g1"
            ),
            way="usb",
            board_serial_suffix="aa1111",
            token_id=ledger.generate_uuid7(),
            token_prefix="sft_abcd",
            token_status="minted",
        )

        # status --follow picks up the written station from the ledger.
        called: dict[str, Any] = {}

        def _fake_follow_batch(bp: Path, *, station_name: str, **kw: Any) -> lifecycle.FollowResult:
            called["batch_path"] = bp
            called["station_name"] = station_name
            return lifecycle.FollowResult(
                station_name=station_name,
                station_id=sid,
                host="silvasonic-meadow-north",
                outcome="accepted",
                last_state="accepted",
                version="0.14.0+12345678",
                slot="b",
                slot_accepted=True,
                recording=True,
                elapsed_seconds=12.0,
                lines=("Meadow North: accepted (version 0.14.0+12345678, slot b)",),
            )

        monkeypatch.setattr(lifecycle, "follow_batch_station", _fake_follow_batch)
        rc = provision.main(["status", str(batch_file), "--follow", "Meadow North"])
        assert rc == 0
        assert called["station_name"] == "Meadow North"

        # write --usb calls follow_station_first_boot; ending follow on Ctrl-C is STILL exit 0!
        fake_res = writer.ProvisionedMediumResult(
            batch_id="b-follow",
            station_id=sid,
            station_name="Meadow North",
            host="silvasonic-meadow-north",
            device_path="/dev/sdb",
            gpt_guid="g1",
            bundle_release=built.release,
            token_id="tok1",
            token_prefix="sft_abcd",
            token_status="minted",
            ssh_host_key_fingerprints={"ed25519": "SHA256:fp"},
            total_bytes=4096,
            total_seconds=10.0,
            way="usb",
            board_serial_suffix="aa1111",
            fleet_url="https://fleet.example.invalid",
            written_at="2026-12-30T00:00:00Z",
        )
        monkeypatch.setattr(writer, "write_station", lambda *_a, **_kw: fake_res)
        follow_calls = {"n": 0}

        def _fake_follow_first_boot(**_kw: Any) -> lifecycle.FollowResult:
            follow_calls["n"] += 1
            return lifecycle.FollowResult(
                station_name="Meadow North",
                station_id=sid,
                host="silvasonic-meadow-north",
                outcome="interrupted",
                last_state="registered",
                version=None,
                slot=None,
                slot_accepted=None,
                recording=None,
                elapsed_seconds=3.0,
                lines=(),
            )

        monkeypatch.setattr(lifecycle, "follow_station_first_boot", _fake_follow_first_boot)
        rc_write = provision.main(["write", str(batch_file), "--usb"])
        assert rc_write == 0
        assert follow_calls["n"] == 1

        # --no-follow skips following completely.
        rc_nofollow = provision.main(["write", str(batch_file), "--usb", "--no-follow"])
        assert rc_nofollow == 0
        assert follow_calls["n"] == 1
        _ = capsys.readouterr()
