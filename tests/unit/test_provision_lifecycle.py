"""Unit tests for ``status``, ``deliver``, and ``retire`` (ADR-0057 §2.1, §2.7, R1-R17)."""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import json
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncGenerator, Iterator, Mapping
from pathlib import Path
from typing import Any, Literal

import pytest
import yaml
from fastapi.testclient import TestClient
from silvasonic.fleet.app import FleetServer, admin_app, public_app
from silvasonic.fleet.settings import FleetServerSettings

from tests.unit.test_provision_write import (
    PROVISION_DIR,
    REPO_ROOT,
    _asgi_transport,
)

pytestmark = [pytest.mark.unit]

ADMIN_URL = "https://fleet-admin.example.invalid"


class _FakeClock:
    """Mutable UTC clock injected into the real ``central/fleet`` app."""

    def __init__(self, start: dt.datetime) -> None:
        self.now = start.astimezone(dt.UTC)

    def __call__(self) -> dt.datetime:
        return self.now

    def advance(self, **kwargs: Any) -> dt.datetime:
        self.now = self.now + dt.timedelta(**kwargs)
        return self.now


def _iso(ts: dt.datetime) -> str:
    return ts.astimezone(dt.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _make_fleet_app_and_client(
    tmp_path: Path,
    *,
    clock: _FakeClock | None = None,
    notifier: Any = None,
    db_name: str = "fleet.db",
) -> tuple[Any, TestClient]:
    """Build real ``central/fleet`` admin app with deterministic manual ``watch.run_once()``."""
    db_path = tmp_path / db_name
    settings = FleetServerSettings(
        DB_PATH=db_path,
        ADMIN_HOSTNAMES="fleet-admin.example.invalid,localhost,127.0.0.1",
    )
    kwargs: dict[str, Any] = {}
    if clock is not None:
        kwargs["clock"] = clock
    if notifier is not None:
        kwargs["notifier"] = notifier
    server = FleetServer(settings, **kwargs)

    @contextlib.asynccontextmanager
    async def _lifespan(_app: Any) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            await server._engine.dispose()
            await server._reader.dispose()

    app = admin_app(server, lifespan=_lifespan)
    return app, TestClient(app, base_url=ADMIN_URL, follow_redirects=False)


@pytest.fixture
def real_fleet_client(tmp_path: Path) -> Iterator[TestClient]:
    """Real ``central/fleet`` FastAPI admin app in-process on SQLite."""
    _app, tc = _make_fleet_app_and_client(tmp_path)
    with tc:
        yield tc


def _write_batch_toml(
    path: Path,
    *,
    batch_id: str = "bench-2027",
    station_names: tuple[str, ...] = ("Alpha", "Beta"),
    fleet_url: str | None = "https://fleet.example.invalid",
    group: str = "field-north",
    microphones_expected: int = 1,
) -> Path:
    fleet_line = f'fleet_url = "{fleet_url}"\n' if fleet_url is not None else ""
    stations_toml = "\n".join(f'[[stations]]\nname = "{name}"\n' for name in station_names)
    path.write_text(
        f'[batch]\nid = "{batch_id}"\nbundle = "dummy.slot.tar"\n'
        f'{fleet_line}group = "{group}"\n\n'
        f"[defaults]\n"
        f'gateway_login = "bench-gw"\n'
        f"microphones_expected = {microphones_expected}\n\n"
        f"{stations_toml}",
        encoding="utf-8",
    )
    return path


def _make_report(
    station_id: str,
    *,
    station_name: str,
    sent_at: dt.datetime,
    version: str = "0.14.0",
    slot_booted: str | None = "b",
    slot_accepted: bool | None = True,
    recording_count: int = 1,
    expected_count: int = 1,
    board_serial: str | None = None,
    mic_state: str = "recording",
) -> dict[str, Any]:
    spec_doc = yaml.safe_load(
        (REPO_ROOT / "docs" / "api" / "fleet-openapi.yaml").read_text(encoding="utf-8")
    )
    report = copy.deepcopy(spec_doc["components"]["examples"]["StationReport"]["value"])
    sent_iso = _iso(sent_at)
    today_midnight = sent_at.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_midnight = today_midnight - dt.timedelta(days=1)
    report["id"] = str(uuid.uuid4())
    report["sent_at"] = sent_iso
    report["station"]["id"] = station_id
    report["station"]["name"] = station_name
    report["station"]["software"]["version"] = version
    if slot_booted is not None and slot_accepted is not None:
        report["station"]["software"]["slot"] = {
            "booted": slot_booted,
            "accepted": slot_accepted,
        }
    else:
        report["station"]["software"]["slot"] = None
    report["station"]["hardware"]["serial_number"] = board_serial
    report["status"]["time"] = sent_iso
    report["status"]["recording"] = {
        "recording_count": recording_count,
        "expected_count": expected_count,
        "last_segment_at": _iso(sent_at - dt.timedelta(seconds=10)),
    }
    mic = report["microphones"][0]
    mic["recording"]["state"] = mic_state
    mic["recording"]["last_segment_at"] = _iso(sent_at - dt.timedelta(seconds=10))
    report["microphones"] = [mic]
    report["detection_timeline"] = {
        "bucket": "day",
        "timezone": "UTC",
        "items": [
            {
                "start": _iso(yesterday_midnight),
                "detection_count": 100,
                "species_count": 12,
            },
            {
                "start": _iso(today_midnight),
                "detection_count": 15,
                "species_count": 4,
            },
        ],
    }
    return report


def _register_and_mint(
    tc: TestClient,
    station_id: str,
    *,
    name: str,
    group: str = "field-north",
) -> tuple[str, str, str]:
    """Register station and mint token on real fleet app -> (token_id, token_prefix, secret)."""
    csrf = {"X-Silvasonic-Csrf": "1"}
    r_put = tc.put(
        f"/api/v1/stations/{station_id}", json={"name": name, "group": group}, headers=csrf
    )
    assert r_put.status_code in {200, 201}, r_put.text
    r_tok = tc.post(
        "/api/v1/station-tokens",
        json={"name": name, "station_id": station_id},
        headers=csrf,
    )
    assert r_tok.status_code == 201, r_tok.text
    body = r_tok.json()
    return str(body["id"]), str(body["token_prefix"]), str(body["token"])


def _submit_report(tc: TestClient, token_secret: str, report: dict[str, Any]) -> int:
    resp = tc.post(
        "/api/v1/reports",
        json=report,
        headers={"Authorization": f"Bearer {token_secret}"},
    )
    return resp.status_code


def _append_ledger_event(
    batch_path: Path,
    *,
    event: Literal["started", "written", "enrolled", "delivered", "replaced", "retired"],
    station_id: str,
    name: str,
    host: str,
    timestamp: str,
    batch_id: str = "bench-2027",
    token_id: str | None = None,
    token_prefix: str | None = None,
    token_status: str | None = "minted",
    token_may_exist_on_server: bool = False,
    unrevoked_token_ids: tuple[str, ...] = (),
    serial: str = "CARD-001",
    gpt_guid: str | None = None,
) -> Any:
    from _provision import ledger

    lp = ledger.ledger_path_for_batch(batch_path)
    ev = ledger.LedgerEvent(
        event=event,
        batch_id=batch_id,
        station_id=station_id,
        name=name,
        host=host,
        bundle_release="0.14.0",
        bundle_sha256="a" * 64,
        medium=ledger.MediumRecord(
            model="USB Reader",
            size_bytes=64 * 1024**3,
            serial=serial,
            gpt_guid=gpt_guid or str(uuid.uuid4()),
        ),
        token_id=token_id,
        token_prefix=token_prefix,
        token_status=token_status,
        token_may_exist_on_server=token_may_exist_on_server,
        unrevoked_token_ids=unrevoked_token_ids,
        timestamp=timestamp,
        attempt_id=str(uuid.uuid4()) if event == "started" else None,
    )
    ledger.append_event(lp, ev)
    return ev


class TestStatusTableAndOrderingR1:
    """R1: batch order, all contract columns, extra ledger stations under separate heading."""

    def test_r1_status_preserves_batch_order_shows_fields_and_lists_removed_ledger_stations(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger, lifecycle

        clock = _FakeClock(dt.datetime(2027, 3, 1, 10, 0, 0, tzinfo=dt.UTC))
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(
                tmp_path / "batch.toml",
                station_names=("Zebra Station", "Alpha Station", "Middle Station"),
            )
            sid_z = ledger.generate_uuid7()
            sid_a = ledger.generate_uuid7()
            sid_old = ledger.generate_uuid7()

            tid_z, pref_z, sec_z = _register_and_mint(tc, sid_z, name="Zebra Station")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_z,
                name="Zebra Station",
                host="silvasonic-zebra-station",
                timestamp="2027-03-01T09:55:00Z",
                token_id=tid_z,
                token_prefix=pref_z,
                token_status="minted",
            )
            assert (
                _submit_report(
                    tc,
                    sec_z,
                    _make_report(
                        sid_z,
                        station_name="Zebra Station",
                        sent_at=clock.now,
                        version="0.14.2",
                        slot_booted="b",
                        slot_accepted=True,
                        recording_count=1,
                        expected_count=1,
                    ),
                )
                == 204
            )

            # Alpha written offline (token pending), never on server.
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_a,
                name="Alpha Station",
                host="silvasonic-alpha-station",
                timestamp="2027-03-01T09:56:00Z",
                token_status="pending",
            )

            # Middle Station not written at all yet.

            # Extra station in ledger no longer in batch file.
            tid_old, pref_old, sec_old = _register_and_mint(tc, sid_old, name="Retired Extra")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_old,
                name="Retired Extra",
                host="silvasonic-retired-extra",
                timestamp="2027-03-01T09:00:00Z",
                token_id=tid_old,
                token_prefix=pref_old,
                token_status="minted",
            )
            assert (
                _submit_report(
                    tc,
                    sec_old,
                    _make_report(
                        sid_old,
                        station_name="Retired Extra",
                        sent_at=clock.now,
                        version="0.13.9",
                        slot_booted=None,
                        slot_accepted=None,
                    ),
                )
                == 204
            )

            report = lifecycle.inspect_batch_status(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(tc),
                now=clock.now,
            )
            text = lifecycle.format_status_report(report)

            # Order matches batch file (NOT alphabetical!).
            assert [r.name for r in report.stations] == [
                "Zebra Station",
                "Alpha Station",
                "Middle Station",
            ]
            assert [r.name for r in report.extra_ledger_stations] == ["Retired Extra"]

            # Zebra has every server & ledger field populated.
            z_row = report.stations[0]
            assert z_row.written is True
            assert z_row.written_at == "2027-03-01T09:55:00Z"
            assert z_row.token_status == "on_medium"
            assert z_row.lifecycle == "prepared"
            assert z_row.last_seen_at == "2027-03-01T10:00:00Z"
            assert z_row.recording is True
            assert z_row.version == "0.14.2"
            assert z_row.slot == "b"
            assert z_row.slot_accepted is True

            # Extra station without slot does not guess slot.
            old_row = report.extra_ledger_stations[0]
            assert old_row.slot is None
            assert old_row.slot_accepted is None

            # Output shows batch stations in order and extra stations after separate heading.
            pos_z = text.index("Zebra Station")
            pos_a = text.index("Alpha Station")
            pos_m = text.index("Middle Station")
            pos_extra_hdr = text.lower().index("no longer in batch")
            pos_old = text.index("Retired Extra")
            assert pos_z < pos_a < pos_m < pos_extra_hdr < pos_old
            assert "0.14.2" in text
            assert "b (accepted)" in text


class TestStatusActionLinesR2:
    """R2: every condition that needs a hand gets one action line with an existing command."""

    def test_r2_all_required_action_conditions_produce_one_line_with_valid_commands(
        self, tmp_path: Path
    ) -> None:
        import asyncio

        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 3, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            names = (
                "Pending Token",
                "Interrupted Write",
                "Unfinished Replace",
                "Open Revocation",
                "Silent Bootloader",
                "Not Recording",
                "Lifecycle Mismatch",
                "Duplicate Board",
            )
            batch = _write_batch_toml(tmp_path / "r2.toml", station_names=names)

            # 1. Written without a token (pending -> enrol).
            sid1 = ledger.generate_uuid7()
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid1,
                name="Pending Token",
                host="silvasonic-pending-token",
                timestamp=_iso(t0 - dt.timedelta(minutes=5)),
                token_status="pending",
            )

            # 2. Unfinished / interrupted write (started only -> write).
            sid2 = ledger.generate_uuid7()
            _append_ledger_event(
                batch,
                event="started",
                station_id=sid2,
                name="Interrupted Write",
                host="silvasonic-interrupted-write",
                timestamp=_iso(t0 - dt.timedelta(minutes=5)),
                token_status="minted",
            )

            # 3. Unfinished replace (written followed by started -> replace).
            sid3 = ledger.generate_uuid7()
            tid3, pref3, sec3 = _register_and_mint(tc, sid3, name="Unfinished Replace")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid3,
                name="Unfinished Replace",
                host="silvasonic-unfinished-replace",
                timestamp=_iso(t0 - dt.timedelta(minutes=20)),
                token_id=tid3,
                token_prefix=pref3,
                token_status="minted",
            )
            _append_ledger_event(
                batch,
                event="started",
                station_id=sid3,
                name="Unfinished Replace",
                host="silvasonic-unfinished-replace",
                timestamp=_iso(t0 - dt.timedelta(minutes=2)),
                token_status="minted",
            )
            assert (
                _submit_report(
                    tc, sec3, _make_report(sid3, station_name="Unfinished Replace", sent_at=t0)
                )
                == 204
            )

            # 4. Revocation still open (unrevoked_token_ids -> enrol).
            sid4 = ledger.generate_uuid7()
            tid4, pref4, sec4 = _register_and_mint(tc, sid4, name="Open Revocation")
            _append_ledger_event(
                batch,
                event="replaced",
                station_id=sid4,
                name="Open Revocation",
                host="silvasonic-open-revocation",
                timestamp=_iso(t0 - dt.timedelta(minutes=3)),
                token_id=tid4,
                token_prefix=pref4,
                token_status="minted",
                unrevoked_token_ids=(str(uuid.uuid4()),),
            )
            assert (
                _submit_report(
                    tc, sec4, _make_report(sid4, station_name="Open Revocation", sent_at=t0)
                )
                == 204
            )

            # 5. Written > 10 minutes ago and never seen (bootloader FIRST, then power/net/mic).
            sid5 = ledger.generate_uuid7()
            tid5, pref5, _sec5 = _register_and_mint(tc, sid5, name="Silent Bootloader")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid5,
                name="Silent Bootloader",
                host="silvasonic-silent-bootloader",
                timestamp=_iso(t0 - dt.timedelta(minutes=11)),
                token_id=tid5,
                token_prefix=pref5,
                token_status="minted",
            )

            # 6. Seen but not recording.
            sid6 = ledger.generate_uuid7()
            tid6, pref6, sec6 = _register_and_mint(tc, sid6, name="Not Recording")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid6,
                name="Not Recording",
                host="silvasonic-not-recording",
                timestamp=_iso(t0 - dt.timedelta(minutes=4)),
                token_id=tid6,
                token_prefix=pref6,
                token_status="minted",
            )
            assert (
                _submit_report(
                    tc,
                    sec6,
                    _make_report(
                        sid6,
                        station_name="Not Recording",
                        sent_at=t0,
                        recording_count=0,
                        expected_count=1,
                        mic_state="stopped",
                    ),
                )
                == 204
            )

            # 7. Server and ledger disagree about lifecycle (server=delivered, ledger=written).
            sid7 = ledger.generate_uuid7()
            tid7, pref7, _sec7 = _register_and_mint(tc, sid7, name="Lifecycle Mismatch")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid7,
                name="Lifecycle Mismatch",
                host="silvasonic-lifecycle-mismatch",
                timestamp=_iso(t0 - dt.timedelta(minutes=30)),
                token_id=tid7,
                token_prefix=pref7,
                token_status="minted",
            )
            r_patch = tc.patch(
                f"/api/v1/stations/{sid7}",
                json={"lifecycle": "delivered"},
                headers={"X-Silvasonic-Csrf": "1"},
            )
            assert r_patch.status_code == 200, r_patch.text

            # 8. station.duplicate open (board serial flips A -> B -> A within 15 min).
            sid8 = ledger.generate_uuid7()
            tid8, pref8, sec8 = _register_and_mint(tc, sid8, name="Duplicate Board")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid8,
                name="Duplicate Board",
                host="silvasonic-duplicate-board",
                timestamp=_iso(t0 - dt.timedelta(minutes=20)),
                token_id=tid8,
                token_prefix=pref8,
                token_status="minted",
            )
            for bser in ("BOARD-AAA", "BOARD-BBB", "BOARD-AAA"):
                clock.advance(seconds=15)
                assert (
                    _submit_report(
                        tc,
                        sec8,
                        _make_report(
                            sid8,
                            station_name="Duplicate Board",
                            sent_at=clock.now,
                            board_serial=bser,
                        ),
                    )
                    == 204
                )
            # Run watch judge pass so real fleet app raises station.duplicate alert.
            asyncio.run(app.state.watch.judge_once())
            active_alerts = tc.get(f"/api/v1/alerts?state=active&station_id={sid8}").json()["items"]
            assert any(a["code"] == "station.duplicate" for a in active_alerts), active_alerts

            report = lifecycle.inspect_batch_status(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(tc),
                now=clock.now,
            )
            by_name = {r.name: r for r in report.stations}
            assert report.exit_code == lifecycle.EXIT_ATTENTION

            # Verify each station has ONE single-line action with an existing provision.py command.
            valid_cmds = (
                "provision.py write",
                "provision.py enrol",
                "provision.py replace",
                "provision.py deliver",
                "provision.py retire",
                "provision.py status",
            )
            for name in names:
                act = by_name[name].action
                assert act is not None and "\n" not in act, (name, act)
                assert any(cmd in act for cmd in valid_cmds), (name, act)

            assert "provision.py enrol" in (by_name["Pending Token"].action or "")
            assert "provision.py write" in (by_name["Interrupted Write"].action or "")
            assert "provision.py replace" in (by_name["Unfinished Replace"].action or "")
            assert "provision.py enrol" in (by_name["Open Revocation"].action or "")

            # Bootloader MUST be named first, then power, network, microphone (§2.6, R2).
            bl_action = (by_name["Silent Bootloader"].action or "").lower()
            pos_bl = bl_action.index("bootloader")
            pos_pw = bl_action.index("power")
            pos_nw = bl_action.index("network")
            pos_mc = bl_action.index("microphone")
            assert pos_bl < pos_pw < pos_nw < pos_mc, bl_action

            assert "not recording" in (by_name["Not Recording"].action or "").lower()
            assert "provision.py deliver" in (by_name["Lifecycle Mismatch"].action or "")
            assert "station.duplicate" in (by_name["Duplicate Board"].action or "").lower()
            assert by_name["Duplicate Board"].duplicate_alert_active is True


