"""Lifecycle alarm gating (R4 / N11) and ``station.duplicate`` detection (R5)."""

import copy
import uuid
from typing import Any

import httpx
import pytest
from silvasonic.fleet import models
from silvasonic.fleet.watch import Watch
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._support import (
    PREFIX,
    Contract,
    FakeClock,
    Fleet,
    Outbox,
    bearer,
    build_report,
    iso,
    new_station_id,
)

STATIONS = PREFIX + "/stations"
REPORTS = PREFIX + "/reports"
TOKENS = PREFIX + "/station-tokens"
ALERTS = PREFIX + "/alerts"

type Sessions = async_sessionmaker[AsyncSession]


async def _prepare_with_token(
    client: httpx.AsyncClient, name: str, *, group: str = "batch-a"
) -> tuple[str, str]:
    station_id = new_station_id()
    reg = await client.put(f"{STATIONS}/{station_id}", json={"name": name, "group": group})
    assert reg.status_code == 201, reg.text
    tok = await client.post(TOKENS, json={"name": name, "station_id": station_id})
    assert tok.status_code == 201, tok.text
    return station_id, str(tok.json()["token"])


def _with_serial(report: dict[str, Any], serial: str | None) -> dict[str, Any]:
    copy_doc = copy.deepcopy(report)
    copy_doc["station"]["hardware"]["serial_number"] = serial
    return copy_doc


def _critical_storage_alert(station_id: str, raised_at: str) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{station_id}/storage.critical")),
        "code": "storage.critical",
        "severity": "critical",
        "state": "active",
        "subject": None,
        "params": {"used_percent": 94.0},
        "raised_at": raised_at,
        "acknowledged_at": None,
        "acknowledged_by": None,
        "resolved_at": None,
    }