class TestStatusServerErrorsAndReadOnlyR3R4R5:
    """R3 (unreachable/auth), R4 (read-only, no lock wait, torn tail), R5 (exit codes & JSON)."""

    @pytest.mark.parametrize("failure_kind", ["unreachable", "auth_401", "auth_403"])
    def test_r3_server_unreachable_or_auth_refused_shows_ledger_and_never_says_not_seen(
        self, tmp_path: Path, failure_kind: str
    ) -> None:
        from _provision import fleet_client, ledger, lifecycle

        t0 = dt.datetime(2027, 3, 1, 12, 0, 0, tzinfo=dt.UTC)
        batch = _write_batch_toml(tmp_path / "r3.toml", station_names=("Alpha", "Beta"))
        sid_a = ledger.generate_uuid7()
        _append_ledger_event(
            batch,
            event="written",
            station_id=sid_a,
            name="Alpha",
            host="silvasonic-alpha",
            timestamp=_iso(t0 - dt.timedelta(hours=2)),
            token_id=str(uuid.uuid4()),
            token_prefix="sft_abcd",
            token_status="minted",
        )

        def _failing_transport(
            _m: str, _u: str, _h: Mapping[str, str], _b: bytes | None, _t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            if failure_kind == "unreachable":
                raise fleet_client.FleetUnavailableError("connection refused")
            status = 401 if failure_kind == "auth_401" else 403
            return status, {}, json.dumps({"detail": "login required"}).encode("utf-8")

        report = lifecycle.inspect_batch_status(
            batch,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_failing_transport,
            now=t0,
        )
        text = lifecycle.format_status_report(report)

        assert report.server_queried is False
        assert report.exit_code == lifecycle.EXIT_SERVER_UNAVAILABLE
        assert report.exit_code != lifecycle.EXIT_OK
        assert report.exit_code != lifecycle.EXIT_ATTENTION
        assert report.stations[0].written is True
        assert report.stations[0].token_status == "on_medium"
        assert report.stations[1].written is False
        # Never claim "not seen", "never", or "bootloader" about an unqueried station.
        lower = text.lower()
        assert "not seen" not in lower, text
        assert "bootloader" not in lower, text
        assert (
            "unavailable" in lower
            or "unreachable" in lower
            or "login" in lower
            or "refused" in lower
        )

    def test_r4_status_is_strictly_readonly_does_not_wait_for_write_lock_and_copes_with_torn_tail(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 3, 1, 10, 0, 0, tzinfo=dt.UTC)
        batch = _write_batch_toml(tmp_path / "r4.toml", station_names=("Alpha", "Beta"))
        sid_a = ledger.generate_uuid7()
        tid_a, pref_a, sec_a = _register_and_mint(real_fleet_client, sid_a, name="Alpha")
        _append_ledger_event(
            batch,
            event="written",
            station_id=sid_a,
            name="Alpha",
            host="silvasonic-alpha",
            timestamp=_iso(t0 - dt.timedelta(minutes=2)),
            token_id=tid_a,
            token_prefix=pref_a,
            token_status="minted",
        )
        assert (
            _submit_report(
                real_fleet_client,
                sec_a,
                _make_report(sid_a, station_name="Alpha", sent_at=t0),
            )
            == 204
        )

        # Append a half-written JSON line at the end of the ledger (no trailing newline).
        lp = ledger.ledger_path_for_batch(batch)
        with lp.open("ab") as f:
            f.write(b'{"schema_version":1,"event":"started","name":"Be')
        bytes_before = lp.read_bytes()

        # Start a second OS process holding the exclusive ledger flock (concurrent write).
        ready_file = tmp_path / "lock_held"
        release_file = tmp_path / "lock_release"
        lock_script = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(PROVISION_DIR)!r})
from _provision import ledger

with ledger._exclusive_ledger_lock(Path({str(lp)!r})):
    Path({str(ready_file)!r}).write_text("locked", encoding="ascii")
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and not Path({str(release_file)!r}).exists():
        time.sleep(0.05)
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", lock_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        methods_seen: list[str] = []
        base_tr = _asgi_transport(real_fleet_client)

        def _spy_tr(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, timeout: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            methods_seen.append(m)
            return base_tr(m, u, h, b, timeout)

        try:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and not ready_file.exists():
                time.sleep(0.02)
            assert ready_file.exists(), "lock holder did not start"

            # Must complete without blocking on the lock AND cope with the half-written tail!
            report = lifecycle.inspect_batch_status(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_spy_tr,
                now=t0,
            )
        finally:
            release_file.write_text("go", encoding="ascii")
            _out, err = proc.communicate(timeout=15)
            assert proc.returncode == 0, err

        assert lp.read_bytes() == bytes_before, "status modified the ledger file!"
        assert methods_seen and all(m == "GET" for m in methods_seen), methods_seen
        assert report.ledger_tail_warning is not None
        assert report.stations[0].name == "Alpha"
        assert report.stations[0].written is True
        assert report.stations[0].recording is True
        assert report.exit_code == lifecycle.EXIT_ATTENTION

    def test_r5_exit_code_0_when_all_healthy_and_json_has_utc_rfc3339_and_stable_keys(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import provision as provision_cli
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 3, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "r5.toml", station_names=("Healthy One",))
            sid = ledger.generate_uuid7()
            tid, pref, sec = _register_and_mint(tc, sid, name="Healthy One")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid,
                name="Healthy One",
                host="silvasonic-healthy-one",
                timestamp="2027-03-01T09:50:00Z",
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            assert (
                _submit_report(
                    tc,
                    sec,
                    _make_report(
                        sid,
                        station_name="Healthy One",
                        sent_at=t0,
                        version="0.14.0",
                        slot_booted="b",
                        slot_accepted=True,
                    ),
                )
                == 204
            )

            orig = lifecycle.inspect_batch_status

            def _injected(*a: Any, **k: Any) -> Any:
                k["fleet_transport"] = _asgi_transport(tc)
                k["now"] = t0
                return orig(*a, **k)

            monkeypatch.setattr(lifecycle, "inspect_batch_status", _injected)
            capsys.readouterr()
            rc = provision_cli.main(
                ["status", str(batch), "--fleet-admin-url", ADMIN_URL, "--json"]
            )
            out = capsys.readouterr().out
            assert rc == 0
            doc = json.loads(out)
            assert doc["ok"] is True
            assert doc["exit_code"] == 0
            assert doc["checked_at"] == "2027-03-01T10:00:00Z"
            assert doc["server_queried"] is True
            assert len(doc["stations"]) == 1
            st = doc["stations"][0]
            assert st["name"] == "Healthy One"
            assert st["written"] is True
            assert st["written_at"] == "2027-03-01T09:50:00Z"
            assert st["last_seen_at"] == "2027-03-01T10:00:00Z"
            assert st["token_status"] == "on_medium"
            assert st["lifecycle"] == "prepared"
            assert st["recording"] is True
            assert st["version"] == "0.14.0"
            assert st["slot"] == "b"
            assert st["slot_accepted"] is True
            assert st["needs_attention"] is False
            assert st["action"] is None


class _MemoryOutbox:
    """In-memory Notifier matching ``silvasonic.fleet.notify.Notifier`` for N11."""

    def __init__(self) -> None:
        self.channels = ["memory"]
        self.messages: list[Any] = []

    async def send(self, message: Any) -> None:
        self.messages.append(message)

    def take(self) -> list[Any]:
        items = list(self.messages)
        self.messages.clear()
        return items


class TestDeliverCommandR6ToR9AndN11:
    """R6-R9, R14 (deliver claims), and R16 (N11 ten-station lifecycle alarm test)."""

    def test_r6_r7_deliver_shows_plan_asks_once_leaves_ineligible_and_unseen_override_warns(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 3, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(
                tmp_path / "deliver.toml",
                station_names=("Ready One", "Never Seen", "Not Recording", "Pending Token"),
            )
            # 1. Ready One: written, minted, reported recording, then switched off > 5 min.
            sid1 = ledger.generate_uuid7()
            tid1, pref1, sec1 = _register_and_mint(tc, sid1, name="Ready One")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid1,
                name="Ready One",
                host="silvasonic-ready-one",
                timestamp=_iso(t0),
                token_id=tid1,
                token_prefix=pref1,
                token_status="minted",
            )
            assert (
                _submit_report(tc, sec1, _make_report(sid1, station_name="Ready One", sent_at=t0))
                == 204
            )

            # 2. Never Seen: written, minted, registered prepared, never reported.
            sid2 = ledger.generate_uuid7()
            tid2, pref2, _sec2 = _register_and_mint(tc, sid2, name="Never Seen")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid2,
                name="Never Seen",
                host="silvasonic-never-seen",
                timestamp=_iso(t0),
                token_id=tid2,
                token_prefix=pref2,
                token_status="minted",
            )

            # 3. Not Recording: written, minted, reported 0/1 recording.
            sid3 = ledger.generate_uuid7()
            tid3, pref3, sec3 = _register_and_mint(tc, sid3, name="Not Recording")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid3,
                name="Not Recording",
                host="silvasonic-not-recording",
                timestamp=_iso(t0),
                token_id=tid3,
                token_prefix=pref3,
                token_status="minted",
            )
            assert (
                _submit_report(
                    tc,
                    sec3,
                    _make_report(
                        sid3,
                        station_name="Not Recording",
                        sent_at=t0,
                        recording_count=0,
                        expected_count=1,
                        mic_state="stopped",
                    ),
                )
                == 204
            )

            # 4. Pending Token: written offline, token pending.
            sid4 = ledger.generate_uuid7()
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid4,
                name="Pending Token",
                host="silvasonic-pending-token",
                timestamp=_iso(t0),
                token_status="pending",
            )

            # Advance 6 minutes so Ready One is past the 5-minute quiet period.
            clock.advance(minutes=6)

            # Decline first -> nothing changes at server or ledger.
            prompts_declined: list[str] = []
            with pytest.raises(lifecycle.LifecycleError, match="cancel"):
                lifecycle.deliver_batch(
                    batch,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_asgi_transport(tc),
                    confirm_fn=lambda p: (prompts_declined.append(p), "n")[1],
                    now=clock.now,
                )
            assert len(prompts_declined) == 1
            assert tc.get(f"/api/v1/stations/{sid1}").json()["lifecycle"] == "prepared"
            lp = ledger.ledger_path_for_batch(batch)
            assert not any(ev.event == "delivered" for ev in ledger.read_ledger(lp))

            # Confirm batch-wide deliver -> Ready One goes; other 3 stay behind with reasons.
            prompts: list[str] = []
            res = lifecycle.deliver_batch(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(tc),
                confirm_fn=lambda p: (prompts.append(p), "y")[1],
                now=clock.now,
            )
            assert len(prompts) == 1
            plan_text = prompts[0].lower()
            assert "ready one" in plan_text
            assert "never seen" in plan_text
            assert "not recording" in plan_text
            assert "pending token" in plan_text

            by_name = {o.name: o for o in res.outcomes}
            assert by_name["Ready One"].status == "delivered"
            assert by_name["Ready One"].ledger_appended is True
            assert by_name["Never Seen"].status == "stayed_behind"
            assert "never seen" in (by_name["Never Seen"].reason or "").lower()
            assert by_name["Not Recording"].status == "stayed_behind"
            assert "record" in (by_name["Not Recording"].reason or "").lower()
            assert by_name["Pending Token"].status == "stayed_behind"
            assert "pending" in (by_name["Pending Token"].reason or "").lower()
            assert res.exit_code == lifecycle.EXIT_ATTENTION

            assert tc.get(f"/api/v1/stations/{sid1}").json()["lifecycle"] == "delivered"
            assert tc.get(f"/api/v1/stations/{sid2}").json()["lifecycle"] == "prepared"
            assert tc.get(f"/api/v1/stations/{sid3}").json()["lifecycle"] == "prepared"

            # --unseen without --station is refused.
            with pytest.raises(lifecycle.LifecycleError, match="--station"):
                lifecycle.deliver_batch(
                    batch,
                    unseen=True,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_asgi_transport(tc),
                    confirm_fn=lambda _p: "y",
                    now=clock.now,
                )

            # --station "Never Seen" --unseen delivers anyway after warning about first alarm.
            unseen_prompts: list[str] = []
            unseen_msgs: list[str] = []
            res_u = lifecycle.deliver_batch(
                batch,
                station_name="Never Seen",
                unseen=True,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(tc),
                confirm_fn=lambda p: (unseen_prompts.append(p), "y")[1],
                progress_fn=unseen_msgs.append,
                now=clock.now,
            )
            assert res_u.exit_code == lifecycle.EXIT_OK
            combined_u = "\n".join([*unseen_prompts, *unseen_msgs]).lower()
            assert "first alarm" in combined_u and "first report" in combined_u, combined_u
            assert tc.get(f"/api/v1/stations/{sid2}").json()["lifecycle"] == "delivered"

    def test_r8_recently_reported_station_refused_others_continue_and_exit_code_partial(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 3, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(
                tmp_path / "r8.toml",
                station_names=("Still On", "Switched Off"),
            )
            sid_on = ledger.generate_uuid7()
            tid_on, pref_on, sec_on = _register_and_mint(tc, sid_on, name="Still On")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_on,
                name="Still On",
                host="silvasonic-still-on",
                timestamp=_iso(t0),
                token_id=tid_on,
                token_prefix=pref_on,
                token_status="minted",
            )
            sid_off = ledger.generate_uuid7()
            tid_off, pref_off, sec_off = _register_and_mint(tc, sid_off, name="Switched Off")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_off,
                name="Switched Off",
                host="silvasonic-switched-off",
                timestamp=_iso(t0),
                token_id=tid_off,
                token_prefix=pref_off,
                token_status="minted",
            )

            # Switched Off reports at t0; Still On at t0+4m; deliver runs at t0+6m.
            assert (
                _submit_report(
                    tc, sec_off, _make_report(sid_off, station_name="Switched Off", sent_at=t0)
                )
                == 204
            )
            clock.advance(minutes=4)
            assert (
                _submit_report(
                    tc, sec_on, _make_report(sid_on, station_name="Still On", sent_at=clock.now)
                )
                == 204
            )
            clock.advance(minutes=2)

            msgs: list[str] = []
            res = lifecycle.deliver_batch(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(tc),
                confirm_fn=lambda _p: "y",
                progress_fn=msgs.append,
                now=clock.now,
            )
            text = lifecycle.format_deliver_result(res)
            by_name = {o.name: o for o in res.outcomes}

            assert by_name["Still On"].status == "recently_reported"
            assert "still switched on: switch it off, wait five minutes" in (
                (by_name["Still On"].reason or "").lower()
            )
            assert "still switched on: switch it off, wait five minutes" in text.lower()
            assert by_name["Switched Off"].status == "delivered"
            assert res.exit_code == lifecycle.EXIT_ATTENTION

            assert tc.get(f"/api/v1/stations/{sid_on}").json()["lifecycle"] == "prepared"
            assert tc.get(f"/api/v1/stations/{sid_off}").json()["lifecycle"] == "delivered"

    @pytest.mark.parametrize("fault", ["lost_answer", "kill_between"])
    def test_r9_deliver_is_repeatable_and_heals_lost_answer_or_kill_with_one_ledger_line(
        self, tmp_path: Path, fault: str
    ) -> None:
        from _provision import fleet_client, ledger, lifecycle

        t0 = dt.datetime(2027, 3, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "r9.toml", station_names=("Heal Me",))
            sid = ledger.generate_uuid7()
            tid, pref, sec = _register_and_mint(tc, sid, name="Heal Me")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid,
                name="Heal Me",
                host="silvasonic-heal-me",
                timestamp=_iso(t0),
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            assert (
                _submit_report(tc, sec, _make_report(sid, station_name="Heal Me", sent_at=t0))
                == 204
            )
            clock.advance(minutes=6)
            lp = ledger.ledger_path_for_batch(batch)
            real_tr = _asgi_transport(tc)

            if fault == "lost_answer":

                def _lose_patch(
                    m: str, u: str, h: Mapping[str, str], b: bytes | None, timeout: float
                ) -> tuple[int, Mapping[str, str], bytes]:
                    r = real_tr(m, u, h, b, timeout)
                    if m == "PATCH":
                        raise fleet_client.FleetUnavailableError("connection reset after PATCH")
                    return r

                res1 = lifecycle.deliver_batch(
                    batch,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_lose_patch,
                    confirm_fn=lambda _p: "y",
                    now=clock.now,
                )
                assert res1.exit_code != 0
            else:

                class _SimulatedKill(BaseException):
                    pass

                with pytest.raises(_SimulatedKill):
                    lifecycle.deliver_batch(
                        batch,
                        fleet_admin_url=ADMIN_URL,
                        fleet_transport=real_tr,
                        confirm_fn=lambda _p: "y",
                        now=clock.now,
                        _after_server_patch_hook=lambda _name: (_ for _ in ()).throw(
                            _SimulatedKill("killed after PATCH before ledger")
                        ),
                    )

            # Server is already delivered, ledger does NOT have `delivered` yet.
            assert tc.get(f"/api/v1/stations/{sid}").json()["lifecycle"] == "delivered"
            assert [ev.event for ev in ledger.read_ledger(lp)] == ["written"]

            # Next run heals the ledger with exactly one `delivered` line.
            res2 = lifecycle.deliver_batch(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=real_tr,
                confirm_fn=lambda _p: "y",
                now=clock.now,
            )
            assert res2.exit_code == lifecycle.EXIT_OK
            assert res2.outcomes[0].status == "healed_ledger"
            assert [ev.event for ev in ledger.read_ledger(lp)].count("delivered") == 1

            # Third run (and again after station enters `reporting`): no error, still 1 line.
            res3 = lifecycle.deliver_batch(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=real_tr,
                confirm_fn=lambda _p: pytest.fail("no confirmation needed when already delivered"),
                now=clock.now,
            )
            assert res3.exit_code == lifecycle.EXIT_OK
            assert res3.outcomes[0].status == "already_delivered"
            assert [ev.event for ev in ledger.read_ledger(lp)].count("delivered") == 1

            # Station reports in the field -> `reporting`; deliver again is still no error, 1 line.
            clock.advance(minutes=1)
            assert (
                _submit_report(
                    tc, sec, _make_report(sid, station_name="Heal Me", sent_at=clock.now)
                )
                == 204
            )
            assert tc.get(f"/api/v1/stations/{sid}").json()["lifecycle"] == "reporting"
            res4 = lifecycle.deliver_batch(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=real_tr,
                confirm_fn=lambda _p: pytest.fail("no confirmation needed when already reporting"),
                now=clock.now,
            )
            assert res4.exit_code == lifecycle.EXIT_OK
            assert res4.outcomes[0].status == "already_delivered"
            assert [ev.event for ev in ledger.read_ledger(lp)].count("delivered") == 1

    def test_r16_n11_ten_stations_bench_deliver_silent_no_alarm_then_one_left_off_one_alarm(
        self, tmp_path: Path
    ) -> None:
        """R16 / N11: 10 stations bench -> deliver -> silent (0 alarms) -> field -> 1 off."""
        import asyncio

        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 4, 1, 8, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        outbox = _MemoryOutbox()
        app, tc = _make_fleet_app_and_client(tmp_path, clock=clock, notifier=outbox)
        with tc:
            names = tuple(f"Station {i:02d}" for i in range(1, 11))
            batch = _write_batch_toml(tmp_path / "n11.toml", station_names=names)
            stations: list[tuple[str, str, str]] = []  # (name, sid, secret)
            for name in names:
                sid = ledger.generate_uuid7()
                tid, pref, sec = _register_and_mint(tc, sid, name=name)
                _append_ledger_event(
                    batch,
                    event="written",
                    station_id=sid,
                    name=name,
                    host=f"silvasonic-{name.lower().replace(' ', '-')}",
                    timestamp=_iso(t0),
                    token_id=tid,
                    token_prefix=pref,
                    token_status="minted",
                )
                assert (
                    _submit_report(tc, sec, _make_report(sid, station_name=name, sent_at=t0)) == 204
                )
                stations.append((name, sid, sec))

            # Bench silence for 20 minutes while prepared -> 0 alarms.
            clock.advance(minutes=20)
            asyncio.run(app.state.watch.run_once())
            assert outbox.take() == []
            assert tc.get("/api/v1/alerts?state=active").json()["items"] == []

            # Deliver all ten via provision.py deliver_batch.
            res = lifecycle.deliver_batch(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(tc),
                confirm_fn=lambda _p: "y",
                now=clock.now,
            )
            assert res.exit_code == lifecycle.EXIT_OK
            assert all(o.status == "delivered" for o in res.outcomes)

            # Silent in transit for 2 hours after delivery -> still 0 alarms!
            clock.advance(hours=2)
            asyncio.run(app.state.watch.run_once())
            assert outbox.take() == []
            assert tc.get("/api/v1/alerts?state=active").json()["items"] == []

            # All 10 send their first field report -> all enter `reporting`.
            for name, sid, sec in stations:
                assert (
                    _submit_report(tc, sec, _make_report(sid, station_name=name, sent_at=clock.now))
                    == 204
                )
            asyncio.run(app.state.watch.run_once())
            assert outbox.take() == []

            # Over 20 min, the first 9 report every 10 min while Station 10 is left off -> 1 alarm.
            for _step in range(2):
                clock.advance(minutes=10)
                for name, sid, sec in stations[:9]:
                    assert (
                        _submit_report(
                            tc, sec, _make_report(sid, station_name=name, sent_at=clock.now)
                        )
                        == 204
                    )
            asyncio.run(app.state.watch.run_once())
            sent = outbox.take()
            active = tc.get("/api/v1/alerts?state=active").json()["items"]
            assert len(active) == 1, active
            assert active[0]["code"] == "station.silent"
            assert active[0]["station_id"] == stations[9][1]
            assert len(sent) == 1, sent


class TestRetireCommandR10ToR13:
    """R10-R13: retire confirmation, server-first order, post-retire refusals, offline, caveats."""

    def test_r10_r11_r13_retire_requires_exact_name_server_first_post_refusals_and_caveats(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger, lifecycle, writer

        from tests.unit.test_provision_enrol import (
            _enrol_child_for,
            _write_child_for,
            _write_offline_medium,
        )
        from tests.unit.test_provision_write import _disk_info_for_sparse, _make_sparse_disk

        t0 = dt.datetime(2027, 5, 1, 12, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            tr = _asgi_transport(tc)
            built, cache, batch, sec, disk_path, disk, w_res = _write_offline_medium(
                tmp_path,
                station_names=("Retire Target",),
                station_name="Retire Target",
                serial="CARD-RET-1",
                disk_name="retire.raw",
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
            )
            # Read minted token from medium and report once so last_seen is populated.
            from tests.unit.test_provision_replace import _read_token_from_medium

            token_secret = _read_token_from_medium(disk_path)
            assert (
                _submit_report(
                    tc,
                    token_secret,
                    _make_report(w_res.station_id, station_name="Retire Target", sent_at=t0),
                )
                == 204
            )
            lp = ledger.ledger_path_for_batch(batch)

            # R10: parser has no --yes / --force option and requires --station.
            import provision as provision_cli

            parser = provision_cli.build_parser()
            with pytest.raises(SystemExit):
                parser.parse_args(["retire", str(batch)])
            with pytest.raises(SystemExit):
                parser.parse_args(["retire", str(batch), "--station", "Retire Target", "--yes"])

            # R10: wrong name typed changes nothing at server or ledger.
            prompts: list[str] = []
            with pytest.raises(lifecycle.LifecycleError, match=r"mismatch|cancel|not retired"):
                lifecycle.retire_station(
                    batch,
                    station_name="Retire Target",
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=tr,
                    confirm_fn=lambda p: (prompts.append(p), "Wrong Name")[1],
                    now=clock.now,
                )
            assert len(prompts) == 1
            prompt_text = prompts[0]
            assert "Retire Target" in prompt_text
            assert w_res.station_id in prompt_text
            assert "prepared" in prompt_text
            assert _iso(t0) in prompt_text
            assert tc.get(f"/api/v1/stations/{w_res.station_id}").json()["lifecycle"] == "prepared"
            assert not any(ev.event == "retired" for ev in ledger.read_ledger(lp))

            # R11 + R13: typing exact station name retires on server first, then ledger.
            call_order: list[str] = []

            def _order_spy_tr(
                m: str, u: str, h: Mapping[str, str], b: bytes | None, timeout: float
            ) -> tuple[int, Mapping[str, str], bytes]:
                if m == "PATCH":
                    # Ledger MUST NOT have `retired` yet when PATCH is sent!
                    assert not any(ev.event == "retired" for ev in ledger.read_ledger(lp))
                    call_order.append("server_patch")
                return tr(m, u, h, b, timeout)

            res = lifecycle.retire_station(
                batch,
                station_name="Retire Target",
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_order_spy_tr,
                confirm_fn=lambda _p: "Retire Target",
                now=clock.now,
            )
            assert call_order == ["server_patch"]
            assert res.server_retired is True
            assert res.ledger_appended is True
            assert [ev.event for ev in ledger.read_ledger(lp)][-1] == "retired"
            text = lifecycle.format_retire_result(res).lower()
            # R13: output states what retire does NOT do.
            assert "wi-fi" in text and "recordings" in text, text
            assert "name stays taken" in text and "deleted" in text, text

            # R11: server refuses report (401), PUT (409), and new token (409).
            clock.advance(seconds=30)
            assert (
                _submit_report(
                    tc,
                    token_secret,
                    _make_report(w_res.station_id, station_name="Retire Target", sent_at=clock.now),
                )
                == 401
            )
            csrf = {"X-Silvasonic-Csrf": "1"}
            r_put = tc.put(
                f"/api/v1/stations/{w_res.station_id}",
                json={"name": "Retire Target", "group": "default"},
                headers=csrf,
            )
            assert r_put.status_code == 409, r_put.text
            r_tok = tc.post(
                "/api/v1/station-tokens",
                json={"name": "Retire Target", "station_id": w_res.station_id},
                headers=csrf,
            )
            assert r_tok.status_code == 409, r_tok.text

            # R11: write, enrol, replace, and deliver each refuse with their own message.
            p2 = _make_sparse_disk(tmp_path / "p2.raw")
            d2 = _disk_info_for_sparse(p2, serial="CARD-P2")
            with pytest.raises(ledger.LedgerError, match="is retired and cannot be written"):
                writer.write_station(
                    batch,
                    station_name="Retire Target",
                    device=p2,
                    keyring_path=built.keyring_path,
                    cache_dir=cache,
                    secret_command=[str(sec)],
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=tr,
                    facts_reader=lambda: [d2],
                    confirm_fn=lambda _p: "y",
                    child_runner=_write_child_for(d2),
                    _allow_sparse_file_for_tests=True,
                )
            with pytest.raises(ledger.LedgerError, match="is retired and cannot be enrolled"):
                writer.enrol_station(
                    batch,
                    station_name="Retire Target",
                    device=disk_path,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=tr,
                    facts_reader=lambda: [disk],
                    confirm_fn=lambda _p: "y",
                    enrol_child_runner=_enrol_child_for(disk),
                    _allow_sparse_file_for_tests=True,
                )
            with pytest.raises(ledger.LedgerError, match="is retired and cannot be replaced"):
                writer.replace_station(
                    batch,
                    station_name="Retire Target",
                    device=p2,
                    keyring_path=built.keyring_path,
                    cache_dir=cache,
                    secret_command=[str(sec)],
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=tr,
                    facts_reader=lambda: [d2],
                    confirm_fn=lambda _p: "y",
                    child_runner=_write_child_for(d2),
                    _allow_sparse_file_for_tests=True,
                )
            with pytest.raises(
                lifecycle.LifecycleError, match="is retired and cannot be delivered"
            ):
                lifecycle.deliver_batch(
                    batch,
                    station_name="Retire Target",
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=tr,
                    confirm_fn=lambda _p: "y",
                    now=clock.now,
                )
            disk_path.unlink(missing_ok=True)
            p2.unlink(missing_ok=True)

    def test_r11_retire_lost_answer_is_healed_by_next_run_with_one_ledger_line(
        self, tmp_path: Path
    ) -> None:
        from _provision import fleet_client, ledger, lifecycle

        t0 = dt.datetime(2027, 5, 1, 12, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "r11_heal.toml", station_names=("Lost Retire",))
            sid = ledger.generate_uuid7()
            tid, pref, _sec = _register_and_mint(tc, sid, name="Lost Retire")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid,
                name="Lost Retire",
                host="silvasonic-lost-retire",
                timestamp=_iso(t0),
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            real_tr = _asgi_transport(tc)
            lp = ledger.ledger_path_for_batch(batch)

            def _lose_patch(
                m: str, u: str, h: Mapping[str, str], b: bytes | None, timeout: float
            ) -> tuple[int, Mapping[str, str], bytes]:
                r = real_tr(m, u, h, b, timeout)
                if m == "PATCH":
                    raise fleet_client.FleetUnavailableError("connection lost after PATCH")
                return r

            with pytest.raises(fleet_client.FleetUnavailableError):
                lifecycle.retire_station(
                    batch,
                    station_name="Lost Retire",
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_lose_patch,
                    confirm_fn=lambda _p: "Lost Retire",
                    now=clock.now,
                )
            assert tc.get(f"/api/v1/stations/{sid}").json()["lifecycle"] == "retired"
            assert [ev.event for ev in ledger.read_ledger(lp)] == ["written"]

            # Next run sees server is already retired and heals ledger with 1 retired line.
            res2 = lifecycle.retire_station(
                batch,
                station_name="Lost Retire",
                fleet_admin_url=ADMIN_URL,
                fleet_transport=real_tr,
                confirm_fn=lambda _p: "Lost Retire",
                now=clock.now,
            )
            assert res2.ledger_appended is True
            assert [ev.event for ev in ledger.read_ledger(lp)].count("retired") == 1

            # Repeating retire again does not add a second retired line.
            res3 = lifecycle.retire_station(
                batch,
                station_name="Lost Retire",
                fleet_admin_url=ADMIN_URL,
                fleet_transport=real_tr,
                confirm_fn=lambda _p: pytest.fail("already retired on server and ledger"),
                now=clock.now,
            )
            assert res3.ledger_appended is False
            assert [ev.event for ev in ledger.read_ledger(lp)].count("retired") == 1

    def test_r12_retire_offline_unregistered_succeeds_and_unreachable_server_refused(
        self, tmp_path: Path
    ) -> None:
        from _provision import fleet_client, ledger, lifecycle

        t0 = dt.datetime(2027, 5, 1, 12, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(
                tmp_path / "r12.toml",
                station_names=("Offline Unenrolled", "Online Station"),
            )
            sid_off = ledger.generate_uuid7()
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_off,
                name="Offline Unenrolled",
                host="silvasonic-offline-unenrolled",
                timestamp=_iso(t0),
                token_status="pending",
            )
            sid_on = ledger.generate_uuid7()
            tid_on, pref_on, _sec_on = _register_and_mint(tc, sid_on, name="Online Station")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_on,
                name="Online Station",
                host="silvasonic-online-station",
                timestamp=_iso(t0),
                token_id=tid_on,
                token_prefix=pref_on,
                token_status="minted",
            )
            lp = ledger.ledger_path_for_batch(batch)

            # 1. Server unreachable -> refused, nothing written to ledger.
            def _down(
                _m: str, _u: str, _h: Mapping[str, str], _b: bytes | None, _t: float
            ) -> tuple[int, Mapping[str, str], bytes]:
                raise fleet_client.FleetUnavailableError("connection refused")

            before_bytes = lp.read_bytes()
            with pytest.raises(fleet_client.FleetUnavailableError):
                lifecycle.retire_station(
                    batch,
                    station_name="Online Station",
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_down,
                    confirm_fn=lambda _p: pytest.fail("must refuse before prompt when down"),
                    now=clock.now,
                )
            assert lp.read_bytes() == before_bytes

            # 2. Server reachable, station 404 -> retires in ledger, notes nothing at server.
            res = lifecycle.retire_station(
                batch,
                station_name="Offline Unenrolled",
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(tc),
                confirm_fn=lambda _p: "Offline Unenrolled",
                now=clock.now,
            )
            assert res.server_existed is False
            assert res.ledger_appended is True
            text = lifecycle.format_retire_result(res).lower()
            assert "nothing" in text and "server" in text, text
            off_events = [ev for ev in ledger.read_ledger(lp) if ev.name == "Offline Unenrolled"]
            assert off_events[-1].event == "retired"


class TestConcurrencyClaimsR14:
    """R14: claims of write hold for deliver/retire; two processes never change one station."""

    @pytest.mark.parametrize("holder_cmd", ["write", "deliver", "retire"])
    def test_r14_two_processes_never_change_same_station(
        self, tmp_path: Path, holder_cmd: str
    ) -> None:
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 5, 1, 12, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "r14.toml", station_names=("Shared One",))
            sid = ledger.generate_uuid7()
            tid, pref, sec = _register_and_mint(tc, sid, name="Shared One")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid,
                name="Shared One",
                host="silvasonic-shared-one",
                timestamp=_iso(t0),
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            assert (
                _submit_report(tc, sec, _make_report(sid, station_name="Shared One", sent_at=t0))
                == 204
            )
            clock.advance(minutes=6)
            lp = ledger.ledger_path_for_batch(batch)
            ready_file = tmp_path / "claim_ready"
            release_file = tmp_path / "claim_release"

            # Process 1 holds the real claim via ledger/lifecycle for the chosen command.
            holder_script = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(PROVISION_DIR)!r})
from _provision import ledger

lp = Path({str(lp)!r})
if {holder_cmd!r} == "write":
    ledger.reserve_station_for_replace(
        lp, batch_id="bench-2027", candidates=[("Shared One", "silvasonic-shared-one")],
        station_name="Shared One",
    )
elif {holder_cmd!r} == "deliver":
    ledger.reserve_stations_for_deliver(
        lp, batch_id="bench-2027", station_names=["Shared One"],
        station_ids={{"Shared One": {sid!r}}},
    )
else:
    ledger.reserve_station_for_retire(
        lp, batch_id="bench-2027", candidates=[("Shared One", "silvasonic-shared-one")],
        station_name="Shared One",
    )
Path({str(ready_file)!r}).write_text("ready", encoding="ascii")
deadline = time.monotonic() + 30.0
while time.monotonic() < deadline and not Path({str(release_file)!r}).exists():
    time.sleep(0.05)
ledger.release_station_reservation(lp, "Shared One")
"""
            proc = subprocess.Popen(
                [sys.executable, "-c", holder_script],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline and not ready_file.exists():
                    time.sleep(0.02)
                assert ready_file.exists(), "holder process did not acquire claim"

                tr = _asgi_transport(tc)
                # Process 2 attempting deliver, retire, replace, and enrol is refused!
                with pytest.raises(ledger.LedgerError, match="active claim held by live process"):
                    lifecycle.deliver_batch(
                        batch,
                        fleet_admin_url=ADMIN_URL,
                        fleet_transport=tr,
                        confirm_fn=lambda _p: pytest.fail("must not confirm while claimed"),
                        now=clock.now,
                    )
                with pytest.raises(ledger.LedgerError, match="active claim held by live process"):
                    lifecycle.retire_station(
                        batch,
                        station_name="Shared One",
                        fleet_admin_url=ADMIN_URL,
                        fleet_transport=tr,
                        confirm_fn=lambda _p: pytest.fail("must not confirm while claimed"),
                        now=clock.now,
                    )
                with pytest.raises(ledger.LedgerError, match="active claim held by live process"):
                    ledger.reserve_station_for_replace(
                        lp,
                        batch_id="bench-2027",
                        candidates=[("Shared One", "silvasonic-shared-one")],
                        station_name="Shared One",
                    )
            finally:
                release_file.write_text("go", encoding="ascii")
                _out, err = proc.communicate(timeout=15)
                assert proc.returncode == 0, err

    @pytest.mark.parametrize("holder_cmd", ["deliver", "retire"])
    def test_r14_both_sides_real_commands_never_change_same_station(
        self, tmp_path: Path, holder_cmd: str
    ) -> None:
        """R14: real deliver_batch / retire_station running in process 1 blocks process 2."""
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 5, 1, 12, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "r14_real.toml", station_names=("Two Sides",))
            sid = ledger.generate_uuid7()
            tid, pref, sec = _register_and_mint(tc, sid, name="Two Sides")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid,
                name="Two Sides",
                host="silvasonic-two-sides",
                timestamp=_iso(t0),
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            assert (
                _submit_report(tc, sec, _make_report(sid, station_name="Two Sides", sent_at=t0))
                == 204
            )
            clock.advance(minutes=6)

            ready_file = tmp_path / "cmd_ready"
            release_file = tmp_path / "cmd_release"
            station_doc = tc.get(f"/api/v1/stations/{sid}").json()

            # Process 1 runs the REAL lifecycle command and pauses inside confirm_fn while holding
            # the station claim, then declines cleanly when released.
            cmd_holder = f"""
import datetime as dt, json, sys, time
from pathlib import Path
sys.path.insert(0, {str(PROVISION_DIR)!r})
from _provision import lifecycle

doc = json.loads({json.dumps(station_doc)!r})

def _tr(m, u, h, b, timeout):
    if m == "GET" and "/stations?" in u:
        return 200, {{}}, json.dumps({{"items": [doc], "next_cursor": None}}).encode("utf-8")
    if m == "GET" and "/stations/" in u:
        return 200, {{}}, json.dumps(doc).encode("utf-8")
    return 500, {{}}, b"{{}}"