@pytest.mark.integration
class TestLifecycleAlarms:
    """R4: no silence alarms before reporting; critical conditions shown and not sent."""

    async def test_prepared_and_delivered_raise_no_silence_and_hold_critical_pushes(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        station_id, secret = await _prepare_with_token(client, "Bench Alpha")

        # Bench report carries a critical station alert -> shown in GET /alerts, NOT sent.
        report = build_report(
            example,
            clock(),
            station_id=station_id,
            name="Bench Alpha",
            alerts=[_critical_storage_alert(station_id, iso(clock()))],
        )
        assert (await client.post(REPORTS, json=report, headers=bearer(secret))).status_code == 204
        await watch.run_once()

        alerts_res = await client.get(ALERTS, params={"station_id": station_id})
        contract.assert_conforms(alerts_res)
        items = alerts_res.json()["items"]
        assert [(a["code"], a["state"]) for a in items] == [("storage.critical", "active")]
        station_res = await client.get(f"{STATIONS}/{station_id}")
        assert station_res.json()["alerts"] == {"critical_count": 1, "warning_count": 0}
        assert outbox.take() == []

        # Switch off for 30 minutes while still prepared -> NO station.silent, NO push.
        clock.advance(minutes=30)
        await watch.run_once()
        assert (await client.get(f"{STATIONS}/{station_id}")).json()["state"] != "silent"
        assert [
            a["code"]
            for a in (await client.get(ALERTS, params={"station_id": station_id})).json()["items"]
        ] == ["storage.critical"]
        assert outbox.take() == []

        # Deliver the station and keep it off for 2 hours -> still NO station.silent, NO push.
        assert (
            await client.patch(f"{STATIONS}/{station_id}", json={"lifecycle": "delivered"})
        ).status_code == 200
        clock.advance(hours=2)
        await watch.run_once()
        assert outbox.take() == []

        # First report in the field is healthy (no storage.critical): enters reporting,
        # bench alert enters resolve hold and must NOT be pushed while absent or when resolved.
        healthy = build_report(
            example, clock(), station_id=station_id, name="Bench Alpha", alerts=[]
        )
        assert (await client.post(REPORTS, json=healthy, headers=bearer(secret))).status_code == 204
        await watch.run_once()
        assert outbox.take() == []

        clock.advance(minutes=10)
        healthy2 = build_report(
            example, clock(), station_id=station_id, name="Bench Alpha", alerts=[]
        )
        assert (
            await client.post(REPORTS, json=healthy2, headers=bearer(secret))
        ).status_code == 204
        await watch.run_once()
        assert outbox.take() == []
        resolved = (await client.get(ALERTS, params={"station_id": station_id})).json()["items"]
        assert [(a["code"], a["state"]) for a in resolved] == [("storage.critical", "resolved")]

    async def test_ten_stations_prepared_off_delivered_reporting_and_one_left_off_n11(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """Server half of N11 (ADR-0057 §2.10): 10 prepared stations stay quiet until reporting."""
        stations = [await _prepare_with_token(client, f"Batch Station {i:02d}") for i in range(10)]

        # 1. All 10 report at the bench.
        for sid, secret in stations:
            doc = build_report(example, clock(), station_id=sid)
            assert (await client.post(REPORTS, json=doc, headers=bearer(secret))).status_code == 204
        await watch.run_once()
        assert outbox.take() == []

        # 2. All 10 switched off for 30 minutes (> 15 min silence) while prepared -> 0 alarms.
        clock.advance(minutes=30)
        await watch.run_once()
        assert (await client.get(ALERTS)).json()["items"] == []
        assert outbox.take() == []

        # 3. Mark all 10 delivered.
        for sid, _ in stations:
            res = await client.patch(f"{STATIONS}/{sid}", json={"lifecycle": "delivered"})
            assert res.status_code == 200

        # 4. In transit for 2 hours -> 0 alarms.
        clock.advance(hours=2)
        await watch.run_once()
        assert (await client.get(ALERTS)).json()["items"] == []
        assert outbox.take() == []

        # 5. All 10 switched on in the field and report -> transition to reporting, 0 alarms.
        for sid, secret in stations:
            doc = build_report(example, clock(), station_id=sid)
            assert (await client.post(REPORTS, json=doc, headers=bearer(secret))).status_code == 204
        await watch.run_once()
        assert (await client.get(ALERTS)).json()["items"] == []
        assert outbox.take() == []

        # 6. Station 0 is left off for 15 minutes while stations 1..9 keep reporting -> 1 alarm!
        clock.advance(minutes=14)
        for sid, secret in stations[1:]:
            doc = build_report(example, clock(), station_id=sid)
            assert (await client.post(REPORTS, json=doc, headers=bearer(secret))).status_code == 204
        clock.advance(minutes=1)
        await watch.run_once()

        alerts = (await client.get(ALERTS)).json()["items"]
        assert len(alerts) == 1
        assert alerts[0]["station_id"] == stations[0][0]
        assert alerts[0]["code"] == "station.silent"
        messages = outbox.take()
        assert len(messages) == 1
        assert messages[0].urgent is True

    async def test_retiring_a_reporting_station_resolves_active_alerts_without_sending(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        station = await fleet.add("Retiring Field")
        clock.advance(minutes=15)
        await watch.run_once()
        assert len(outbox.take()) == 1

        assert (
            await client.patch(f"{STATIONS}/{station.id}", json={"lifecycle": "retired"})
        ).status_code == 200
        await watch.run_once()

        [alert] = (await client.get(ALERTS, params={"station_id": station.id})).json()["items"]
        assert alert["state"] == "resolved"
        assert alert["params"]["resolution"] == "retired"
        assert outbox.take() == []

    async def test_bench_alert_is_not_pushed_after_field_report_with_null_alerts(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """Review finding 2a: alerts: null in the field must never push an old bench alert."""
        station_id, secret = await _prepare_with_token(client, "Bench Null Alerts")
        bench = build_report(
            example,
            clock(),
            station_id=station_id,
            name="Bench Null Alerts",
            alerts=[_critical_storage_alert(station_id, iso(clock()))],
        )
        assert (await client.post(REPORTS, json=bench, headers=bearer(secret))).status_code == 204
        await watch.run_once()
        assert outbox.take() == []

        clock.advance(minutes=10)
        assert (
            await client.patch(f"{STATIONS}/{station_id}", json={"lifecycle": "delivered"})
        ).status_code == 200
        clock.advance(hours=2)

        # First field report has alerts=None -> enters reporting; bench alert stays unsent.
        no_alerts = build_report(
            example, clock(), station_id=station_id, name="Bench Null Alerts", alerts=None
        )
        assert (
            await client.post(REPORTS, json=no_alerts, headers=bearer(secret))
        ).status_code == 204
        await watch.run_once()
        assert outbox.take() == []

        # Healthy report starts hold, then alerts=None clears absent_since: still never sent.
        clock.advance(minutes=1)
        healthy = build_report(
            example, clock(), station_id=station_id, name="Bench Null Alerts", alerts=[]
        )
        assert (await client.post(REPORTS, json=healthy, headers=bearer(secret))).status_code == 204
        await watch.run_once()
        assert outbox.take() == []

        clock.advance(minutes=1)
        no_alerts_again = build_report(
            example, clock(), station_id=station_id, name="Bench Null Alerts", alerts=None
        )
        assert (
            await client.post(REPORTS, json=no_alerts_again, headers=bearer(secret))
        ).status_code == 204
        await watch.run_once()
        assert outbox.take() == []

    async def test_bench_alert_is_not_pushed_when_send_round_reads_before_judge_pass(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """Review finding 2b: send_due between report commit and judge_once sends nothing."""
        station_id, secret = await _prepare_with_token(client, "Bench Race")
        bench = build_report(
            example,
            clock(),
            station_id=station_id,
            name="Bench Race",
            alerts=[_critical_storage_alert(station_id, iso(clock()))],
        )
        assert (await client.post(REPORTS, json=bench, headers=bearer(secret))).status_code == 204
        await watch.run_once()
        assert outbox.take() == []

        clock.advance(minutes=10)
        assert (
            await client.patch(f"{STATIONS}/{station_id}", json={"lifecycle": "delivered"})
        ).status_code == 200
        clock.advance(hours=2)

        # Report commits lifecycle='reporting', and a send round runs before judge_once().
        healthy = build_report(
            example, clock(), station_id=station_id, name="Bench Race", alerts=[]
        )
        assert (await client.post(REPORTS, json=healthy, headers=bearer(secret))).status_code == 204
        await watch.send_due()
        assert outbox.take() == []

    async def test_retiring_sent_alert_marks_suppress_push_leaving_pending_resolve_index(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        """Review finding 5b: retired station's resolved alert leaves the pending-resolve queue."""
        station = await fleet.add("Retire Index")
        clock.advance(minutes=15)
        await watch.run_once()
        assert len(outbox.take()) == 1

        assert (
            await client.patch(f"{STATIONS}/{station.id}", json={"lifecycle": "retired"})
        ).status_code == 200
        await watch.run_once()
        assert outbox.take() == []

        async with sessions() as session:
            [alert] = (
                (
                    await session.execute(
                        select(models.Alert).where(models.Alert.station_id == uuid.UUID(station.id))
                    )
                )
                .scalars()
                .all()
            )
        assert alert.resolved_at is not None
        assert alert.suppress_push is True

    async def test_budget_held_alert_on_reporting_station_still_pushes_when_budget_frees_in_hold(
        self,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        """Review finding 6: budget-held alert on a reporting station still pushes during hold."""
        station = await fleet.add("Budget Field")

        # Exhaust default per-code push budget (4/hour) with 4 distinct resolved episodes:
        # raises at T+1m, T+13m, T+25m, T+37m; all resolved by T+48m.
        for i in range(4):
            clock.advance(minutes=1)
            code_alert = _critical_storage_alert(f"{station.id}-{i}", iso(clock()))
            await fleet.report(station, alerts=[code_alert])
            await watch.run_once()
            assert len(outbox.take()) == 1

            clock.advance(minutes=1)
            await fleet.report(station, alerts=[])
            await watch.run_once()
            clock.advance(minutes=10)
            await fleet.report(station, alerts=[])
            await watch.run_once()
            assert len(outbox.take()) == 1

        # 5th occurrence at T+54m is held by push budget (4 raises still within the last hour).
        clock.advance(minutes=6)
        fifth = _critical_storage_alert(f"{station.id}-fifth", iso(clock()))
        await fleet.report(station, alerts=[fifth])
        await watch.run_once()
        assert outbox.take() == []

        # Condition clears at T+55m -> enters 10-minute resolve hold (absent_since set).
        clock.advance(minutes=1)
        await fleet.report(station, alerts=[])
        await watch.run_once()
        assert outbox.take() == []

        # At T+62m (7m into the 10m hold; 61m after raise #1), budget frees while still active.
        clock.advance(minutes=7)
        await watch.run_once()
        messages = outbox.take()
        assert len(messages) == 1
        assert messages[0].urgent is True

    async def test_bench_alert_still_present_in_field_is_pushed_when_reporting(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """Review 3 finding 1 (Scenario A): persistent bench condition pushes once reporting."""
        station_id, secret = await _prepare_with_token(client, "Bench Persists")
        bench_alert = _critical_storage_alert(station_id, iso(clock()))
        bench = build_report(
            example,
            clock(),
            station_id=station_id,
            name="Bench Persists",
            alerts=[bench_alert],
        )
        assert (await client.post(REPORTS, json=bench, headers=bearer(secret))).status_code == 204
        await watch.run_once()
        assert outbox.take() == []

        clock.advance(minutes=10)
        assert (
            await client.patch(f"{STATIONS}/{station_id}", json={"lifecycle": "delivered"})
        ).status_code == 200
        clock.advance(hours=2)

        # First field report moves station to reporting while the condition is still present.
        field = build_report(
            example,
            clock(),
            station_id=station_id,
            name="Bench Persists",
            alerts=[bench_alert],
        )
        assert (await client.post(REPORTS, json=field, headers=bearer(secret))).status_code == 204
        await watch.run_once()

        station_doc = (await client.get(f"{STATIONS}/{station_id}")).json()
        assert station_doc["lifecycle"] == "reporting"
        assert station_doc["alerts"]["critical_count"] == 1

        sent = outbox.take()
        assert len(sent) == 1
        assert sent[0].urgent is True
        assert "storage.critical" in sent[0].title

        # When the condition clears in the field, the resolve notification leaves normally.
        clock.advance(minutes=1)
        healthy = build_report(
            example, clock(), station_id=station_id, name="Bench Persists", alerts=[]
        )
        assert (await client.post(REPORTS, json=healthy, headers=bearer(secret))).status_code == 204
        await watch.run_once()
        clock.advance(minutes=10)
        healthy_after = build_report(
            example, clock(), station_id=station_id, name="Bench Persists", alerts=[]
        )
        assert (
            await client.post(REPORTS, json=healthy_after, headers=bearer(secret))
        ).status_code == 204
        await watch.run_once()

        resolved_msgs = outbox.take()
        assert len(resolved_msgs) == 1
        assert resolved_msgs[0].urgent is False


@pytest.mark.integration
class TestStationDuplicate:
    """R5: ``station.duplicate`` judged from serial flips; single change shown and not sent."""

    async def test_flip_of_two_serials_raises_and_resolves_after_window_plus_hold(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        serial_a = "10000000aaaa1111"
        serial_b = "10000000bbbb2222"

        # First report with serial A.
        station = await fleet.add("Clone Watch")
        clock.advance(minutes=1)
        r_a1 = _with_serial(
            build_report(example, clock(), station_id=station.id, name=station.name), serial_a
        )
        assert (
            await client.post(REPORTS, json=r_a1, headers=bearer(station.secret))
        ).status_code == 204
        await watch.run_once()
        assert outbox.take() == []

        # Serial changes to B -> single change, NOT a flip yet.
        clock.advance(minutes=1)
        r_b = _with_serial(
            build_report(example, clock(), station_id=station.id, name=station.name), serial_b
        )
        assert (
            await client.post(REPORTS, json=r_b, headers=bearer(station.secret))
        ).status_code == 204
        await watch.run_once()
        assert (await client.get(ALERTS)).json()["items"] == []
        assert outbox.take() == []

        # Serial A comes back within 15 minutes -> FLIP!
        # Intake writes ONLY the station row (zero alert rows before watch.run_once()).
        clock.advance(minutes=1)
        flip_at = clock()
        r_a2 = _with_serial(
            build_report(example, clock(), station_id=station.id, name=station.name), serial_a
        )
        assert (
            await client.post(REPORTS, json=r_a2, headers=bearer(station.secret))
        ).status_code == 204
        async with sessions() as session:
            row = await session.get(models.Station, uuid.UUID(station.id))
            assert row is not None
            assert row.duplicate_seen_at == flip_at
            pre_judge_alerts = (await session.execute(select(models.Alert))).scalars().all()
        assert pre_judge_alerts == []

        # Judging raises station.duplicate naming both serials and sends one urgent message.
        await watch.run_once()
        alerts_res = await client.get(ALERTS)
        contract.assert_conforms(alerts_res)
        [alert] = alerts_res.json()["items"]
        assert alert["code"] == "station.duplicate"
        assert alert["severity"] == "critical"
        assert alert["state"] == "active"
        assert alert["subject"] is None
        assert {alert["params"]["board_serial"], alert["params"]["previous_board_serial"]} == {
            serial_a,
            serial_b,
        }
        [raised_msg] = outbox.take()
        assert raised_msg.urgent is True
        assert serial_a in raised_msg.body and serial_b in raised_msg.body

        # Only board A keeps reporting. Still active at 15m + 9m59s (24m59s after flip).
        clock.advance(minutes=14)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), serial_a
            ),
            headers=bearer(station.secret),
        )
        await watch.run_once()
        clock.advance(minutes=10, seconds=59)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), serial_a
            ),
            headers=bearer(station.secret),
        )
        await watch.run_once()
        [still_active] = (await client.get(ALERTS)).json()["items"]
        assert still_active["state"] == "active"
        assert outbox.take() == []

        # At exactly 15m + 10m (25m00s) after flip -> resolves and sends resolution message!
        clock.advance(seconds=1)
        await watch.run_once()
        [resolved] = (await client.get(ALERTS)).json()["items"]
        assert resolved["state"] == "resolved"
        assert resolved["params"]["resolution"] == "cleared"
        [resolved_msg] = outbox.take()
        assert resolved_msg.urgent is False

    async def test_report_without_serial_changes_nothing(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        station = await fleet.add("No Serial")
        clock.advance(minutes=1)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "SER-A"
            ),
            headers=bearer(station.secret),
        )
        clock.advance(minutes=1)
        changed_at = clock()
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "SER-B"
            ),
            headers=bearer(station.secret),
        )

        # Report with serial_number=None must leave all four serial columns untouched.
        clock.advance(minutes=1)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), None
            ),
            headers=bearer(station.secret),
        )
        async with sessions() as session:
            row = await session.get(models.Station, uuid.UUID(station.id))
            assert row is not None
            assert (
                row.board_serial,
                row.previous_board_serial,
                row.board_serial_changed_at,
                row.duplicate_seen_at,
            ) == ("SER-B", "SER-A", changed_at, None)

        await watch.run_once()
        assert (await client.get(ALERTS)).json()["items"] == []
        assert outbox.take() == []

        # Returning SER-A within 15 min of changed_at still flips!
        clock.advance(minutes=1)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "SER-A"
            ),
            headers=bearer(station.secret),
        )
        await watch.run_once()
        [alert] = (await client.get(ALERTS)).json()["items"]
        assert alert["code"] == "station.duplicate"

    async def test_single_serial_change_is_shown_and_not_sent(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        """A replaced board (serial changes once and stays) is shown on FleetStation, not sent."""
        station = await fleet.add("Board Swap")
        clock.advance(minutes=1)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "OLD-01"
            ),
            headers=bearer(station.secret),
        )
        clock.advance(minutes=1)
        swap_at = clock()
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "NEW-02"
            ),
            headers=bearer(station.secret),
        )
        clock.advance(minutes=1)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "NEW-02"
            ),
            headers=bearer(station.secret),
        )
        await watch.run_once()

        res = await client.get(f"{STATIONS}/{station.id}")
        assert res.status_code == 200
        contract.assert_conforms(res)
        body = res.json()
        assert body["state"] == "ok"
        assert body["previous_board_serial"] == "OLD-01"
        assert body["board_serial_changed_at"] == iso(swap_at)
        assert (await client.get(ALERTS)).json()["items"] == []
        assert outbox.take() == []

    async def test_change_back_after_15_minutes_is_not_a_flip(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        station = await fleet.add("Slow Swap")
        clock.advance(minutes=1)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "SER-1"
            ),
            headers=bearer(station.secret),
        )
        clock.advance(minutes=1)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "SER-2"
            ),
            headers=bearer(station.secret),
        )
        # Keep SER-2 reporting so station doesn't go silent, then swap back after 16 minutes.
        clock.advance(minutes=10)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "SER-2"
            ),
            headers=bearer(station.secret),
        )
        clock.advance(minutes=6)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "SER-1"
            ),
            headers=bearer(station.secret),
        )
        await watch.run_once()
        assert (await client.get(ALERTS)).json()["items"] == []
        assert outbox.take() == []

    async def test_duplicate_resolve_message_names_last_flip_not_first(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """Review finding 3: resolve message names the last flip, not the first."""
        station = await fleet.add("Long Flip")
        clock.advance(minutes=1)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "SER-A"
            ),
            headers=bearer(station.secret),
        )
        clock.advance(minutes=1)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "SER-B"
            ),
            headers=bearer(station.secret),
        )
        clock.advance(minutes=1)
        first_flip = clock()
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "SER-A"
            ),
            headers=bearer(station.secret),
        )
        await watch.run_once()
        assert len(outbox.take()) == 1

        # Continue flipping every 10 minutes for an hour.
        last_flip = first_flip
        for serial in ("SER-B", "SER-A", "SER-B", "SER-A", "SER-B", "SER-A"):
            clock.advance(minutes=10)
            last_flip = clock()
            await client.post(
                REPORTS,
                json=_with_serial(
                    build_report(example, clock(), station_id=station.id, name=station.name), serial
                ),
                headers=bearer(station.secret),
            )
            await watch.run_once()
        assert outbox.take() == []
        assert last_flip > first_flip

        # Only SER-A reports for 25 minutes -> resolves.
        clock.advance(minutes=12)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "SER-A"
            ),
            headers=bearer(station.secret),
        )
        await watch.run_once()
        clock.advance(minutes=13)
        await client.post(
            REPORTS,
            json=_with_serial(
                build_report(example, clock(), station_id=station.id, name=station.name), "SER-A"
            ),
            headers=bearer(station.secret),
        )
        await watch.run_once()

        [resolved] = (await client.get(ALERTS)).json()["items"]
        assert resolved["state"] == "resolved"
        assert resolved["params"]["duplicate_seen_at"] == iso(last_flip)
        [msg] = outbox.take()
        assert msg.urgent is False
        assert last_flip.strftime("%Y-%m-%d %H:%M UTC") in msg.body
        assert first_flip.strftime("%Y-%m-%d %H:%M UTC") not in msg.body

    async def test_bench_duplicate_still_flipping_in_field_is_pushed_when_reporting(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """Review 3 finding 1 (Scenario B): bench duplicate flipping in field pushes."""
        station_id, secret = await _prepare_with_token(client, "Bench Clones")

        # Two boards flip on the bench -> alert raised with push suppressed.
        for serial in ("BENCH-A", "BENCH-B", "BENCH-A"):
            clock.advance(minutes=1)
            report = _with_serial(
                build_report(example, clock(), station_id=station_id, name="Bench Clones"), serial
            )
            assert (
                await client.post(REPORTS, json=report, headers=bearer(secret))
            ).status_code == 204
        await watch.run_once()
        assert outbox.take() == []

        # Deliver after the 5-minute quiet period, then both boards report in the field.
        clock.advance(minutes=6)
        assert (
            await client.patch(f"{STATIONS}/{station_id}", json={"lifecycle": "delivered"})
        ).status_code == 200

        clock.advance(minutes=2)
        for serial in ("BENCH-A", "BENCH-B"):
            clock.advance(minutes=1)
            report = _with_serial(
                build_report(example, clock(), station_id=station_id, name="Bench Clones"), serial
            )
            assert (
                await client.post(REPORTS, json=report, headers=bearer(secret))
            ).status_code == 204
        await watch.run_once()

        sent = outbox.take()
        assert len(sent) == 1
        assert sent[0].urgent is True
        assert "BENCH-A" in sent[0].body
        assert "BENCH-B" in sent[0].body