def _confirm(_prompt):
    Path({str(ready_file)!r}).write_text("ready", encoding="ascii")
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and not Path({str(release_file)!r}).exists():
        time.sleep(0.05)
    return "no-cancel"

try:
    if {holder_cmd!r} == "deliver":
        lifecycle.deliver_batch(
            Path({str(batch)!r}),
            fleet_admin_url={ADMIN_URL!r},
            fleet_transport=_tr,
            confirm_fn=_confirm,
            now=dt.datetime(2027, 5, 1, 12, 6, 0, tzinfo=dt.UTC),
        )
    else:
        lifecycle.retire_station(
            Path({str(batch)!r}),
            station_name="Two Sides",
            fleet_admin_url={ADMIN_URL!r},
            fleet_transport=_tr,
            confirm_fn=_confirm,
            now=dt.datetime(2027, 5, 1, 12, 6, 0, tzinfo=dt.UTC),
        )
except lifecycle.LifecycleError:
    pass
"""
            proc = subprocess.Popen(
                [sys.executable, "-c", cmd_holder],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline and not ready_file.exists():
                    time.sleep(0.02)
                assert ready_file.exists(), "command holder did not reach confirm_fn"

                tr = _asgi_transport(tc)
                with pytest.raises(ledger.LedgerError, match="active claim held by live process"):
                    lifecycle.deliver_batch(
                        batch,
                        fleet_admin_url=ADMIN_URL,
                        fleet_transport=tr,
                        confirm_fn=lambda _p: pytest.fail("must not prompt while claimed"),
                        now=clock.now,
                    )
                with pytest.raises(ledger.LedgerError, match="active claim held by live process"):
                    lifecycle.retire_station(
                        batch,
                        station_name="Two Sides",
                        fleet_admin_url=ADMIN_URL,
                        fleet_transport=tr,
                        confirm_fn=lambda _p: pytest.fail("must not prompt while claimed"),
                        now=clock.now,
                    )
            finally:
                release_file.write_text("go", encoding="ascii")
                _out, err = proc.communicate(timeout=15)
                assert proc.returncode == 0, err


class TestReplacedUnseenAndDocsR2R13R17R21:
    """R2 (unseen since replaced), R13 (retire caveats in guide), R17 (--help & AS-IS), R21 (L4)."""

    def test_r2_replaced_more_than_ten_minutes_ago_with_only_old_report_triggers_bootloader(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 5, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "rep_bl.toml", station_names=("Replaced Silent",))
            sid = ledger.generate_uuid7()
            tid, pref, sec = _register_and_mint(tc, sid, name="Replaced Silent")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid,
                name="Replaced Silent",
                host="silvasonic-replaced-silent",
                timestamp=_iso(t0),
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            # Old medium reported at t0 + 2 min.
            clock.advance(minutes=2)
            assert (
                _submit_report(
                    tc, sec, _make_report(sid, station_name="Replaced Silent", sent_at=clock.now)
                )
                == 204
            )
            # Replaced at t0 + 10 min; now is t0 + 21 min (> 10 min since replaced, no new report).
            clock.advance(minutes=8)
            _append_ledger_event(
                batch,
                event="replaced",
                station_id=sid,
                name="Replaced Silent",
                host="silvasonic-replaced-silent",
                timestamp=_iso(clock.now),
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            clock.advance(minutes=11)

            report = lifecycle.inspect_batch_status(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(tc),
                now=clock.now,
            )
            row = report.stations[0]
            assert row.needs_attention is True
            act = (row.action or "").lower()
            assert (
                act.index("bootloader")
                < act.index("power")
                < act.index("network")
                < act.index("microphone")
            ), act

    def test_r17_cli_help_names_all_seven_commands_and_guide_is_as_is_with_r13_r21(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(PROVISION_DIR / "provision.py"), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        for cmd in ("check", "write", "enrol", "replace", "status", "deliver", "retire"):
            assert cmd in proc.stdout, f"{cmd!r} missing from --help"

        guide = (REPO_ROOT / "docs" / "deployment" / "provisioning.md").read_text(encoding="utf-8")
        # No heading with TO-BE may remain for any command that exists.
        for line in guide.splitlines():
            if line.startswith("#") and "TO-BE" in line:
                lower = line.lower()
                for cmd in ("check", "write", "enrol", "replace", "status", "deliver", "retire"):
                    assert cmd not in lower, (
                        f"existing command {cmd!r} still under TO-BE heading: {line}"
                    )
                assert "lifecycle" not in lower or "console" in lower, (
                    f"batch lifecycle commands still under TO-BE heading: {line}"
                )

        # R17: status, deliver, retire documented as AS-IS.
        assert "provision.py status" in guide
        assert "provision.py deliver" in guide
        assert "provision.py retire" in guide
        assert "TO-BE, ND4" not in guide

        # R13: guide states what retire does NOT do (Wi-Fi key, recordings, name stays taken).
        lower_guide = guide.lower()
        assert "wi-fi" in lower_guide and "recordings" in lower_guide
        assert "stays taken" in lower_guide and "deleted" in lower_guide

        # R21 (L4): guide clearly says which refusals of a mounted medium come after registration.
        assert "after the station" in lower_guide or "after registration" in lower_guide
        assert (
            "strict medium and ledger refusals (nothing written and nothing registered)"
            not in lower_guide
        )


class TestReview1FindingsM2M3M4:
    """Review 1 medium findings: M2 (stale plan vs claim), M3 (unseen replace), M4 (claim loss)."""

    def test_m2_deliver_does_not_overwrite_with_stale_medium_when_replace_finishes_mid_list(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 6, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "m2_rep.toml", station_names=("Race Replace",))
            sid = ledger.generate_uuid7()
            tid_old, pref_old, sec_old = _register_and_mint(tc, sid, name="Race Replace")
            old_guid = str(uuid.uuid4())
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid,
                name="Race Replace",
                host="silvasonic-race-replace",
                timestamp=_iso(t0),
                token_id=tid_old,
                token_prefix=pref_old,
                token_status="minted",
                serial="OLD-SER",
                gpt_guid=old_guid,
            )
            assert (
                _submit_report(
                    tc, sec_old, _make_report(sid, station_name="Race Replace", sent_at=t0)
                )
                == 204
            )
            clock.advance(minutes=6)
            lp = ledger.ledger_path_for_batch(batch)
            real_tr = _asgi_transport(tc)
            new_guid = str(uuid.uuid4())
            new_tid = str(uuid.uuid4())
            raced = {"done": False}

            def _racing_replace_tr(
                m: str, u: str, h: Mapping[str, str], b: bytes | None, timeout: float
            ) -> tuple[int, Mapping[str, str], bytes]:
                resp = real_tr(m, u, h, b, timeout)
                if not raced["done"] and m == "GET" and "/stations?" in u:
                    raced["done"] = True
                    # Concurrent `replace` completes while deliver is fetching /stations.
                    _append_ledger_event(
                        batch,
                        event="replaced",
                        station_id=sid,
                        name="Race Replace",
                        host="silvasonic-race-replace",
                        timestamp=_iso(clock.now - dt.timedelta(minutes=1)),
                        token_id=new_tid,
                        token_prefix="sft_new1",
                        token_status="minted",
                        serial="NEW-SER",
                        gpt_guid=new_guid,
                    )
                return resp

            res = lifecycle.deliver_batch(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_racing_replace_tr,
                confirm_fn=lambda _p: "y",
                now=clock.now,
            )
            events = ledger.read_ledger(lp)
            # Must NOT have appended a `delivered` line carrying the stale old medium/token!
            for ev in events:
                if ev.event == "delivered":
                    assert ev.token_id == new_tid
                    assert ev.medium is not None and ev.medium.gpt_guid == new_guid
            assert res.outcomes[0].status == "stayed_behind"
            assert events[-1].event == "replaced"
            assert events[-1].medium is not None and events[-1].medium.gpt_guid == new_guid

    def test_m2_deliver_never_appends_delivered_after_retired_when_retire_finishes_mid_list(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 6, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "m2_ret.toml", station_names=("Race Retire",))
            sid = ledger.generate_uuid7()
            tid, pref, _sec = _register_and_mint(tc, sid, name="Race Retire")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid,
                name="Race Retire",
                host="silvasonic-race-retire",
                timestamp=_iso(t0),
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            # Server is already delivered (so deliver initially plans to heal ledger).
            csrf = {"X-Silvasonic-Csrf": "1"}
            assert (
                tc.patch(
                    f"/api/v1/stations/{sid}", json={"lifecycle": "delivered"}, headers=csrf
                ).status_code
                == 200
            )
            lp = ledger.ledger_path_for_batch(batch)
            real_tr = _asgi_transport(tc)
            raced = {"done": False}

            def _racing_retire_tr(
                m: str, u: str, h: Mapping[str, str], b: bytes | None, timeout: float
            ) -> tuple[int, Mapping[str, str], bytes]:
                resp = real_tr(m, u, h, b, timeout)
                if not raced["done"] and m == "GET" and "/stations?" in u:
                    raced["done"] = True
                    # Concurrent `retire` completes while deliver is fetching /stations.
                    assert (
                        tc.patch(
                            f"/api/v1/stations/{sid}", json={"lifecycle": "retired"}, headers=csrf
                        ).status_code
                        == 200
                    )
                    ledger.record_retired(
                        lp,
                        batch_id="bench-2027",
                        station_id=sid,
                        name="Race Retire",
                        host="silvasonic-race-retire",
                        timestamp=_iso(clock.now),
                    )
                return resp

            lifecycle.deliver_batch(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_racing_retire_tr,
                confirm_fn=lambda _p: "y",
                now=clock.now,
            )
            evs = [ev.event for ev in ledger.read_ledger(lp)]
            assert evs[-1] == "retired", f"delivered appended after retired: {evs}"
            assert "delivered" not in evs, evs

            # Also verify ledger.record_delivered itself refuses to append after retired.
            with pytest.raises(ledger.LedgerError, match="retired"):
                ledger.record_delivered(
                    lp,
                    batch_id="bench-2027",
                    station_id=sid,
                    name="Race Retire",
                    host="silvasonic-race-retire",
                )

    def test_m3_deliver_keeps_unseen_replacement_medium_behind_and_unseen_override_warns(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 6, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "m3.toml", station_names=("Replaced Unseen",))
            sid = ledger.generate_uuid7()
            tid, pref, sec = _register_and_mint(tc, sid, name="Replaced Unseen")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid,
                name="Replaced Unseen",
                host="silvasonic-replaced-unseen",
                timestamp=_iso(t0),
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            clock.advance(minutes=2)
            assert (
                _submit_report(
                    tc, sec, _make_report(sid, station_name="Replaced Unseen", sent_at=clock.now)
                )
                == 204
            )
            clock.advance(minutes=8)
            _append_ledger_event(
                batch,
                event="replaced",
                station_id=sid,
                name="Replaced Unseen",
                host="silvasonic-replaced-unseen",
                timestamp=_iso(clock.now),
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            clock.advance(minutes=11)
            tr = _asgi_transport(tc)

            # status reports not seen; deliver without --unseen MUST keep it behind!
            st_rep = lifecycle.inspect_batch_status(
                batch, fleet_admin_url=ADMIN_URL, fleet_transport=tr, now=clock.now
            )
            assert "not seen" in (st_rep.stations[0].action or "").lower()

            res_no_unseen = lifecycle.deliver_batch(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                confirm_fn=lambda _p: pytest.fail("unseen replacement must not be delivered"),
                now=clock.now,
            )
            assert res_no_unseen.exit_code == lifecycle.EXIT_ATTENTION
            assert res_no_unseen.outcomes[0].status == "stayed_behind"
            assert "never seen" in (res_no_unseen.outcomes[0].reason or "").lower()
            assert tc.get(f"/api/v1/stations/{sid}").json()["lifecycle"] == "prepared"

            # With --station <name> --unseen, delivers after warning about first alarm.
            prompts: list[str] = []
            msgs: list[str] = []
            res_u = lifecycle.deliver_batch(
                batch,
                station_name="Replaced Unseen",
                unseen=True,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                confirm_fn=lambda p: (prompts.append(p), "y")[1],
                progress_fn=msgs.append,
                now=clock.now,
            )
            assert res_u.exit_code == lifecycle.EXIT_OK
            assert res_u.outcomes[0].status == "delivered"
            combined = "\n".join([*prompts, *msgs]).lower()
            assert "first alarm" in combined and "first report" in combined, combined

    def test_m4_deliver_named_unwritten_station_preserves_persisted_station_id_in_claims(
        self, tmp_path: Path
    ) -> None:
        from _provision import fleet_client, ledger, lifecycle

        t0 = dt.datetime(2027, 6, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "m4.toml", station_names=("Stuck Write",))
            lp = ledger.ledger_path_for_batch(batch)

            # Simulate a crashed write process that reserved station_id in .claims.json and
            # registered on the fleet server, then died before writing `started` to ledger.
            sid_out = tmp_path / "persisted_sid.txt"
            crash_script = f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(PROVISION_DIR)!r})
from _provision import ledger

res = ledger.reserve_station_for_write(
    Path({str(lp)!r}),
    batch_id="bench-2027",
    candidates=[("Stuck Write", "silvasonic-stuck-write")],
    station_name="Stuck Write",
)
assert res is not None
Path({str(sid_out)!r}).write_text(res.station_id, encoding="ascii")
"""
            proc = subprocess.run(
                [sys.executable, "-c", crash_script], capture_output=True, text=True, check=True
            )
            assert proc.returncode == 0
            persisted_sid = sid_out.read_text(encoding="ascii").strip()

            tr = _asgi_transport(tc)
            client = fleet_client.FleetAdminClient(ADMIN_URL, transport=tr)
            client.register_station(persisted_sid, name="Stuck Write", group="field-north")

            # Running `deliver --station "Stuck Write"` sees not written yet and leaves it behind.
            res = lifecycle.deliver_batch(
                batch,
                station_name="Stuck Write",
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                confirm_fn=lambda _p: "y",
                now=clock.now,
            )
            assert res.outcomes[0].status == "stayed_behind"

            # Next `write` MUST still recover persisted_sid from .claims.json (no 409 conflict!).
            resumed = ledger.reserve_station_for_write(
                lp,
                batch_id="bench-2027",
                candidates=[("Stuck Write", "silvasonic-stuck-write")],
                station_name="Stuck Write",
            )
            assert resumed is not None
            assert resumed.station_id == persisted_sid, (
                f"deliver destroyed persisted station_id {persisted_sid!r}; "
                f"got {resumed.station_id!r}"
            )
            # Re-registering with resumed station_id succeeds idempotently (200), not 409!
            doc = client.register_station(
                resumed.station_id, name="Stuck Write", group="field-north"
            )
            assert doc["id"] == persisted_sid
            ledger.release_station_reservation(lp, "Stuck Write")


class TestReview1LowFindingsL1ToL8:
    """Review 1 low findings L1-L5, L7 (--json stdout), and L8 (remaining branch coverage)."""

    def test_l1_removed_batch_station_advice_names_readding_and_uses_reported_expected_mics(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 6, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "l1.toml", station_names=("Still In Batch",))
            sid_in = ledger.generate_uuid7()
            tid_in, pref_in, sec_in = _register_and_mint(tc, sid_in, name="Still In Batch")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_in,
                name="Still In Batch",
                host="silvasonic-still-in-batch",
                timestamp=_iso(t0),
                token_id=tid_in,
                token_prefix=pref_in,
                token_status="minted",
            )
            assert (
                _submit_report(
                    tc, sec_in, _make_report(sid_in, station_name="Still In Batch", sent_at=t0)
                )
                == 204
            )

            # Extra station removed from batch with server=delivered vs ledger=written.
            sid_rm = ledger.generate_uuid7()
            tid_rm, pref_rm, _sec_rm = _register_and_mint(tc, sid_rm, name="Removed Mismatch")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_rm,
                name="Removed Mismatch",
                host="silvasonic-removed-mismatch",
                timestamp=_iso(t0 - dt.timedelta(minutes=20)),
                token_id=tid_rm,
                token_prefix=pref_rm,
                token_status="minted",
            )
            assert (
                tc.patch(
                    f"/api/v1/stations/{sid_rm}",
                    json={"lifecycle": "delivered"},
                    headers={"X-Silvasonic-Csrf": "1"},
                ).status_code
                == 200
            )

            # Extra station removed from batch configured with 0 expected microphones.
            sid_zero = ledger.generate_uuid7()
            tid_z, pref_z, sec_z = _register_and_mint(tc, sid_zero, name="Removed ZeroMic")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_zero,
                name="Removed ZeroMic",
                host="silvasonic-removed-zeromic",
                timestamp=_iso(t0),
                token_id=tid_z,
                token_prefix=pref_z,
                token_status="minted",
            )
            rep_z = _make_report(
                sid_zero,
                station_name="Removed ZeroMic",
                sent_at=t0,
                recording_count=0,
                expected_count=0,
            )
            rep_z["microphones"] = []
            assert _submit_report(tc, sec_z, rep_z) == 204

            report = lifecycle.inspect_batch_status(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(tc),
                now=t0,
            )
            extras = {r.name: r for r in report.extra_ledger_stations}
            rm_action = (extras["Removed Mismatch"].action or "").lower()
            assert "re-add" in rm_action or "batch file" in rm_action, rm_action
            assert extras["Removed ZeroMic"].recording is True
            assert extras["Removed ZeroMic"].needs_attention is False

    def test_l2_live_write_in_progress_not_shown_as_interrupted_or_run_write(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 6, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "l2.toml", station_names=("Live Write",))
            lp = ledger.ledger_path_for_batch(batch)
            ready = tmp_path / "writing_ready"
            release = tmp_path / "writing_release"
            script = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(PROVISION_DIR)!r})
from _provision import ledger

lp = Path({str(lp)!r})
res = ledger.reserve_station_for_write(
    lp, batch_id="bench-2027",
    candidates=[("Live Write", "silvasonic-live-write")],
    station_name="Live Write",
)
assert res is not None
ledger.record_write_started(
    lp, batch_id="bench-2027", station_id=res.station_id,
    name="Live Write", host="silvasonic-live-write",
    bundle_release="0.14.0", bundle_sha256="a" * 64,
)
Path({str(ready)!r}).write_text("ready", encoding="ascii")
deadline = time.monotonic() + 30.0
while time.monotonic() < deadline and not Path({str(release)!r}).exists():
    time.sleep(0.05)
ledger.release_station_reservation(lp, "Live Write")
"""
            proc = subprocess.Popen(
                [sys.executable, "-c", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline and not ready.exists():
                    time.sleep(0.02)
                assert ready.exists()

                report = lifecycle.inspect_batch_status(
                    batch,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_asgi_transport(tc),
                    now=t0,
                )
                text = lifecycle.format_status_report(report)
                row = report.stations[0]
                assert row.ledger_state == "in_progress"
                assert "interrupted" not in text.lower(), text
                assert "provision.py write" not in (row.action or ""), row.action
                assert "in progress" in (row.action or "").lower(), row.action
            finally:
                release.write_text("go", encoding="ascii")
                _out, err = proc.communicate(timeout=15)
                assert proc.returncode == 0, err

    def test_l3_unfinished_write_reports_server_retired_and_already_reported_disagreements(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 6, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(
                tmp_path / "l3.toml",
                station_names=("Started Retired", "Started Reported"),
            )
            # 1. started-only in ledger, retired on server -> advise `retire`, NOT `write`.
            sid1 = ledger.generate_uuid7()
            tid1, pref1, _sec1 = _register_and_mint(tc, sid1, name="Started Retired")
            _append_ledger_event(
                batch,
                event="started",
                station_id=sid1,
                name="Started Retired",
                host="silvasonic-started-retired",
                timestamp=_iso(t0 - dt.timedelta(minutes=5)),
                token_id=tid1,
                token_prefix=pref1,
                token_status="minted",
            )
            assert (
                tc.patch(
                    f"/api/v1/stations/{sid1}",
                    json={"lifecycle": "retired"},
                    headers={"X-Silvasonic-Csrf": "1"},
                ).status_code
                == 200
            )

            # 2. started-only in ledger, already reported on server -> advise `replace`.
            sid2 = ledger.generate_uuid7()
            tid2, pref2, sec2 = _register_and_mint(tc, sid2, name="Started Reported")
            _append_ledger_event(
                batch,
                event="started",
                station_id=sid2,
                name="Started Reported",
                host="silvasonic-started-reported",
                timestamp=_iso(t0 - dt.timedelta(minutes=5)),
                token_id=tid2,
                token_prefix=pref2,
                token_status="minted",
            )
            assert (
                _submit_report(
                    tc, sec2, _make_report(sid2, station_name="Started Reported", sent_at=t0)
                )
                == 204
            )

            report = lifecycle.inspect_batch_status(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(tc),
                now=t0,
            )
            by_name = {r.name: r for r in report.stations}
            act1 = by_name["Started Retired"].action or ""
            act2 = by_name["Started Reported"].action or ""
            assert "provision.py retire" in act1 and "provision.py write" not in act1, act1
            assert "provision.py replace" in act2 and "provision.py write" not in act2, act2

    def test_l4_status_never_exits_0_for_written_station_without_fleet_url_and_never_seen(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 6, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(
                tmp_path / "l4.toml",
                station_names=("No Fleet Station",),
                fleet_url=None,
            )
            sid = ledger.generate_uuid7()
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid,
                name="No Fleet Station",
                host="silvasonic-no-fleet-station",
                timestamp=_iso(t0 - dt.timedelta(minutes=2)),
                token_status=None,
            )
            report = lifecycle.inspect_batch_status(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(tc),
                now=t0,
            )
            assert report.exit_code == lifecycle.EXIT_ATTENTION
            assert report.stations[0].needs_attention is True
            assert report.stations[0].action is not None

    def test_l5_retire_without_fleet_url_refuses_when_ledger_knows_token_and_honest_offline(
        self, tmp_path: Path
    ) -> None:
        from _provision import fleet_client, ledger, lifecycle

        t0 = dt.datetime(2027, 6, 1, 10, 0, 0, tzinfo=dt.UTC)
        batch = _write_batch_toml(
            tmp_path / "l5.toml",
            station_names=("Has Token", "Truly Offline"),
            fleet_url=None,
        )
        sid_tok = ledger.generate_uuid7()
        _append_ledger_event(
            batch,
            event="written",
            station_id=sid_tok,
            name="Has Token",
            host="silvasonic-has-token",
            timestamp=_iso(t0),
            token_id=str(uuid.uuid4()),
            token_prefix="sft_abcd",
            token_status="minted",
        )
        sid_off = ledger.generate_uuid7()
        _append_ledger_event(
            batch,
            event="written",
            station_id=sid_off,
            name="Truly Offline",
            host="silvasonic-truly-offline",
            timestamp=_iso(t0),
            token_id=None,
            token_prefix=None,
            token_status=None,
        )
        lp = ledger.ledger_path_for_batch(batch)
        before_bytes = lp.read_bytes()

        # 1. Ledger has a minted token and no fleet URL -> MUST refuse and write nothing!
        with pytest.raises(fleet_client.FleetError, match="SILVASONIC_FLEET_ADMIN_URL"):
            lifecycle.retire_station(
                batch,
                station_name="Has Token",
                fleet_admin_url=None,
                confirm_fn=lambda _p: pytest.fail("must refuse before prompt"),
                now=t0,
            )
        assert lp.read_bytes() == before_bytes

        # 2. Truly offline-only station (no fleet_url, no token in ledger) -> retires in ledger
        #    and says server was NOT asked (never falsely claims "not registered on server").
        res = lifecycle.retire_station(
            batch,
            station_name="Truly Offline",
            fleet_admin_url=None,
            confirm_fn=lambda _p: "Truly Offline",
            now=t0,
        )
        assert res.ledger_appended is True
        text = lifecycle.format_retire_result(res).lower()
        assert "not asked" in text or "no fleet server" in text, text
        assert "not registered on the fleet server" not in text, text

    def test_l7_deliver_json_and_retire_json_keep_stdout_pure_json_with_prompt_on_stderr(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import io

        import provision as provision_cli
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 6, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "l7.toml", station_names=("Json Target",))
            sid = ledger.generate_uuid7()
            tid, pref, sec = _register_and_mint(tc, sid, name="Json Target")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid,
                name="Json Target",
                host="silvasonic-json-target",
                timestamp=_iso(t0),
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            assert (
                _submit_report(tc, sec, _make_report(sid, station_name="Json Target", sent_at=t0))
                == 204
            )
            clock.advance(minutes=6)
            tr = _asgi_transport(tc)

            orig_deliver = lifecycle.deliver_batch
            orig_retire = lifecycle.retire_station

            def _inj_deliver(*a: Any, **k: Any) -> Any:
                k["fleet_transport"] = tr
                k["now"] = clock.now
                return orig_deliver(*a, **k)

            def _inj_retire(*a: Any, **k: Any) -> Any:
                k["fleet_transport"] = tr
                k["now"] = clock.now
                return orig_retire(*a, **k)

            monkeypatch.setattr(lifecycle, "deliver_batch", _inj_deliver)
            monkeypatch.setattr(lifecycle, "retire_station", _inj_retire)

            # 1. deliver --json: prompt goes to stderr, stdout is strictly valid JSON.
            monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
            capsys.readouterr()
            rc_d = provision_cli.main(
                ["deliver", str(batch), "--fleet-admin-url", ADMIN_URL, "--json"]
            )
            io_d = capsys.readouterr()
            assert rc_d == 0
            doc_d = json.loads(io_d.out)
            assert doc_d["ok"] is True
            assert "proceed" in io_d.err.lower()

            # 2. retire --json: prompt goes to stderr, stdout is strictly valid JSON.
            monkeypatch.setattr(sys, "stdin", io.StringIO("Json Target\n"))
            capsys.readouterr()
            rc_r = provision_cli.main(
                [
                    "retire",
                    str(batch),
                    "--station",
                    "Json Target",
                    "--fleet-admin-url",
                    ADMIN_URL,
                    "--json",
                ]
            )
            io_r = capsys.readouterr()
            assert rc_r == 0
            doc_r = json.loads(io_r.out)
            assert doc_r["ok"] is True
            assert "type the station name" in io_r.err.lower()

    def test_l8_remaining_status_deliver_and_record_delivered_branches(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 6, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            names = (
                "Ledger Retired Server Prepared",
                "Server Retired Ledger Written",
                "Ledger Delivered Server Prepared",
                "Unseen Nine Minutes",
                "Unaccepted Slot",
                "Deliver Open Revocation",
                "Deliver Unfinished Replace",
            )
            batch = _write_batch_toml(tmp_path / "l8.toml", station_names=names)
            csrf = {"X-Silvasonic-Csrf": "1"}

            # m8: ledger retired, server prepared -> advise retire.
            sid1 = ledger.generate_uuid7()
            tid1, pref1, _s1 = _register_and_mint(tc, sid1, name=names[0])
            _append_ledger_event(
                batch,
                event="retired",
                station_id=sid1,
                name=names[0],
                host="silvasonic-l8-1",
                timestamp=_iso(t0 - dt.timedelta(minutes=5)),
                token_id=tid1,
                token_prefix=pref1,
                token_status="revoked",
            )

            # m9: server retired, ledger written -> advise retire.
            sid2 = ledger.generate_uuid7()
            tid2, pref2, _s2 = _register_and_mint(tc, sid2, name=names[1])
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid2,
                name=names[1],
                host="silvasonic-l8-2",
                timestamp=_iso(t0 - dt.timedelta(minutes=5)),
                token_id=tid2,
                token_prefix=pref2,
                token_status="minted",
            )
            assert (
                tc.patch(
                    f"/api/v1/stations/{sid2}", json={"lifecycle": "retired"}, headers=csrf
                ).status_code
                == 200
            )

            # m10: ledger delivered, server prepared -> advise deliver.
            sid3 = ledger.generate_uuid7()
            tid3, pref3, sec3 = _register_and_mint(tc, sid3, name=names[2])
            _append_ledger_event(
                batch,
                event="delivered",
                station_id=sid3,
                name=names[2],
                host="silvasonic-l8-3",
                timestamp=_iso(t0 - dt.timedelta(minutes=5)),
                token_id=tid3,
                token_prefix=pref3,
                token_status="minted",
            )
            assert (
                _submit_report(tc, sec3, _make_report(sid3, station_name=names[2], sent_at=t0))
                == 204
            )

            # m12: written 9 minutes ago (< 10 min) and unseen -> MUST NOT blame bootloader.
            sid4 = ledger.generate_uuid7()
            tid4, pref4, _s4 = _register_and_mint(tc, sid4, name=names[3])
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid4,
                name=names[3],
                host="silvasonic-l8-4",
                timestamp=_iso(t0 - dt.timedelta(minutes=9)),
                token_id=tid4,
                token_prefix=pref4,
                token_status="minted",
            )

            # m14: slot a unaccepted -> needs_attention + action mentions slot not accepted.
            sid5 = ledger.generate_uuid7()
            tid5, pref5, sec5 = _register_and_mint(tc, sid5, name=names[4])
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid5,
                name=names[4],
                host="silvasonic-l8-5",
                timestamp=_iso(t0 - dt.timedelta(minutes=5)),
                token_id=tid5,
                token_prefix=pref5,
                token_status="minted",
            )
            assert (
                _submit_report(
                    tc,
                    sec5,
                    _make_report(
                        sid5,
                        station_name=names[4],
                        sent_at=t0,
                        slot_booted="a",
                        slot_accepted=False,
                    ),
                )
                == 204
            )

            # m5: deliver guard for open token revocation.
            sid6 = ledger.generate_uuid7()
            tid6, pref6, sec6 = _register_and_mint(tc, sid6, name=names[5])
            _append_ledger_event(
                batch,
                event="replaced",
                station_id=sid6,
                name=names[5],
                host="silvasonic-l8-6",
                timestamp=_iso(t0 - dt.timedelta(minutes=10)),
                token_id=tid6,
                token_prefix=pref6,
                token_status="minted",
                unrevoked_token_ids=(str(uuid.uuid4()),),
            )
            assert (
                _submit_report(
                    tc,
                    sec6,
                    _make_report(sid6, station_name=names[5], sent_at=t0 - dt.timedelta(minutes=6)),
                )
                == 204
            )

            # m6: deliver guard for unfinished replacement.
            sid7 = ledger.generate_uuid7()
            tid7, pref7, sec7 = _register_and_mint(tc, sid7, name=names[6])
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid7,
                name=names[6],
                host="silvasonic-l8-7",
                timestamp=_iso(t0 - dt.timedelta(minutes=20)),
                token_id=tid7,
                token_prefix=pref7,
                token_status="minted",
            )
            _append_ledger_event(
                batch,
                event="started",
                station_id=sid7,
                name=names[6],
                host="silvasonic-l8-7",
                timestamp=_iso(t0 - dt.timedelta(minutes=2)),
                token_status="minted",
            )
            assert (
                _submit_report(
                    tc,
                    sec7,
                    _make_report(sid7, station_name=names[6], sent_at=t0 - dt.timedelta(minutes=6)),
                )
                == 204
            )

            tr = _asgi_transport(tc)
            rep = lifecycle.inspect_batch_status(
                batch, fleet_admin_url=ADMIN_URL, fleet_transport=tr, now=t0
            )
            by_name = {r.name: r for r in rep.stations}
            assert "provision.py retire" in (by_name[names[0]].action or "")
            assert "provision.py retire" in (by_name[names[1]].action or "")
            assert "provision.py deliver" in (by_name[names[2]].action or "")
            assert "bootloader" not in (by_name[names[3]].action or "").lower()
            assert "not seen yet" in (by_name[names[3]].action or "").lower()
            assert by_name[names[4]].needs_attention is True
            assert "not accepted" in (by_name[names[4]].action or "").lower()

            # Deliver guards for m5 (open revocation) and m6 (unfinished replacement).
            deliv_m5 = lifecycle.deliver_batch(
                batch,
                station_name=names[5],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                confirm_fn=lambda _p: pytest.fail("open revocation must stay behind"),
                now=t0,
            )
            assert deliv_m5.outcomes[0].status == "stayed_behind"
            assert "revocation" in (deliv_m5.outcomes[0].reason or "").lower()

            deliv_m6 = lifecycle.deliver_batch(
                batch,
                station_name=names[6],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                confirm_fn=lambda _p: pytest.fail("unfinished replacement must stay behind"),
                now=t0,
            )
            assert deliv_m6.outcomes[0].status == "stayed_behind"
            assert "replacement" in (deliv_m6.outcomes[0].reason or "").lower()

            # m3: direct ledger.record_delivered idempotency guard (never appends a 2nd line).
            lp_idemp = tmp_path / "idemp.ledger.jsonl"
            sid_i = ledger.generate_uuid7()
            ev1, app1 = ledger.record_delivered(
                lp_idemp, batch_id="b1", station_id=sid_i, name="Idemp", host="silvasonic-idemp"
            )
            ev2, app2 = ledger.record_delivered(
                lp_idemp, batch_id="b1", station_id=sid_i, name="Idemp", host="silvasonic-idemp"
            )
            assert app1 is True and app2 is False
            assert ev1.timestamp == ev2.timestamp
            assert len(ledger.read_ledger(lp_idemp)) == 1


class TestReview2FindingsF1ToF4:
    """Red-first regression tests for Review 2 findings F1 (medium) and F2-F4 (low)."""

    def test_r2_f1_retire_against_public_listener_refuses_while_deleted_on_admin_succeeds(
        self, tmp_path: Path
    ) -> None:
        """F1 (R12): retire pointed at public_app (404) must refuse; deleted on admin succeeds."""
        from _provision import fleet_client, ledger, lifecycle

        t0 = dt.datetime(2027, 7, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        db_path = tmp_path / "f1_fleet.db"
        settings = FleetServerSettings(
            DB_PATH=db_path,
            ADMIN_HOSTNAMES="fleet-admin.example.invalid,localhost,127.0.0.1",
        )
        server = FleetServer(settings, clock=clock)

        @contextlib.asynccontextmanager
        async def _lifespan(_app: Any) -> AsyncGenerator[None]:
            try:
                yield
            finally:
                await server._engine.dispose()
                await server._reader.dispose()

        adm_app = admin_app(server, lifespan=_lifespan)
        pub_app = public_app(server)

        with (
            TestClient(adm_app, base_url=ADMIN_URL, follow_redirects=False) as adm_tc,
            TestClient(
                pub_app, base_url="https://fleet.example.invalid", follow_redirects=False
            ) as pub_tc,
        ):
            batch = _write_batch_toml(
                tmp_path / "f1.toml",
                station_names=("Lost Unit", "Deleted Unit"),
            )
            sid_lost = ledger.generate_uuid7()
            tid_lost, pref_lost, sec_lost = _register_and_mint(adm_tc, sid_lost, name="Lost Unit")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_lost,
                name="Lost Unit",
                host="silvasonic-lost-unit",
                timestamp=_iso(t0),
                token_id=tid_lost,
                token_prefix=pref_lost,
                token_status="minted",
            )

            sid_del = ledger.generate_uuid7()
            tid_del, pref_del, _sec_del = _register_and_mint(adm_tc, sid_del, name="Deleted Unit")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_del,
                name="Deleted Unit",
                host="silvasonic-deleted-unit",
                timestamp=_iso(t0),
                token_id=tid_del,
                token_prefix=pref_del,
                token_status="minted",
            )
            assert (
                adm_tc.delete(
                    f"/api/v1/stations/{sid_del}",
                    headers={"X-Silvasonic-Csrf": "1"},
                ).status_code
                == 204
            )

            lp = ledger.ledger_path_for_batch(batch)
            before_bytes = lp.read_bytes()

            # 1. Public listener answers 404 to /stations/{id} and /stations: MUST refuse,
            #    never prompt, leave ledger unchanged, and leave station + token untouched.
            with pytest.raises(fleet_client.FleetError):
                lifecycle.retire_station(
                    batch,
                    station_name="Lost Unit",
                    fleet_admin_url="https://fleet.example.invalid",
                    fleet_transport=_asgi_transport(pub_tc),
                    confirm_fn=lambda _p: pytest.fail("must refuse before prompt on public API"),
                    now=clock.now,
                )
            assert lp.read_bytes() == before_bytes
            assert adm_tc.get(f"/api/v1/stations/{sid_lost}").json()["lifecycle"] == "prepared"
            assert (
                _submit_report(
                    pub_tc, sec_lost, _make_report(sid_lost, station_name="Lost Unit", sent_at=t0)
                )
                == 204
            )

            # 2. Real admin_app where Deleted Unit was deleted (404 on GET /stations/{id},
            #    200 on GET /stations): retire still succeeds in ledger!
            res_del = lifecycle.retire_station(
                batch,
                station_name="Deleted Unit",
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(adm_tc),
                confirm_fn=lambda _p: "Deleted Unit",
                now=clock.now,
            )
            assert res_del.server_queried is True
            assert res_del.server_existed is False
            assert res_del.ledger_appended is True

    def test_r2_f2_status_and_deliver_never_advise_enrol_where_enrol_refuses(
        self, tmp_path: Path
    ) -> None:
        """F2 (R2): status/deliver never advise `enrol` on a state that `enrol` refuses."""
        from _provision import disks, ledger, lifecycle, writer

        t0 = dt.datetime(2027, 7, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            (tmp_path / "dummy.slot.tar").write_bytes(b"bundle")
            batch = _write_batch_toml(
                tmp_path / "f2.toml",
                station_names=(
                    "Deleted Server",
                    "Refused Replace Stray",
                    "Interrupted Replace Stray",
                ),
            )
            lp = ledger.ledger_path_for_batch(batch)
            csrf = {"X-Silvasonic-Csrf": "1"}

            # 1. Station deleted at server, ledger has minted token -> status MUST advise `replace`,
            #    not `enrol`, and `reserve_station_for_replace` accepts it.
            sid_del = ledger.generate_uuid7()
            tid_del, pref_del, _sec_del = _register_and_mint(tc, sid_del, name="Deleted Server")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_del,
                name="Deleted Server",
                host="silvasonic-deleted-server",
                timestamp=_iso(t0),
                token_id=tid_del,
                token_prefix=pref_del,
                token_status="minted",
            )
            assert tc.delete(f"/api/v1/stations/{sid_del}", headers=csrf).status_code == 204

            # 2. Refused `replace` whose token request lost its answer (refused `started` line
            #    carries `token_may_exist_on_server=True`; last completed `written` does not).
            sid_ref = ledger.generate_uuid7()
            tid_work, pref_work, sec_work = _register_and_mint(
                tc, sid_ref, name="Refused Replace Stray"
            )
            stray_resp = tc.post(
                "/api/v1/station-tokens",
                json={"name": "Refused Replace Stray stray", "station_id": sid_ref},
                headers=csrf,
            )
            assert stray_resp.status_code == 201
            stray_tid = str(stray_resp.json()["id"])

            gpt_guid = str(uuid.uuid4())
            med = ledger.MediumRecord(
                model="TestCard", size_bytes=64 * 1024**3, serial="SN-F2-REF", gpt_guid=gpt_guid
            )
            ledger.append_event(
                lp,
                ledger.LedgerEvent(
                    event="written",
                    batch_id="bench-2027",
                    station_id=sid_ref,
                    name="Refused Replace Stray",
                    host="silvasonic-refused-replace-stray",
                    bundle_release="0.14.0",
                    bundle_sha256="a" * 64,
                    medium=med,
                    token_id=tid_work,
                    token_prefix=pref_work,
                    token_status="minted",
                    timestamp=_iso(t0 - dt.timedelta(minutes=10)),
                ),
            )
            res_ref = ledger.reserve_station_for_replace(
                lp,
                batch_id="bench-2027",
                candidates=[("Refused Replace Stray", "silvasonic-refused-replace-stray")],
                station_name="Refused Replace Stray",
            )
            assert res_ref.station_id == sid_ref
            refused_attempt = ledger.generate_uuid7()
            refused_ts = _iso(t0 - dt.timedelta(minutes=5))
            ledger.append_event(
                lp,
                ledger.LedgerEvent(
                    event="started",
                    batch_id="bench-2027",
                    station_id=sid_ref,
                    name="Refused Replace Stray",
                    host="silvasonic-refused-replace-stray",
                    bundle_release="0.14.0",
                    bundle_sha256="a" * 64,
                    token_may_exist_on_server=True,
                    timestamp=refused_ts,
                    attempt_id=refused_attempt,
                ),
            )
            ledger.mark_started_refused(
                lp,
                "Refused Replace Stray",
                refused_ts,
                attempt_id=refused_attempt,
            )
            ledger.release_station_reservation(lp, "Refused Replace Stray")
            assert (
                _submit_report(
                    tc,
                    sec_work,
                    _make_report(
                        sid_ref,
                        station_name="Refused Replace Stray",
                        sent_at=t0 - dt.timedelta(minutes=6),
                    ),
                )
                == 204
            )

            # 3. Real interrupted (non-refused) `replace` whose `started` has stray token flag:
            #    status must advise `replace`, NOT `enrol`.
            sid_int = ledger.generate_uuid7()
            tid_int, pref_int, sec_int = _register_and_mint(
                tc, sid_int, name="Interrupted Replace Stray"
            )
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_int,
                name="Interrupted Replace Stray",
                host="silvasonic-interrupted-replace-stray",
                timestamp=_iso(t0 - dt.timedelta(minutes=10)),
                token_id=tid_int,
                token_prefix=pref_int,
                token_status="minted",
            )
            ledger.append_event(
                lp,
                ledger.LedgerEvent(
                    event="started",
                    batch_id="bench-2027",
                    station_id=sid_int,
                    name="Interrupted Replace Stray",
                    host="silvasonic-interrupted-replace-stray",
                    bundle_release="0.14.0",
                    bundle_sha256="a" * 64,
                    token_may_exist_on_server=True,
                    timestamp=_iso(t0 - dt.timedelta(minutes=2)),
                    attempt_id=ledger.generate_uuid7(),
                ),
            )
            assert (
                _submit_report(
                    tc,
                    sec_int,
                    _make_report(
                        sid_int,
                        station_name="Interrupted Replace Stray",
                        sent_at=t0 - dt.timedelta(minutes=6),
                    ),
                )
                == 204
            )

            tr = _asgi_transport(tc)
            rep = lifecycle.inspect_batch_status(
                batch, fleet_admin_url=ADMIN_URL, fleet_transport=tr, now=t0
            )
            by_name = {r.name: r for r in rep.stations}

            # Check 1: Deleted Server -> advises `replace` (not `enrol`), and replace accepts it.
            act_del = by_name["Deleted Server"].action or ""
            assert "provision.py replace" in act_del and "provision.py enrol" not in act_del, (
                act_del
            )
            res_rep = ledger.reserve_station_for_replace(
                lp,
                batch_id="bench-2027",
                candidates=[("Deleted Server", "silvasonic-deleted-server")],
                station_name="Deleted Server",
            )
            assert res_rep.station_id == sid_del
            ledger.release_station_reservation(lp, "Deleted Server")

            # Check 3: Interrupted Replace Stray -> advises `replace` (NOT `enrol`).
            act_int = by_name["Interrupted Replace Stray"].action or ""
            assert "provision.py replace" in act_int and "provision.py enrol" not in act_int, (
                act_int
            )

            # Check 2: Refused Replace Stray -> advises `enrol`, AND running real `enrol_station`
            # succeeds (does NOT refuse with `station_already_minted`), revokes stray token,
            # keeps working token, and unblocks `deliver`!
            act_ref = by_name["Refused Replace Stray"].action or ""
            assert "provision.py enrol" in act_ref, act_ref

            fake_dev = tmp_path / "f2_card.img"
            fake_dev.write_bytes(b"\x00" * 1024)
            st_stat = fake_dev.stat()
            fake_disk = disks.DiskInfo(
                name="sdb",
                path=str(fake_dev),
                real_path=str(fake_dev.resolve()),
                size_bytes=64 * 1024**3,
                tran="usb",
                removable=True,
                disk_type="disk",
                model="TestCard",
                serial="SN-F2-REF",
                is_block_device=False,
                is_regular_file=True,
                st_ino=st_stat.st_ino,
            )
            probe = disks.ExistingStationProbe(
                has_six_labels=True,
                station_id=sid_ref,
                has_fleet_env=True,
                has_fleet_token=True,
                has_update_state=True,
                has_credentials_dir=True,
                data_silvasonic_gid=1000,
                gpt_guid=gpt_guid,
            )

            inspection = writer.DiskInspection(
                disk=fake_disk,
                all_disks=(fake_disk,),
                station_probe=probe,
                contents_summary="Silvasonic station medium",
            )

            enrolled = writer.enrol_station(
                batch,
                station_name="Refused Replace Stray",
                device=fake_dev,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [fake_disk],
                inspector_runner=lambda _d, **_kw: inspection,
                confirm_fn=lambda _p: "y",
                _allow_sparse_file_for_tests=True,
            )
            assert enrolled.token_id == tid_work
            live_ids = {t["id"] for t in tc.get("/api/v1/station-tokens").json()["items"]}
            assert tid_work in live_ids
            assert stray_tid not in live_ids

            # Now `deliver` accepts Refused Replace Stray once switched off >5 minutes!
            clock.advance(minutes=6)
            deliv = lifecycle.deliver_batch(
                batch,
                station_name="Refused Replace Stray",
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                confirm_fn=lambda _p: "y",
                now=clock.now,
            )
            assert deliv.exit_code == lifecycle.EXIT_OK
            assert deliv.outcomes[0].status == "delivered"

    def test_r2_f3_deliver_delivers_free_station_and_leaves_claimed_station_in_progress(
        self, tmp_path: Path
    ) -> None:
        """F3 (R6/R14): one claimed station stays behind with 'in progress'; free station goes."""
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 7, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(
                tmp_path / "f3.toml", station_names=("Free Station", "Busy Station")
            )
            lp = ledger.ledger_path_for_batch(batch)
            sids: dict[str, str] = {}
            for name, host in (
                ("Free Station", "silvasonic-free-station"),
                ("Busy Station", "silvasonic-busy-station"),
            ):
                sid = ledger.generate_uuid7()
                sids[name] = sid
                tid, pref, sec = _register_and_mint(tc, sid, name=name)
                _append_ledger_event(
                    batch,
                    event="written",
                    station_id=sid,
                    name=name,
                    host=host,
                    timestamp=_iso(t0),
                    token_id=tid,
                    token_prefix=pref,
                    token_status="minted",
                )
                assert (
                    _submit_report(tc, sec, _make_report(sid, station_name=name, sent_at=t0)) == 204
                )
            clock.advance(minutes=6)

            ready = tmp_path / "f3_ready"
            release = tmp_path / "f3_release"
            holder = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(PROVISION_DIR)!r})
from _provision import ledger

lp = Path({str(lp)!r})
ledger.reserve_station_for_replace(
    lp, batch_id="bench-2027",
    candidates=[("Busy Station", "silvasonic-busy-station")],
    station_name="Busy Station",
)
Path({str(ready)!r}).write_text("ready", encoding="ascii")
deadline = time.monotonic() + 30.0
while time.monotonic() < deadline and not Path({str(release)!r}).exists():
    time.sleep(0.05)
ledger.release_station_reservation(lp, "Busy Station")
"""
            proc = subprocess.Popen(
                [sys.executable, "-c", holder],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline and not ready.exists():
                    time.sleep(0.02)
                assert ready.exists()

                prompts: list[str] = []

                def _ask(prompt: str) -> str:
                    prompts.append(prompt)
                    return "y"

                res = lifecycle.deliver_batch(
                    batch,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_asgi_transport(tc),
                    confirm_fn=_ask,
                    now=clock.now,
                )
                assert res.exit_code == lifecycle.EXIT_ATTENTION
                by_name = {o.name: o for o in res.outcomes}
                assert by_name["Free Station"].status == "delivered"
                assert by_name["Busy Station"].status == "stayed_behind"
                assert "in progress" in (by_name["Busy Station"].reason or "").lower()
                assert prompts and "in progress" in prompts[0].lower()
                assert tc.get(f"/api/v1/stations/{sids['Free Station']}").json()["lifecycle"] == (
                    "delivered"
                )
                assert tc.get(f"/api/v1/stations/{sids['Busy Station']}").json()["lifecycle"] == (
                    "prepared"
                )
            finally:
                release.write_text("go", encoding="ascii")
                _out, err = proc.communicate(timeout=15)
                assert proc.returncode == 0, err

    def test_r2_f4_deliver_invalid_transition_lookup_failure_marks_failed_and_continues(
        self, tmp_path: Path
    ) -> None:
        """F4 (R8): lookup error after 409 invalid_transition fails one station and continues."""
        from _provision import fleet_client, ledger, lifecycle

        t0 = dt.datetime(2027, 7, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(
                tmp_path / "f4.toml", station_names=("Flaky First", "Healthy Second")
            )
            sids: dict[str, str] = {}
            for name, host in (
                ("Flaky First", "silvasonic-flaky-first"),
                ("Healthy Second", "silvasonic-healthy-second"),
            ):
                sid = ledger.generate_uuid7()
                sids[name] = sid
                tid, pref, sec = _register_and_mint(tc, sid, name=name)
                _append_ledger_event(
                    batch,
                    event="written",
                    station_id=sid,
                    name=name,
                    host=host,
                    timestamp=_iso(t0),
                    token_id=tid,
                    token_prefix=pref,
                    token_status="minted",
                )
                assert (
                    _submit_report(tc, sec, _make_report(sid, station_name=name, sent_at=t0)) == 204
                )
            clock.advance(minutes=6)

            real_tr = _asgi_transport(tc)
            sid_flaky = sids["Flaky First"]

            def _faulty_tr(
                method: str,
                url: str,
                headers: Mapping[str, str],
                body: bytes | None,
                timeout_s: float,
            ) -> tuple[int, Mapping[str, str], bytes]:
                if method == "PATCH" and url.endswith(f"/stations/{sid_flaky}"):
                    return (
                        409,
                        {"content-type": "application/problem+json"},
                        json.dumps(
                            {"code": "invalid_transition", "detail": "concurrent state change"}
                        ).encode("utf-8"),
                    )
                if method == "GET" and url.endswith(f"/stations/{sid_flaky}"):
                    raise fleet_client.FleetUnavailableError("connection reset on lookup")
                return real_tr(method, url, headers, body, timeout_s)

            res = lifecycle.deliver_batch(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_faulty_tr,
                confirm_fn=lambda _p: "y",
                now=clock.now,
            )
            assert res.exit_code == lifecycle.EXIT_ATTENTION
            by_name = {o.name: o for o in res.outcomes}
            assert by_name["Flaky First"].status == "failed"
            assert "connection reset" in (by_name["Flaky First"].reason or "").lower()
            assert by_name["Healthy Second"].status == "delivered"
            assert tc.get(f"/api/v1/stations/{sids['Healthy Second']}").json()["lifecycle"] == (
                "delivered"
            )


class TestReview3FindingsL1ToL6:
    """Red-first regression tests for Review 3 low findings L1, L2, L3, L5, and L6."""

    def test_r3_l1_dirty_server_code_is_sanitized_in_deliver_and_retire_via_cli(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """L1 (R15): control characters in server problem `code` never reach stdout/stderr."""
        import provision as provision_cli
        from _provision import fleet_client, ledger

        t0 = dt.datetime(2027, 8, 1, 10, 0, 0, tzinfo=dt.UTC)
        dirty_code = "\x1b[2J\x1b]0;pwn\x07denied"

        def _dirty_403(
            _m: str, _u: str, _h: Mapping[str, str], _b: bytes | None, _t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            return (
                403,
                {"content-type": "application/problem+json"},
                json.dumps({"code": dirty_code, "detail": "forbidden"}).encode("utf-8"),
            )

        monkeypatch.setattr(fleet_client, "_stdlib_http_transport", _dirty_403)

        for cmd in ("status", "deliver", "retire"):
            sub = tmp_path / cmd
            sub.mkdir()
            batch = _write_batch_toml(sub / "l1.toml", station_names=("Target",))
            _append_ledger_event(
                batch,
                event="written",
                station_id=ledger.generate_uuid7(),
                name="Target",
                host="silvasonic-target",
                timestamp=_iso(t0),
                token_id=str(uuid.uuid4()),
                token_prefix="sft_abcd",
                token_status="minted",
            )
            argv = [cmd, str(batch), "--fleet-admin-url", ADMIN_URL]
            if cmd == "retire":
                argv.extend(["--station", "Target"])
            capsys.readouterr()
            provision_cli.main(argv)
            captured = capsys.readouterr()
            combined = captured.out + captured.err
            assert "\x1b" not in combined, f"{cmd} leaked ESC in {combined!r}"
            assert "\x07" not in combined, f"{cmd} leaked BEL in {combined!r}"
            assert "denied" in combined, f"{cmd} missing sanitized code text in {combined!r}"

    def test_r3_l2_status_reads_claims_before_ledger_and_rereads_unclaimed_started(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2 (R4): concurrent write finishing or starting during status never shows interrupted."""
        import os

        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 8, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            # Case A (exact probe): writer finishes (appends `written` and clears claim) when
            # `read_claims_readonly` is called -> status MUST NOT show `interrupted_write`.
            sub_a = tmp_path / "case_a"
            sub_a.mkdir()
            batch_a = _write_batch_toml(sub_a / "l2a.toml", station_names=("Finishing",))
            lp_a = ledger.ledger_path_for_batch(batch_a)
            sid_a = ledger.generate_uuid7()
            tid_a, pref_a, _sec_a = _register_and_mint(tc, sid_a, name="Finishing")
            _append_ledger_event(
                batch_a,
                event="started",
                station_id=sid_a,
                name="Finishing",
                host="silvasonic-finishing",
                timestamp=_iso(t0),
                token_id=tid_a,
                token_prefix=pref_a,
                token_status="minted",
            )
            ledger._write_active_claims_unlocked(
                lp_a,
                {
                    "Finishing": {
                        "pid": os.getppid(),
                        "starttime": ledger._proc_starttime(os.getppid()),
                        "station_id": sid_a,
                    }
                },
            )
            orig_claims = ledger.read_claims_readonly
            fired_a = [False]

            def _finish_on_claims_read(q: Path) -> dict[str, dict[str, Any]]:
                if q == lp_a and not fired_a[0]:
                    fired_a[0] = True
                    _append_ledger_event(
                        batch_a,
                        event="written",
                        station_id=sid_a,
                        name="Finishing",
                        host="silvasonic-finishing",
                        timestamp=_iso(t0),
                        token_id=tid_a,
                        token_prefix=pref_a,
                        token_status="minted",
                    )
                return orig_claims(q)

            monkeypatch.setattr(ledger, "read_claims_readonly", _finish_on_claims_read)
            rep_a = lifecycle.inspect_batch_status(
                batch_a, fleet_admin_url=ADMIN_URL, fleet_transport=_asgi_transport(tc), now=t0
            )
            monkeypatch.setattr(ledger, "read_claims_readonly", orig_claims)
            row_a = rep_a.stations[0]
            assert row_a.ledger_state == "written", row_a
            assert "interrupted" not in (row_a.action or "").lower(), row_a.action

            # Case B (reverse race): writer starts between first claims read (empty) and first
            # ledger read (`started` visible, claim now live) -> re-read sees live claim!
            sub_b = tmp_path / "case_b"
            sub_b.mkdir()
            batch_b = _write_batch_toml(sub_b / "l2b.toml", station_names=("Just Started",))
            lp_b = ledger.ledger_path_for_batch(batch_b)
            sid_b = ledger.generate_uuid7()
            orig_read_lenient = ledger.read_ledger_lenient_tail
            fired_b = [False]

            def _start_on_ledger_read(q: Path) -> tuple[list[Any], str | None]:
                if q == lp_b and not fired_b[0]:
                    fired_b[0] = True
                    _append_ledger_event(
                        batch_b,
                        event="started",
                        station_id=sid_b,
                        name="Just Started",
                        host="silvasonic-just-started",
                        timestamp=_iso(t0),
                        token_status="pending",
                    )
                    ledger._write_active_claims_unlocked(
                        lp_b,
                        {
                            "Just Started": {
                                "pid": os.getppid(),
                                "starttime": ledger._proc_starttime(os.getppid()),
                                "station_id": sid_b,
                            }
                        },
                    )
                return orig_read_lenient(q)

            monkeypatch.setattr(ledger, "read_ledger_lenient_tail", _start_on_ledger_read)
            rep_b = lifecycle.inspect_batch_status(
                batch_b, fleet_admin_url=ADMIN_URL, fleet_transport=_asgi_transport(tc), now=t0
            )
            monkeypatch.setattr(ledger, "read_ledger_lenient_tail", orig_read_lenient)
            row_b = rep_b.stations[0]
            assert row_b.ledger_state == "in_progress", row_b
            assert "interrupted" not in (row_b.action or "").lower(), row_b.action

    def test_r3_l3_silent_reporting_station_needs_attention_and_delivered_is_not_silent(
        self, tmp_path: Path
    ) -> None:
        """L3 (R5): silent reporting station -> exit 3, unknown records, action; delivered not."""
        import asyncio

        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 8, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(
                tmp_path / "l3.toml",
                station_names=("Silent Field", "Delivered Waiting"),
            )
            csrf = {"X-Silvasonic-Csrf": "1"}

            # 1. Silent Field: written -> delivered -> reports -> becomes `reporting` -> 30d silent.
            sid_s = ledger.generate_uuid7()
            tid_s, pref_s, sec_s = _register_and_mint(tc, sid_s, name="Silent Field")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_s,
                name="Silent Field",
                host="silvasonic-silent-field",
                timestamp=_iso(t0 - dt.timedelta(hours=2)),
                token_id=tid_s,
                token_prefix=pref_s,
                token_status="minted",
            )
            _append_ledger_event(
                batch,
                event="delivered",
                station_id=sid_s,
                name="Silent Field",
                host="silvasonic-silent-field",
                timestamp=_iso(t0 - dt.timedelta(hours=1)),
                token_id=tid_s,
                token_prefix=pref_s,
                token_status="minted",
            )
            assert (
                tc.patch(
                    f"/api/v1/stations/{sid_s}", json={"lifecycle": "delivered"}, headers=csrf
                ).status_code
                == 200
            )
            assert (
                _submit_report(
                    tc, sec_s, _make_report(sid_s, station_name="Silent Field", sent_at=t0)
                )
                == 204
            )

            # 2. Delivered Waiting: benched at t0, delivered, waiting 30d before field deployment.
            sid_d = ledger.generate_uuid7()
            tid_d, pref_d, sec_d = _register_and_mint(tc, sid_d, name="Delivered Waiting")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_d,
                name="Delivered Waiting",
                host="silvasonic-delivered-waiting",
                timestamp=_iso(t0 - dt.timedelta(hours=2)),
                token_id=tid_d,
                token_prefix=pref_d,
                token_status="minted",
            )
            assert (
                _submit_report(
                    tc,
                    sec_d,
                    _make_report(
                        sid_d,
                        station_name="Delivered Waiting",
                        sent_at=t0 - dt.timedelta(hours=1, minutes=30),
                    ),
                )
                == 204
            )
            _append_ledger_event(
                batch,
                event="delivered",
                station_id=sid_d,
                name="Delivered Waiting",
                host="silvasonic-delivered-waiting",
                timestamp=_iso(t0 - dt.timedelta(hours=1)),
                token_id=tid_d,
                token_prefix=pref_d,
                token_status="minted",
            )
            clock.advance(minutes=6)
            assert (
                tc.patch(
                    f"/api/v1/stations/{sid_d}", json={"lifecycle": "delivered"}, headers=csrf
                ).status_code
                == 200
            )

            # Advance 30 days and let the real fleet server mark Silent Field as silent!
            clock.advance(days=30)
            asyncio.run(app.state.watch.judge_once())

            s_doc = tc.get(f"/api/v1/stations/{sid_s}").json()
            assert s_doc["lifecycle"] == "reporting" and s_doc["state"] == "silent"

            report = lifecycle.inspect_batch_status(
                batch, fleet_admin_url=ADMIN_URL, fleet_transport=_asgi_transport(tc), now=clock.now
            )
            by_name = {r.name: r for r in report.stations}
            row_s = by_name["Silent Field"]
            row_d = by_name["Delivered Waiting"]

            assert report.exit_code == lifecycle.EXIT_ATTENTION
            assert row_s.silent is True
            assert row_s.recording is None
            assert row_s.needs_attention is True
            act_s = (row_s.action or "").lower()
            assert "station is silent" in act_s, act_s
            assert _iso(t0).lower() in act_s, act_s
            assert "power" in act_s and "network" in act_s and "microphone" in act_s, act_s

            table = lifecycle.format_status_report(report)
            silent_line = next(ln for ln in table.splitlines() if ln.startswith("Silent Field"))
            assert "unknown" in silent_line and "yes" not in silent_line, silent_line

            # Delivered station that has not reported from field yet is NOT called silent!
            assert row_d.lifecycle == "delivered"
            assert row_d.silent is False
            assert row_d.needs_attention is False
            assert row_d.action is None

    def test_r3_l5_deliver_unseen_refuses_reported_not_recording_and_names_way(
        self, tmp_path: Path
    ) -> None:
        """L5 (R7): --station X --unseen refuses a station that reported 0/1 and names the fix."""
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 8, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "l5.toml", station_names=("No Mic",))
            sid = ledger.generate_uuid7()
            tid, pref, sec = _register_and_mint(tc, sid, name="No Mic")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid,
                name="No Mic",
                host="silvasonic-no-mic",
                timestamp=_iso(t0 - dt.timedelta(hours=1)),
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            assert (
                _submit_report(
                    tc,
                    sec,
                    _make_report(
                        sid,
                        station_name="No Mic",
                        sent_at=t0 - dt.timedelta(minutes=30),
                        recording_count=0,
                        expected_count=1,
                    ),
                )
                == 204
            )
            res = lifecycle.deliver_batch(
                batch,
                station_name="No Mic",
                unseen=True,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(tc),
                confirm_fn=lambda _p: pytest.fail("must not deliver reported 0/1 with --unseen"),
                now=t0,
            )
            assert res.exit_code == lifecycle.EXIT_ATTENTION
            assert res.outcomes[0].status == "stayed_behind"
            reason = (res.outcomes[0].reason or "").lower()
            assert "--unseen" in reason and "never reported" in reason, reason
            assert "microphone" in reason and "next report" in reason, reason
            assert tc.get(f"/api/v1/stations/{sid}").json()["lifecycle"] == "prepared"

    def test_r3_l6_delivering_second_time_preserves_refused_replace_marks(
        self, tmp_path: Path
    ) -> None:
        """L6: delivering again releases the claim while keeping refused-attempt marks."""
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 8, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "l6.toml", station_names=("Restored Server",))
            lp = ledger.ledger_path_for_batch(batch)
            sid = ledger.generate_uuid7()
            tid, pref, sec = _register_and_mint(tc, sid, name="Restored Server")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid,
                name="Restored Server",
                host="silvasonic-restored-server",
                timestamp=_iso(t0 - dt.timedelta(hours=3)),
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            _append_ledger_event(
                batch,
                event="delivered",
                station_id=sid,
                name="Restored Server",
                host="silvasonic-restored-server",
                timestamp=_iso(t0 - dt.timedelta(hours=2)),
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            # Refused replace attempt recorded after `delivered` and marked refused in claims.
            ledger.reserve_station_for_replace(
                lp,
                batch_id="bench-2027",
                candidates=[("Restored Server", "silvasonic-restored-server")],
                station_name="Restored Server",
            )
            st_ev = ledger.record_write_started(
                lp,
                batch_id="bench-2027",
                station_id=sid,
                name="Restored Server",
                host="silvasonic-restored-server",
                bundle_release="0.14.0",
                bundle_sha256="a" * 64,
                token_status="minted",
            )
            ledger.mark_started_refused(lp, "Restored Server", attempt_id=st_ev.attempt_id)
            ledger.release_station_reservation(lp, "Restored Server")

            # Server restored from backup -> lifecycle is `prepared` again, reported 30 min ago.
            assert (
                _submit_report(
                    tc,
                    sec,
                    _make_report(
                        sid, station_name="Restored Server", sent_at=t0 - dt.timedelta(minutes=30)
                    ),
                )
                == 204
            )
            clock.advance(minutes=6)
            tr = _asgi_transport(tc)

            before = lifecycle.inspect_batch_status(
                batch, fleet_admin_url=ADMIN_URL, fleet_transport=tr, now=clock.now
            )
            assert "provision.py deliver" in (before.stations[0].action or "")
            assert "unfinished replace" not in (before.stations[0].action or "").lower()

            deliv = lifecycle.deliver_batch(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                confirm_fn=lambda _p: "y",
                now=clock.now,
            )
            assert deliv.exit_code == lifecycle.EXIT_OK

            after = lifecycle.inspect_batch_status(
                batch, fleet_admin_url=ADMIN_URL, fleet_transport=tr, now=clock.now
            )
            assert "unfinished replace" not in (after.stations[0].action or "").lower(), (
                after.stations[0].action
            )
            assert after.exit_code == lifecycle.EXIT_OK


class TestPv8LifecycleFindings:
    """Red-first tests for pv8 R2 (L2), R3 (L3), and R6 (L6)."""

    def test_r2_l2_unseen_replaced_medium_names_replacement_once_and_guide_matches(
        self, tmp_path: Path
    ) -> None:
        """R2 (L2): --unseen distinguishes replacement medium vs never-reported, warns once."""
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 9, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(
                tmp_path / "r2.toml",
                station_names=("Replaced One", "Never Reported"),
            )
            sid_rep = ledger.generate_uuid7()
            tid_rep, pref_rep, sec_rep = _register_and_mint(tc, sid_rep, name="Replaced One")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_rep,
                name="Replaced One",
                host="silvasonic-replaced-one",
                timestamp=_iso(t0),
                token_id=tid_rep,
                token_prefix=pref_rep,
                token_status="minted",
            )
            clock.advance(minutes=2)
            assert (
                _submit_report(
                    tc,
                    sec_rep,
                    _make_report(sid_rep, station_name="Replaced One", sent_at=clock.now),
                )
                == 204
            )
            clock.advance(minutes=8)
            _append_ledger_event(
                batch,
                event="replaced",
                station_id=sid_rep,
                name="Replaced One",
                host="silvasonic-replaced-one",
                timestamp=_iso(clock.now),
                token_id=tid_rep,
                token_prefix=pref_rep,
                token_status="minted",
            )

            sid_never = ledger.generate_uuid7()
            tid_never, pref_never, _sec_never = _register_and_mint(
                tc, sid_never, name="Never Reported"
            )
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_never,
                name="Never Reported",
                host="silvasonic-never-reported",
                timestamp=_iso(clock.now),
                token_id=tid_never,
                token_prefix=pref_never,
                token_status="minted",
            )
            clock.advance(minutes=11)
            tr = _asgi_transport(tc)

            # 1. Replaced medium that had reported before: says replacement medium, not never been
            #    seen, and prints the warning exactly once.
            rep_prompts: list[str] = []
            rep_msgs: list[str] = []
            res_rep = lifecycle.deliver_batch(
                batch,
                station_name="Replaced One",
                unseen=True,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                confirm_fn=lambda p: (rep_prompts.append(p), "y")[1],
                progress_fn=rep_msgs.append,
                now=clock.now,
            )
            assert res_rep.exit_code == lifecycle.EXIT_OK
            rep_text = "\n".join([*rep_prompts, *rep_msgs]).lower()
            assert "replacement medium" in rep_text, rep_text
            assert "never been seen" not in rep_text, rep_text
            assert rep_text.count("warning:") == 1, rep_text
            assert rep_text.count("first alarm") == 1, rep_text

            # 2. Never-reported station: says "never been seen", not "replacement medium", once.
            never_prompts: list[str] = []
            never_msgs: list[str] = []
            res_never = lifecycle.deliver_batch(
                batch,
                station_name="Never Reported",
                unseen=True,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                confirm_fn=lambda p: (never_prompts.append(p), "y")[1],
                progress_fn=never_msgs.append,
                now=clock.now,
            )
            assert res_never.exit_code == lifecycle.EXIT_OK
            never_text = "\n".join([*never_prompts, *never_msgs]).lower()
            assert "never been seen" in never_text, never_text
            assert "replacement medium" not in never_text, never_text
            assert never_text.count("warning:") == 1, never_text
            assert never_text.count("first alarm") == 1, never_text

        # 3. Provisioning guide's sentence on --unseen matches (covers replacement medium too).
        guide = (REPO_ROOT / "docs" / "deployment" / "provisioning.md").read_text(encoding="utf-8")
        unseen_lines = [line for line in guide.splitlines() if "`--unseen`" in line]
        assert unseen_lines, "provisioning.md must document --unseen"
        eligibility = next((line for line in unseen_lines if "applies only" in line.lower()), "")
        assert eligibility, unseen_lines
        assert "replacement medium" in eligibility.lower(), eligibility
        assert "never reported" in eligibility.lower(), eligibility

    def test_r2_l1_deliver_unseen_on_reported_not_recording_names_replacement_medium_too(
        self, tmp_path: Path
    ) -> None:
        """L1 (R2): --unseen refusal on reported 0/1 station names replacement medium too."""
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 9, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with tc:
            batch = _write_batch_toml(tmp_path / "l1.toml", station_names=("No Mic L1",))
            sid = ledger.generate_uuid7()
            tid, pref, sec = _register_and_mint(tc, sid, name="No Mic L1")
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid,
                name="No Mic L1",
                host="silvasonic-no-mic-l1",
                timestamp=_iso(t0 - dt.timedelta(hours=1)),
                token_id=tid,
                token_prefix=pref,
                token_status="minted",
            )
            assert (
                _submit_report(
                    tc,
                    sec,
                    _make_report(
                        sid,
                        station_name="No Mic L1",
                        sent_at=t0 - dt.timedelta(minutes=30),
                        recording_count=0,
                        expected_count=1,
                    ),
                )
                == 204
            )
            res = lifecycle.deliver_batch(
                batch,
                station_name="No Mic L1",
                unseen=True,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(tc),
                confirm_fn=lambda _p: pytest.fail("must not deliver reported 0/1 with --unseen"),
                now=t0,
            )
            assert res.outcomes[0].status == "stayed_behind"
            reason = (res.outcomes[0].reason or "").lower()
            assert "--unseen" in reason and "never reported" in reason, reason
            assert "replacement medium" in reason, reason

    def test_r3_l3_deliver_and_status_name_same_next_command_for_every_state(
        self, tmp_path: Path
    ) -> None:
        """R3 (L3): status and deliver share one command decision for every ledger/server state."""
        import os
        import re
        from collections.abc import Callable, Sequence

        from _provision import ledger, lifecycle

        cmd_re = re.compile(r"provision\.py (write|enrol|replace|deliver|retire|status)\b")
        t0 = dt.datetime(2027, 9, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)

        def _server_doc(
            sid: str,
            name: str,
            *,
            lc: str,
            last_report_at: str | None = None,
            rec: tuple[int, int] | None = (1, 1),
            slot_accepted: bool = True,
            silent: bool = False,
        ) -> dict[str, Any]:
            state = "silent" if silent else ("ok" if last_report_at else "pending")
            doc: dict[str, Any] = {
                "id": sid,
                "name": name,
                "state": state,
                "lifecycle": lc,
                "first_report_at": last_report_at,
                "last_report_at": last_report_at,
                "silent_since": last_report_at if silent else None,
                "report": None,
            }
            if last_report_at is not None:
                rec_count, exp_count = rec if rec is not None else (1, 1)
                doc["report"] = {
                    "sent_at": last_report_at,
                    "station": {
                        "id": sid,
                        "name": name,
                        "software": {
                            "version": "0.14.0",
                            "slot": {"booted": "b", "accepted": slot_accepted},
                        },
                    },
                    "status": {
                        "recording": {
                            "recording_count": rec_count,
                            "expected_count": exp_count,
                        }
                    },
                }
            return doc

        def _fake_transport(
            docs_by_id: dict[str, dict[str, Any]],
            alerts: list[dict[str, Any]] | None = None,
        ) -> Callable[
            [str, str, Mapping[str, str], bytes | None, float], tuple[int, Mapping[str, str], bytes]
        ]:
            def _tr(
                method: str,
                url: str,
                _headers: Mapping[str, str],
                body: bytes | None,
                _timeout: float,
            ) -> tuple[int, Mapping[str, str], bytes]:
                if method == "GET" and "/stations?" in url:
                    return (
                        200,
                        {},
                        json.dumps(
                            {"items": list(docs_by_id.values()), "next_cursor": None}
                        ).encode(),
                    )
                if method == "GET" and "/alerts?" in url:
                    return (
                        200,
                        {},
                        json.dumps({"items": alerts or [], "next_cursor": None}).encode(),
                    )
                if method == "PATCH" and "/stations/" in url:
                    sid = url.rsplit("/stations/", 1)[1]
                    if sid in docs_by_id:
                        req = json.loads((body or b"{}").decode())
                        updated = {**docs_by_id[sid], "lifecycle": req["lifecycle"]}
                        docs_by_id[sid] = updated
                        return 200, {}, json.dumps(updated).encode()
                    return 404, {}, b'{"detail":"not found"}'
                return 404, {}, b'{"detail":"not found"}'

            return _tr

        def _case(
            case_id: str,
            *,
            events: Sequence[dict[str, Any]],
            server: dict[str, Any] | None,
            live_claim: bool = False,
            duplicate_alert: bool = False,
            expected_cmd: str | None = None,
            expected_cmds: tuple[str, ...] | None = None,
            expected_deliver_status: str,
            status_only_diagnostic: bool = False,
            expected_deliver_exit: int | None = None,
        ) -> None:
            case_dir = tmp_path / case_id
            case_dir.mkdir()
            st_name = f"St {case_id}"
            host = f"silvasonic-st-{case_id.replace('_', '-')}"
            batch = _write_batch_toml(case_dir / "batch.toml", station_names=(st_name,))
            sid = ledger.generate_uuid7()
            for ev in events:
                _append_ledger_event(
                    batch,
                    station_id=sid,
                    name=st_name,
                    host=host,
                    **ev,
                )
            lp = ledger.ledger_path_for_batch(batch)
            if live_claim:
                # Claim held by a distinct live PID (parent PID) so deliver sees it as foreign.
                claims_path = ledger._claims_path_for_ledger(lp)
                claims_path.write_text(
                    json.dumps(
                        {
                            st_name: {
                                "pid": os.getppid(),
                                "station_id": sid,
                            }
                        }
                    ),
                    encoding="utf-8",
                )

            docs: dict[str, dict[str, Any]] = {}
            if server is not None:
                docs[sid] = _server_doc(sid, st_name, **server)
            alerts: list[dict[str, Any]] = []
            if duplicate_alert:
                alerts.append(
                    {
                        "id": ledger.generate_uuid7(),
                        "station_id": sid,
                        "code": "station.duplicate",
                        "state": "active",
                        "params": {
                            "board_serial": "SER-B",
                            "previous_board_serial": "SER-A",
                        },
                    }
                )

            # For live_claim cases, add a second healthy station so multi-station deliver does
            # not raise LedgerError for "every station claimed".
            if live_claim:
                batch = _write_batch_toml(
                    case_dir / "batch.toml", station_names=(st_name, "Other Ready")
                )
                other_sid = ledger.generate_uuid7()
                _append_ledger_event(
                    batch,
                    event="written",
                    station_id=other_sid,
                    name="Other Ready",
                    host="silvasonic-other-ready",
                    timestamp=_iso(t0 - dt.timedelta(hours=1)),
                    token_id=ledger.generate_uuid7(),
                    token_prefix="sft_OTHR",
                    token_status="minted",
                )
                docs[other_sid] = _server_doc(
                    other_sid,
                    "Other Ready",
                    lc="delivered",
                    last_report_at=_iso(t0 - dt.timedelta(minutes=20)),
                )

            tr = _fake_transport(docs, alerts=alerts)
            st_report = lifecycle.inspect_batch_status(
                batch, fleet_admin_url=ADMIN_URL, fleet_transport=tr, now=clock.now
            )
            st_row = next(r for r in st_report.stations if r.name == st_name)

            deliv = lifecycle.deliver_batch(
                batch,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                confirm_fn=lambda _p: "y",
                now=clock.now,
            )
            outcome = next(o for o in deliv.outcomes if o.name == st_name)
            assert outcome.status == expected_deliver_status, (
                f"{case_id}: deliver={outcome}, status_action={st_row.action!r}"
            )

            if expected_deliver_exit is not None:
                assert deliv.exit_code == expected_deliver_exit, f"{case_id}: {deliv}"

            status_cmds = tuple(cmd_re.findall(st_row.action or ""))
            deliver_cmds = tuple(cmd_re.findall(outcome.reason or ""))
            want_cmds = (
                expected_cmds
                if expected_cmds is not None
                else (() if expected_cmd is None else (expected_cmd,))
            )

            if not want_cmds:
                assert not status_cmds, f"{case_id}: unexpected status cmd {status_cmds}"
                assert not deliver_cmds, f"{case_id}: unexpected deliver cmd {deliver_cmds}"
            elif status_only_diagnostic:
                # Diagnostics that status reports without blocking deliver (slot_unaccepted,
                # duplicate_alert, silent reporting station) still come from the shared helper.
                assert status_cmds == want_cmds, (
                    f"{case_id}: status={st_row.action!r}, expected {want_cmds!r}"
                )
                assert not deliver_cmds, f"{case_id}: unexpected deliver cmd {deliver_cmds}"
            elif expected_deliver_status in {"delivered", "healed_ledger"}:
                assert want_cmds == ("deliver",)
                assert status_cmds == ("deliver",), f"{case_id}: status={st_row.action!r}"
            else:
                assert status_cmds == want_cmds, (
                    f"{case_id}: status={st_row.action!r}, expected {want_cmds!r}"
                )
                assert deliver_cmds == want_cmds, (
                    f"{case_id}: deliver={outcome.reason!r} vs status={st_row.action!r}"
                )
                assert deliver_cmds == status_cmds, (
                    f"{case_id}: mismatch deliver={deliver_cmds} vs status={status_cmds}"
                )

        ts_old = _iso(t0 - dt.timedelta(hours=5))
        ts_seen = _iso(t0 - dt.timedelta(hours=4))
        ts_recent = _iso(t0 - dt.timedelta(minutes=5))
        ts_rep = _iso(t0 - dt.timedelta(hours=1))
        tid_a = ledger.generate_uuid7()
        tid_b = ledger.generate_uuid7()

        # Every ledger x server state worded by either status or deliver:
        _case(
            "not_written",
            events=[],
            server=None,
            expected_cmd="write",
            expected_deliver_status="stayed_behind",
        )
        _case(
            "in_progress_unwritten",
            events=[],
            server=None,
            live_claim=True,
            expected_cmd="status",
            expected_deliver_status="stayed_behind",
        )
        _case(
            "in_progress_written",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                }
            ],
            server={"lc": "prepared", "last_report_at": ts_seen},
            live_claim=True,
            expected_cmd="status",
            expected_deliver_status="stayed_behind",
        )
        _case(
            "started_no_server",
            events=[{"event": "started", "timestamp": ts_old}],
            server=None,
            expected_cmd="write",
            expected_deliver_status="stayed_behind",
        )
        _case(
            "started_prepared_unseen",
            events=[{"event": "started", "timestamp": ts_old}],
            server={"lc": "prepared", "last_report_at": None},
            expected_cmd="write",
            expected_deliver_status="stayed_behind",
        )
        _case(
            "started_prepared_seen",
            events=[{"event": "started", "timestamp": ts_old}],
            server={"lc": "prepared", "last_report_at": ts_seen},
            expected_cmd="replace",
            expected_deliver_status="stayed_behind",
        )
        _case(
            "started_delivered",
            events=[{"event": "started", "timestamp": ts_old}],
            server={"lc": "delivered", "last_report_at": ts_seen},
            expected_cmd="replace",
            expected_deliver_status="stayed_behind",
        )
        _case(
            "started_reporting",
            events=[{"event": "started", "timestamp": ts_old}],
            server={"lc": "reporting", "last_report_at": ts_seen},
            expected_cmd="replace",
            expected_deliver_status="stayed_behind",
        )
        _case(
            "started_server_retired",
            events=[{"event": "started", "timestamp": ts_old}],
            server={"lc": "retired", "last_report_at": ts_seen},
            expected_cmd="retire",
            expected_deliver_status="stayed_behind",
        )
        _case(
            "unfinished_replace",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
                {"event": "started", "timestamp": ts_rep},
            ],
            server={"lc": "prepared", "last_report_at": ts_seen},
            expected_cmd="replace",
            expected_deliver_status="stayed_behind",
        )
        _case(
            "token_pending",
            events=[{"event": "written", "timestamp": ts_old, "token_status": "pending"}],
            server={"lc": "prepared", "last_report_at": None},
            expected_cmd="enrol",
            expected_deliver_status="stayed_behind",
        )
        _case(
            "open_revocation",
            events=[
                {
                    "event": "replaced",
                    "timestamp": ts_old,
                    "token_id": tid_b,
                    "token_prefix": "sft_BBBB",
                    "token_status": "minted",
                    "unrevoked_token_ids": (tid_a,),
                }
            ],
            server={"lc": "prepared", "last_report_at": ts_seen},
            expected_cmd="enrol",
            expected_deliver_status="stayed_behind",
        )
        _case(
            "on_medium_missing_server",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                }
            ],
            server=None,
            expected_cmd="replace",
            expected_deliver_status="stayed_behind",
        )
        _case(
            "no_token_missing_server",
            events=[{"event": "written", "timestamp": ts_old, "token_status": None}],
            server=None,
            expected_cmds=("enrol", "status"),
            expected_deliver_status="stayed_behind",
        )
        _case(
            "no_token_prepared_unseen",
            events=[{"event": "written", "timestamp": ts_old, "token_status": None}],
            server={"lc": "prepared", "last_report_at": None},
            expected_cmds=("enrol", "status"),
            expected_deliver_status="stayed_behind",
        )
        _case(
            "written_server_retired",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                }
            ],
            server={"lc": "retired", "last_report_at": ts_seen},
            expected_cmd="retire",
            expected_deliver_status="stayed_behind",
            expected_deliver_exit=3,
        )
        _case(
            "ledger_retired_server_prepared",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
                {"event": "retired", "timestamp": ts_rep},
            ],
            server={"lc": "prepared", "last_report_at": ts_seen},
            expected_cmd="retire",
            expected_deliver_status="stayed_behind",
            expected_deliver_exit=3,
        )
        _case(
            "both_retired",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
                {"event": "retired", "timestamp": ts_rep},
            ],
            server={"lc": "retired", "last_report_at": ts_seen},
            expected_cmd=None,
            expected_deliver_status="stayed_behind",
            expected_deliver_exit=0,
        )
        # The server fell back to prepared (restored backup) and the station cannot go yet:
        # both commands name what has to happen first, never a `deliver` that would refuse.
        _case(
            "delivered_rolled_back_not_recording",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
                {
                    "event": "delivered",
                    "timestamp": ts_rep,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
            ],
            server={"lc": "prepared", "last_report_at": ts_seen, "rec": (0, 1)},
            expected_cmd="status",
            expected_deliver_status="stayed_behind",
        )
        _case(
            "delivered_rolled_back_unseen",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
                {
                    "event": "delivered",
                    "timestamp": ts_rep,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
            ],
            server={"lc": "prepared", "last_report_at": None},
            expected_cmds=("status", "replace"),
            expected_deliver_status="stayed_behind",
        )
        _case(
            "delivered_rolled_back_replaced_unseen",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
                {
                    "event": "delivered",
                    "timestamp": ts_seen,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
                {
                    "event": "replaced",
                    "timestamp": ts_rep,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
            ],
            server={"lc": "prepared", "last_report_at": ts_seen},
            expected_cmds=("status", "replace"),
            expected_deliver_status="stayed_behind",
        )
        _case(
            "delivered_rolled_back_no_token_unseen",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_status": None,
                },
                {
                    "event": "delivered",
                    "timestamp": ts_rep,
                    "token_status": None,
                },
            ],
            server={"lc": "prepared", "last_report_at": None},
            expected_cmds=("enrol", "status"),
            expected_deliver_status="stayed_behind",
        )
        _case(
            "no_token_replaced_unseen",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_status": None,
                },
                {
                    "event": "replaced",
                    "timestamp": ts_rep,
                    "token_status": None,
                },
            ],
            server={"lc": "prepared", "last_report_at": ts_seen},
            expected_cmds=("enrol", "status"),
            expected_deliver_status="stayed_behind",
        )
        _case(
            "ledger_delivered_server_prepared",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
                {
                    "event": "delivered",
                    "timestamp": ts_rep,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
            ],
            server={"lc": "prepared", "last_report_at": ts_seen},
            expected_cmd="deliver",
            expected_deliver_status="delivered",
        )
        _case(
            "written_server_delivered_heal",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                }
            ],
            server={"lc": "delivered", "last_report_at": ts_seen},
            expected_cmd="deliver",
            expected_deliver_status="healed_ledger",
        )
        _case(
            "both_delivered",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
                {
                    "event": "delivered",
                    "timestamp": ts_rep,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
            ],
            server={"lc": "delivered", "last_report_at": ts_seen},
            expected_cmd=None,
            expected_deliver_status="already_delivered",
        )
        _case(
            "unseen_fresh",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_recent,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                }
            ],
            server={"lc": "prepared", "last_report_at": None},
            expected_cmds=("status",),
            expected_deliver_status="stayed_behind",
        )
        _case(
            "unseen_over_10m",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                }
            ],
            server={"lc": "prepared", "last_report_at": None},
            expected_cmds=("status", "replace"),
            expected_deliver_status="stayed_behind",
        )
        _case(
            "unseen_replaced_fresh",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
                {
                    "event": "replaced",
                    "timestamp": ts_recent,
                    "token_id": tid_b,
                    "token_prefix": "sft_BBBB",
                    "token_status": "minted",
                },
            ],
            server={"lc": "prepared", "last_report_at": ts_seen},
            expected_cmds=("status",),
            expected_deliver_status="stayed_behind",
        )
        _case(
            "unseen_replaced_over_10m",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
                {
                    "event": "replaced",
                    "timestamp": ts_rep,
                    "token_id": tid_b,
                    "token_prefix": "sft_BBBB",
                    "token_status": "minted",
                },
            ],
            server={"lc": "prepared", "last_report_at": ts_seen},
            expected_cmds=("status", "replace"),
            expected_deliver_status="stayed_behind",
        )
        _case(
            "seen_not_recording",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                }
            ],
            server={"lc": "prepared", "last_report_at": ts_seen, "rec": (0, 1)},
            expected_cmds=("status",),
            expected_deliver_status="stayed_behind",
        )
        _case(
            "slot_unaccepted",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                }
            ],
            server={
                "lc": "prepared",
                "last_report_at": ts_seen,
                "rec": (1, 1),
                "slot_accepted": False,
            },
            expected_cmds=("replace",),
            expected_deliver_status="delivered",
            status_only_diagnostic=True,
        )
        _case(
            "duplicate_alert_open",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                }
            ],
            server={"lc": "prepared", "last_report_at": ts_seen, "rec": (1, 1)},
            duplicate_alert=True,
            expected_cmds=("replace",),
            expected_deliver_status="delivered",
            status_only_diagnostic=True,
        )
        _case(
            "silent_reporting",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
                {
                    "event": "delivered",
                    "timestamp": ts_rep,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                },
            ],
            server={"lc": "reporting", "last_report_at": ts_seen, "silent": True},
            expected_cmds=("status",),
            expected_deliver_status="already_delivered",
            status_only_diagnostic=True,
        )
        _case(
            "ready_to_deliver",
            events=[
                {
                    "event": "written",
                    "timestamp": ts_old,
                    "token_id": tid_a,
                    "token_prefix": "sft_AAAA",
                    "token_status": "minted",
                }
            ],
            server={"lc": "prepared", "last_report_at": ts_seen, "rec": (1, 1)},
            expected_cmd=None,
            expected_deliver_status="delivered",
        )

    def test_r6_l6_retire_404_with_ledger_token_warns_to_check_server_address_and_still_allows(
        self, tmp_path: Path
    ) -> None:
        """R6 (L6): retire 404 with minted token warns in prompt & result; without token stays."""
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 9, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, wrong_tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with wrong_tc:
            batch = _write_batch_toml(
                tmp_path / "r6.toml",
                station_names=("Minted Gone", "Pending Offline"),
            )
            sid_minted = ledger.generate_uuid7()
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_minted,
                name="Minted Gone",
                host="silvasonic-minted-gone",
                timestamp=_iso(t0),
                token_id=ledger.generate_uuid7(),
                token_prefix="sft_MINT",
                token_status="minted",
            )
            sid_pending = ledger.generate_uuid7()
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_pending,
                name="Pending Offline",
                host="silvasonic-pending-offline",
                timestamp=_iso(t0),
                token_status="pending",
            )
            lp = ledger.ledger_path_for_batch(batch)
            tr = _asgi_transport(wrong_tc)

            # 1. Ledger records a minted token, server answers 404 -> prompt and result warn
            #    about the ledger token and checking the server address, while still allowing it.
            minted_prompts: list[str] = []
            minted_msgs: list[str] = []
            res_minted = lifecycle.retire_station(
                batch,
                station_name="Minted Gone",
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                confirm_fn=lambda p: (minted_prompts.append(p), "Minted Gone")[1],
                progress_fn=minted_msgs.append,
                now=clock.now,
            )
            assert res_minted.server_existed is False
            assert res_minted.ledger_appended is True
            assert [ev.event for ev in ledger.read_ledger(lp) if ev.name == "Minted Gone"][
                -1
            ] == "retired"

            prompt_low = minted_prompts[0].lower()
            result_low = lifecycle.format_retire_result(res_minted).lower()
            for label, text in (("prompt", prompt_low), ("result", result_low)):
                assert "ledger" in text and "token" in text, f"{label}: {text}"
                assert "address" in text and "check" in text, f"{label}: {text}"
            assert "nothing was at the server" not in result_low, result_low

            # 2. Ledger has NO token, server answers 404 -> existing text stays unchanged.
            pending_prompts: list[str] = []
            pending_msgs: list[str] = []
            res_pending = lifecycle.retire_station(
                batch,
                station_name="Pending Offline",
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                confirm_fn=lambda p: (pending_prompts.append(p), "Pending Offline")[1],
                progress_fn=pending_msgs.append,
                now=clock.now,
            )
            assert res_pending.server_existed is False
            assert res_pending.ledger_appended is True
            p_prompt_low = pending_prompts[0].lower()
            p_result_low = lifecycle.format_retire_result(res_pending).lower()
            assert "check the fleet administration server address" not in p_prompt_low
            assert "nothing was at the server" in p_result_low, p_result_low
            assert "check the fleet administration server address" not in p_result_low

    def test_r6_l3_l4_retire_404_warns_prompt_and_result_only_and_distinguishes_may_exist(
        self, tmp_path: Path
    ) -> None:
        """L3 & L4 (R6): warn once in prompt and once in result (not progress); may-exist text."""
        from _provision import ledger, lifecycle

        t0 = dt.datetime(2027, 9, 1, 10, 0, 0, tzinfo=dt.UTC)
        clock = _FakeClock(t0)
        _app, wrong_tc = _make_fleet_app_and_client(tmp_path, clock=clock)
        with wrong_tc:
            batch = _write_batch_toml(
                tmp_path / "r6_l3_l4.toml",
                station_names=("Minted Twice", "May Exist Only"),
            )
            sid_m = ledger.generate_uuid7()
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_m,
                name="Minted Twice",
                host="silvasonic-minted-twice",
                timestamp=_iso(t0),
                token_id=ledger.generate_uuid7(),
                token_prefix="sft_MINT",
                token_status="minted",
            )
            sid_me = ledger.generate_uuid7()
            _append_ledger_event(
                batch,
                event="written",
                station_id=sid_me,
                name="May Exist Only",
                host="silvasonic-may-exist-only",
                timestamp=_iso(t0),
                token_status="pending",
                token_may_exist_on_server=True,
            )
            tr = _asgi_transport(wrong_tc)

            # L3: minted token warning appears once in prompt, never in progress, once in result.
            m_prompts: list[str] = []
            m_msgs: list[str] = []
            res_m = lifecycle.retire_station(
                batch,
                station_name="Minted Twice",
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                confirm_fn=lambda p: (m_prompts.append(p), "Minted Twice")[1],
                progress_fn=m_msgs.append,
                now=clock.now,
            )
            m_result = lifecycle.format_retire_result(res_m)
            needle = "check the fleet administration server address"
            assert m_prompts[0].lower().count(needle) == 1, m_prompts[0]
            assert sum(msg.lower().count(needle) for msg in m_msgs) == 0, m_msgs
            assert m_result.lower().count(needle) == 1, m_result

            # L4: token_may_exist_on_server alone says "may exist" (not "minted token"), twice.
            me_prompts: list[str] = []
            me_msgs: list[str] = []
            res_me = lifecycle.retire_station(
                batch,
                station_name="May Exist Only",
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                confirm_fn=lambda p: (me_prompts.append(p), "May Exist Only")[1],
                progress_fn=me_msgs.append,
                now=clock.now,
            )
            assert res_me.server_existed is False
            assert res_me.ledger_appended is True
            me_result = lifecycle.format_retire_result(res_me)
            for label, text in (
                ("prompt", me_prompts[0].lower()),
                ("result", me_result.lower()),
            ):
                assert "may exist" in text, f"{label}: {text}"
                assert "minted token" not in text, f"{label}: {text}"
                assert needle in text, f"{label}: {text}"
            assert sum(msg.lower().count(needle) for msg in me_msgs) == 0, me_msgs
