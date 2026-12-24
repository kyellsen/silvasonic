"""The watch: one message when something goes wrong, one when it is over (ADR-0047 §2.6).

The server's clock is set by the test, and the watch passes when the test
says so: ``watch.run_once()`` is what the background task does every half
minute and after every report.
"""

import asyncio
import copy
import sqlite3
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas.fleet import StationReport
from silvasonic.fleet import alerting as alerting_module
from silvasonic.fleet import messages as messages_module
from silvasonic.fleet import models
from silvasonic.fleet import watch as watch_module
from silvasonic.fleet.database import create_fleet_engine
from silvasonic.fleet.listening import Listening
from silvasonic.fleet.messages import Message
from silvasonic.fleet.notify import NotifyError
from silvasonic.fleet.reports import accept_report
from silvasonic.fleet.settings import FleetServerSettings
from silvasonic.fleet.tokens import create_token
from silvasonic.fleet.watch import Watch
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from ._support import PREFIX, T0, Contract, FakeClock, Fleet, Outbox, build_report, iso, restarted

ALERTS = PREFIX + "/alerts"
STATIONS = PREFIX + "/stations"
HEALTH = PREFIX + "/health"

type Sessions = async_sessionmaker[AsyncSession]


async def _alerts(client: httpx.AsyncClient, **params: str) -> list[dict[str, Any]]:
    response = await client.get(ALERTS, params=params)
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


async def _station(client: httpx.AsyncClient) -> dict[str, Any]:
    [item] = (await client.get(STATIONS)).json()["items"]
    station: dict[str, Any] = item
    return station


async def _count(sessions: Sessions, model: type[models.Base]) -> int:
    async with sessions() as session:
        return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


def _microphones(
    example: dict[str, Any], sent_at: datetime, *ages: timedelta
) -> list[dict[str, Any]]:
    """The example's microphones, each with a last segment of its own age."""
    microphones: list[dict[str, Any]] = copy.deepcopy(example["microphones"])
    for microphone, age in zip(microphones, ages, strict=True):
        microphone["recording"]["last_segment_at"] = iso(sent_at - age)
    return microphones


async def _until(condition: Callable[[], bool], timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "the watch did not get there in time"
        await asyncio.sleep(0.01)


FRESH = timedelta(seconds=10)
STALE = timedelta(minutes=20)


@pytest.mark.integration
class TestSilentStation:
    async def test_silence_raises_one_alert_and_sends_one_message(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        contract: Contract,
    ) -> None:
        station = await fleet.add("Garten Nord")
        clock.advance(minutes=14, seconds=59)
        await watch.run_once()
        too_early = (outbox.take(), await _alerts(client))
        clock.advance(seconds=1)

        await watch.run_once()

        assert too_early == ([], [])
        [message] = outbox.take()
        assert message.title == "Garten Nord is silent"
        assert message.urgent is True
        response = await client.get(ALERTS)
        contract.assert_conforms(response)
        [alert] = response.json()["items"]
        assert alert["station_id"] == station.id
        assert (alert["code"], alert["severity"], alert["state"]) == (
            "station.silent",
            "critical",
            "active",
        )
        assert alert["subject"] is None
        assert alert["raised_at"] == iso(clock())
        assert alert["params"] == {"last_report_at": iso(T0)}
        shown = await _station(client)
        assert shown["state"] == "silent"
        assert shown["alerts"] == {"critical_count": 1, "warning_count": 0}

    async def test_a_second_pass_sends_nothing(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        await fleet.add("Garten Nord")
        clock.advance(minutes=15)
        await watch.run_once()
        outbox.take()

        for _ in range(3):
            clock.advance(minutes=30)
            await watch.run_once()

        assert outbox.take() == []
        assert len(await _alerts(client)) == 1

    async def test_a_report_resolves_the_alert_and_sends_one_message(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        contract: Contract,
    ) -> None:
        """Up for ten days, silent for forty minutes: the connection was down."""
        station = await fleet.add("Garten Nord")
        clock.advance(minutes=15)
        await watch.run_once()
        raised_at = iso(clock())
        outbox.take()
        clock.advance(minutes=25)
        await fleet.report(station, dropped_count=39)

        await watch.run_once()
        await watch.run_once()

        [message] = outbox.take()
        assert message.title == "Garten Nord reports again"
        assert message.body == (
            "It was silent for 40 min, since 2027-01-01 06:30 UTC. "
            "The station kept running; 39 reports did not arrive."
        )
        assert message.urgent is False
        response = await client.get(ALERTS)
        contract.assert_conforms(response)
        [alert] = response.json()["items"]
        assert alert["state"] == "resolved"
        assert (alert["raised_at"], alert["resolved_at"]) == (raised_at, iso(clock()))
        assert alert["params"] == {
            "last_report_at": iso(T0),
            "resolution": "reported",
            "duration_s": 2400,
            "uptime_s": 864000,
            "dropped_count": 39,
        }
        shown = await _station(client)
        assert (shown["state"], shown["alerts"]["critical_count"]) == ("ok", 0)

    async def test_the_message_tells_a_station_that_restarted(
        self,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """Up for five minutes after forty minutes of silence: the station was off."""
        station = await fleet.add("Garten Nord")
        clock.advance(minutes=15)
        await watch.run_once()
        outbox.take()
        clock.advance(minutes=25)
        await fleet.report(station, status={**example["status"], "uptime_s": 300})

        await watch.run_once()

        [message] = outbox.take()
        assert message.body.endswith("The station restarted 5 min ago.")

    async def test_a_silence_that_returns_is_a_new_alert(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        """The list of alerts is the history: one row per occurrence."""
        station = await fleet.add("Garten Nord")
        clock.advance(minutes=15)
        await watch.run_once()
        clock.advance(minutes=5)
        await fleet.report(station)
        await watch.run_once()
        clock.advance(minutes=15)

        await watch.run_once()

        titles = [message.title for message in outbox.take()]
        assert titles == [
            "Garten Nord is silent",
            "Garten Nord reports again",
            "Garten Nord is silent",
        ]
        newest, oldest = await _alerts(client)
        assert (newest["state"], oldest["state"]) == ("active", "resolved")
        assert newest["id"] != oldest["id"]

    async def test_each_station_is_judged_by_its_own_last_report(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        awake = await fleet.add("Garten Nord")
        asleep = await fleet.add("Waldrand")
        clock.advance(minutes=14)
        await fleet.report(awake)
        clock.advance(minutes=1)

        await watch.run_once()

        assert [message.title for message in outbox.take()] == ["Waldrand is silent"]
        [alert] = await _alerts(client)
        assert alert["station_id"] == asleep.id

    async def test_the_messages_are_in_the_language_of_the_setting(
        self,
        fleet: Fleet,
        settings: FleetServerSettings,
        engine: AsyncEngine,
        clock: FakeClock,
        outbox: Outbox,
    ) -> None:
        await fleet.add("Garten Nord")
        german = settings.model_copy(
            update={"LANGUAGE": "de", "PUBLIC_URL": "https://fleet.example.org"}
        )
        clock.advance(days=-1)
        async with restarted(german, engine, clock, outbox) as server:
            clock.advance(days=1, minutes=15)

            await server.watch.run_once()

        [message] = outbox.take()
        assert message.title == "Garten Nord meldet sich nicht"
        assert message.body.endswith("\nhttps://fleet.example.org")


@pytest.mark.integration
class TestRestart:
    async def test_nothing_is_judged_silent_before_the_waiting_period_has_passed(
        self,
        fleet: Fleet,
        settings: FleetServerSettings,
        engine: AsyncEngine,
        clock: FakeClock,
        outbox: Outbox,
    ) -> None:
        """While the server was down no station could report: that is not their silence."""
        await fleet.add("Garten Nord")
        clock.advance(hours=3)
        async with restarted(settings, engine, clock, outbox) as server:
            await server.watch.run_once()
            at_start = outbox.take()
            clock.advance(minutes=14, seconds=59)
            await server.watch.run_once()
            before = outbox.take()
            clock.advance(seconds=1)

            await server.watch.run_once()

        assert (at_start, before) == ([], [])
        assert [message.title for message in outbox.take()] == ["Garten Nord is silent"]

    async def test_a_clock_set_forward_after_the_start_raises_no_silence(
        self,
        fleet: Fleet,
        settings: FleetServerSettings,
        engine: AsyncEngine,
        clock: FakeClock,
        outbox: Outbox,
    ) -> None:
        """A Pi without a real-time clock starts at its shutdown time; NTP then steps it."""
        await fleet.add("Garten Nord")
        clock.advance(minutes=1)
        async with restarted(settings, engine, clock, outbox) as server:
            await server.watch.run_once()
            clock.advance(minutes=1)
            clock.step(hours=3)
            await server.watch.run_once()
            after_step = outbox.take()
            shown = await _station(server.client)
            clock.advance(minutes=15)

            await server.watch.run_once()

        assert after_step == []
        assert shown["state"] != "silent"
        assert [message.title for message in outbox.take()] == ["Garten Nord is silent"]

    async def test_a_clock_set_forward_while_running_raises_no_silence(
        self, fleet: Fleet, watch: Watch, clock: FakeClock, outbox: Outbox
    ) -> None:
        """Stations reporting through the step are not silent by the new time."""
        station = await fleet.add("Garten Nord")
        await watch.run_once()
        clock.step(hours=2)
        await watch.run_once()
        after_step = outbox.take()
        for _ in range(4):
            clock.advance(minutes=5)
            await fleet.report(station)
            await watch.run_once()

        assert after_step == []
        assert outbox.take() == []

    async def test_an_alert_from_before_the_restart_holds_and_is_told_once(
        self,
        fleet: Fleet,
        watch: Watch,
        settings: FleetServerSettings,
        engine: AsyncEngine,
        clock: FakeClock,
        outbox: Outbox,
    ) -> None:
        """A restart neither ends a silence nor announces it a second time."""
        station = await fleet.add("Garten Nord")
        clock.advance(minutes=15)
        await watch.run_once()
        told_before = [message.title for message in outbox.take()]
        clock.advance(minutes=5)

        async with restarted(settings, engine, clock, outbox) as server:
            await server.watch.run_once()
            shown = await _station(server.client)
            filtered = await server.client.get(STATIONS, params={"state": "silent"})
            clock.advance(minutes=15)
            await server.watch.run_once()
            during = outbox.take()
            alerts = await _alerts(server.client)
            await fleet.report(station)
            await server.watch.run_once()

        assert told_before == ["Garten Nord is silent"]
        assert (shown["state"], shown["silent_since"]) == ("silent", iso(T0))
        assert len(filtered.json()["items"]) == 1
        assert during == []
        assert [alert["state"] for alert in alerts] == ["active"]
        assert [message.title for message in outbox.take()] == ["Garten Nord reports again"]


@pytest.mark.integration
class TestStalledMicrophone:
    async def test_a_stalled_microphone_on_a_reporting_station_raises_an_alert(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        station = await fleet.add(
            "Garten Nord", microphones=_microphones(example, clock(), STALE, FRESH)
        )
        stalled = example["microphones"][0]

        await watch.run_once()
        await watch.run_once()

        [message] = outbox.take()
        assert message.title == f"Garten Nord: {stalled['name']} records nothing"
        response = await client.get(ALERTS)
        contract.assert_conforms(response)
        [alert] = response.json()["items"]
        assert (alert["code"], alert["severity"], alert["state"]) == (
            "recording.stalled",
            "critical",
            "active",
        )
        assert alert["subject"] == {"type": "microphone", "id": stalled["id"]}
        assert alert["station_id"] == station.id
        assert alert["params"] == {
            "microphone_name": stalled["name"],
            "last_segment_at": iso(clock() - STALE),
        }
        shown = await _station(client)
        assert (shown["state"], shown["alerts"]["critical_count"]) == ("error", 1)

    async def test_a_newer_segment_resolves_the_alert_and_sends_one_message(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        station = await fleet.add(
            "Garten Nord", microphones=_microphones(example, clock(), STALE, FRESH)
        )
        await watch.run_once()
        outbox.take()
        clock.advance(minutes=30)
        await fleet.report(station)

        await watch.run_once()
        clock.advance(seconds=600)
        await watch.run_once()
        await watch.run_once()

        [message] = outbox.take()
        name = example["microphones"][0]["name"]
        assert message.title == f"Garten Nord: {name} records again"
        assert "It recorded nothing for 50 min" in message.body
        [alert] = await _alerts(client)
        assert alert["state"] == "resolved"
        assert alert["params"]["resolution"] == "recording"
        assert (await _station(client))["state"] == "ok"

    async def test_stall_duration_excludes_resolve_hold_when_station_keeps_reporting(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """Review Finding 5: reporting fresh segments during the 10-min hold does not add 10 min."""
        station = await fleet.add(
            "Garten Nord", microphones=_microphones(example, clock(), STALE, FRESH)
        )
        await watch.run_once()
        outbox.take()

        # Microphone resumes recording 30 min later (50 min after last segment), then keeps
        # reporting fresh segments every minute through the 600 s resolve hold.
        clock.advance(minutes=30)
        await fleet.report(station)
        await watch.run_once()
        for _ in range(10):
            clock.advance(minutes=1)
            await fleet.report(station)
            await watch.run_once()

        [message] = outbox.take()
        name = example["microphones"][0]["name"]
        assert message.title == f"Garten Nord: {name} records again"
        assert "It recorded nothing for 50 min" in message.body
        [alert] = await _alerts(client)
        assert alert["state"] == "resolved"
        assert alert["params"]["resolution"] == "recording"
        assert 2950 <= alert["params"]["duration_s"] <= 3010

    async def test_stall_duration_not_understated_when_last_segment_at_pauses_during_hold(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """Round 3 Finding 3: single recovery segment followed by pause keeps 21 min duration."""
        station = await fleet.add(
            "Garten Nord", microphones=_microphones(example, clock(), STALE, FRESH)
        )
        await watch.run_once()
        outbox.take()

        # 1 min later (21 min since pre-stall segment), mic 0 writes one segment and pauses
        # for the entire 10-minute resolve hold while the station keeps reporting every minute.
        clock.advance(minutes=1)
        recovery_seg = clock()
        mics = copy.deepcopy(example["microphones"])
        mics[0]["recording"]["last_segment_at"] = iso(recovery_seg)
        mics[1]["recording"]["last_segment_at"] = iso(clock() - FRESH)
        await fleet.report(station, microphones=mics)
        await watch.run_once()

        for _ in range(10):
            clock.advance(minutes=1)
            mics[1]["recording"]["last_segment_at"] = iso(clock() - FRESH)
            await fleet.report(station, microphones=mics)
            await watch.run_once()

        [message] = outbox.take()
        assert "It recorded nothing for 21 min" in message.body
        [alert] = await _alerts(client)
        assert alert["state"] == "resolved"
        assert alert["params"]["resolution"] == "recording"
        assert alert["params"]["duration_s"] == 21 * 60

    async def test_two_microphones_stall_and_recover_separately(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        station = await fleet.add(
            "Garten Nord", microphones=_microphones(example, clock(), STALE, STALE)
        )
        await watch.run_once()
        raised = outbox.take()
        clock.advance(minutes=1)
        await fleet.report(station, microphones=_microphones(example, clock(), FRESH, STALE))

        await watch.run_once()
        clock.advance(seconds=600)
        await watch.run_once()

        first, second = example["microphones"]
        assert sorted(message.title for message in raised) == sorted(
            f"Garten Nord: {microphone['name']} records nothing" for microphone in (first, second)
        )
        assert [message.title for message in outbox.take()] == [
            f"Garten Nord: {first['name']} records again"
        ]
        [still] = await _alerts(client, state="active")
        assert still["subject"]["id"] == second["id"]

    async def test_a_microphone_that_is_switched_off_is_not_said_to_record_again(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        station = await fleet.add(
            "Garten Nord", microphones=_microphones(example, clock(), STALE, FRESH)
        )
        await watch.run_once()
        outbox.take()
        clock.advance(minutes=1)
        microphones = _microphones(example, clock(), STALE + timedelta(minutes=1), FRESH)
        microphones[0]["enabled"] = False
        await fleet.report(station, microphones=microphones)

        await watch.run_once()
        clock.advance(seconds=600)
        await watch.run_once()

        [message] = outbox.take()
        name = example["microphones"][0]["name"]
        assert message.title == f"Garten Nord: {name} is no longer meant to record"
        [alert] = await _alerts(client)
        assert (alert["state"], alert["params"]["resolution"]) == ("resolved", "not_expected")

    async def test_a_report_without_the_microphones_decides_nothing(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """The part could not be read on the station: the stall is neither over nor new."""
        station = await fleet.add(
            "Garten Nord", microphones=_microphones(example, clock(), STALE, FRESH)
        )
        await watch.run_once()
        outbox.take()
        clock.advance(minutes=1)
        await fleet.report(station, microphones=None)

        await watch.run_once()

        assert outbox.take() == []
        assert [alert["state"] for alert in await _alerts(client)] == ["active"]

    async def test_a_stall_stands_through_a_silence_and_both_end_with_a_good_report(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        station = await fleet.add(
            "Garten Nord", microphones=_microphones(example, clock(), STALE, FRESH)
        )
        await watch.run_once()
        clock.advance(minutes=15)
        await watch.run_once()
        raised = [message.title for message in outbox.take()]
        active = await _alerts(client, state="active")
        clock.advance(minutes=30)
        await fleet.report(station)

        await watch.run_once()
        clock.advance(seconds=600)
        await watch.run_once()

        name = example["microphones"][0]["name"]
        assert raised == [f"Garten Nord: {name} records nothing", "Garten Nord is silent"]
        assert sorted(alert["code"] for alert in active) == ["recording.stalled", "station.silent"]
        assert sorted(message.title for message in outbox.take()) == [
            "Garten Nord reports again",
            f"Garten Nord: {name} records again",
        ]
        assert await _alerts(client, state="active") == []


@pytest.mark.integration
class TestRecordingStalledTwoWitnesses:
    """Station recording.stalled and fleet judgement are one condition (F2 / A-2)."""

    async def test_never_recorded_microphone_with_station_stall_alert_sends_one_urgent_message(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        """Demonstrating test of F2: expected mic with last_segment_at=null + station alert."""
        mics = copy.deepcopy(example["microphones"])
        mics[0]["recording"]["last_segment_at"] = None
        mics[0]["recording"]["state"] = "failed"
        mic_id = mics[0]["id"]
        mic_name = mics[0]["name"]
        station_stall = _station_alert(
            "recording.stalled",
            subject={"type": "microphone", "id": mic_id},
            params={"reason": "device_missing"},
        )

        station = await fleet.add("Garten Nord", microphones=mics, alerts=[station_stall])
        await watch.run_once()

        [raised] = outbox.take()
        assert raised.urgent is True
        assert raised.title == f"Garten Nord: {mic_name} records nothing"

        response = await client.get(ALERTS)
        contract.assert_conforms(response)
        [alert] = response.json()["items"]
        assert (alert["code"], alert["severity"], alert["state"]) == (
            "recording.stalled",
            "critical",
            "active",
        )
        assert alert["subject"] == {"type": "microphone", "id": mic_id}

        # Microphone starts recording and station clears alert: resolves after 600 s hold.
        clock.advance(minutes=5)
        await fleet.report(station, alerts=[])
        await watch.run_once()
        assert outbox.take() == []

        clock.advance(seconds=600)
        await fleet.report(station, alerts=[])
        await watch.run_once()
        [resolved] = outbox.take()
        assert resolved.urgent is False
        assert resolved.title == f"Garten Nord: {mic_name} records again"
        [done] = await _alerts(client)
        assert (done["id"], done["state"], done["params"]["resolution"]) == (
            alert["id"],
            "resolved",
            "recording",
        )

    async def test_fleet_sees_stall_first_then_station_reports_it_is_one_row_and_one_message(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """R2: fleet opens stall first, station joins later, resolves only when neither sees it."""
        mic_id = example["microphones"][0]["id"]
        station_stall = _station_alert(
            "recording.stalled",
            subject={"type": "microphone", "id": mic_id},
            params={"reason": "failed"},
        )

        # t=0: fleet witness sees stall; station has no alert yet.
        station = await fleet.add(
            "Garten Nord", microphones=_microphones(example, clock(), STALE, FRESH), alerts=[]
        )
        await watch.run_once()
        [initial_raise] = outbox.take()
        assert initial_raise.urgent is True
        [opened] = await _alerts(client)

        # t=1m: station now also reports recording.stalled -> same row, no second message.
        clock.advance(minutes=1)
        await fleet.report(
            station,
            microphones=_microphones(example, clock(), STALE + timedelta(minutes=1), FRESH),
            alerts=[station_stall],
        )
        await watch.run_once()
        assert outbox.take() == []
        assert await _count(sessions, models.Alert) == 1

        # t=2m..12m: fleet witness clears (fresh segment), station still reports it -> stays active.
        clock.advance(minutes=1)
        await fleet.report(
            station,
            microphones=_microphones(example, clock(), FRESH, FRESH),
            alerts=[station_stall],
        )
        await watch.run_once()
        clock.advance(seconds=600)
        await fleet.report(
            station,
            microphones=_microphones(example, clock(), FRESH, FRESH),
            alerts=[station_stall],
        )
        await watch.run_once()
        assert outbox.take() == []
        [still] = await _alerts(client)
        assert (still["id"], still["state"]) == (opened["id"], "active")

        # Station clears alert too -> neither witness sees it -> resolves after 600 s hold.
        clock.advance(minutes=1)
        await fleet.report(
            station, microphones=_microphones(example, clock(), FRESH, FRESH), alerts=[]
        )
        await watch.run_once()
        clock.advance(seconds=599)
        await watch.run_once()
        assert outbox.take() == []
        clock.advance(seconds=1)
        await watch.run_once()

        [resolved_msg] = outbox.take()
        assert resolved_msg.urgent is False
        assert await _count(sessions, models.Alert) == 1
        [ended] = await _alerts(client)
        assert (ended["id"], ended["state"]) == (opened["id"], "resolved")

    async def test_station_sees_stall_first_then_fleet_sees_it_is_one_row_and_one_message(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """R2 reverse: station opens stall first, fleet joins at 15 min, one row and one message."""
        mic_id = example["microphones"][0]["id"]
        station_stall = _station_alert(
            "recording.stalled",
            subject={"type": "microphone", "id": mic_id},
            params={"reason": "failed"},
        )
        last_seg_time = clock() - timedelta(minutes=1)

        def mics_stuck() -> list[dict[str, Any]]:
            mics = _microphones(example, clock(), FRESH, FRESH)
            mics[0]["recording"]["last_segment_at"] = iso(last_seg_time)
            mics[0]["recording"]["state"] = "failed"
            return mics

        # t=0: station reports recording.stalled immediately (segment only 1 min old).
        station = await fleet.add("Garten Nord", microphones=mics_stuck(), alerts=[station_stall])
        await watch.run_once()
        [initial_raise] = outbox.take()
        assert initial_raise.urgent is True
        [opened] = await _alerts(client)

        # t=10m, t=15m: segment crosses 15 min so fleet witness now also sees it -> still one row.
        clock.advance(minutes=10)
        await fleet.report(station, microphones=mics_stuck(), alerts=[station_stall])
        await watch.run_once()
        clock.advance(minutes=5)
        await fleet.report(station, microphones=mics_stuck(), alerts=[station_stall])
        await watch.run_once()
        assert outbox.take() == []
        assert await _count(sessions, models.Alert) == 1

        # Station clears alert while segment is still stale -> fleet witness keeps it active.
        clock.advance(minutes=1)
        await fleet.report(station, microphones=mics_stuck(), alerts=[])
        await watch.run_once()
        clock.advance(seconds=600)
        await fleet.report(station, microphones=mics_stuck(), alerts=[])
        await watch.run_once()
        assert outbox.take() == []
        [still] = await _alerts(client)
        assert (still["id"], still["state"]) == (opened["id"], "active")

        # Mic writes a fresh segment too -> neither sees it -> resolves after 600 s hold.
        clock.advance(minutes=1)
        await fleet.report(
            station, microphones=_microphones(example, clock(), FRESH, FRESH), alerts=[]
        )
        await watch.run_once()
        clock.advance(seconds=600)
        await fleet.report(
            station, microphones=_microphones(example, clock(), FRESH, FRESH), alerts=[]
        )
        await watch.run_once()

        [resolved_msg] = outbox.take()
        assert resolved_msg.urgent is False
        assert await _count(sessions, models.Alert) == 1
        [ended] = await _alerts(client)
        assert (ended["id"], ended["state"]) == (opened["id"], "resolved")

    async def test_station_opened_stall_survives_null_alerts(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """A transient alerts=null report does not resolve a station-opened recording.stalled."""
        mics = copy.deepcopy(example["microphones"])
        mics[0]["recording"]["last_segment_at"] = None
        mics[0]["recording"]["state"] = "failed"
        station_stall = _station_alert(
            "recording.stalled", subject={"type": "microphone", "id": mics[0]["id"]}
        )
        station = await fleet.add("Garten Nord", microphones=mics, alerts=[station_stall])
        await watch.run_once()
        outbox.take()

        clock.advance(minutes=1)
        await fleet.report(station, microphones=mics, alerts=None)
        await watch.run_once()
        clock.advance(seconds=600)
        await fleet.report(station, microphones=mics, alerts=None)
        await watch.run_once()

        assert outbox.take() == []
        [still] = await _alerts(client)
        assert still["state"] == "active"

    async def test_never_recorded_mic_ignores_spoofed_last_segment_at_in_station_params(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """Round 3 Finding 2: spoofed last_segment_at never leaks for a never-recorded mic."""
        mics = copy.deepcopy(example["microphones"])
        mics[0]["recording"]["last_segment_at"] = None
        mics[0]["recording"]["state"] = "failed"
        station_stall = _station_alert(
            "recording.stalled",
            subject={"type": "microphone", "id": mics[0]["id"]},
            params={"reason": "failed", "last_segment_at": "1999-01-01T00:00:00Z"},
        )
        station = await fleet.add("Garten Nord", microphones=mics, alerts=[station_stall])
        await watch.run_once()

        [raised] = outbox.take()
        assert "It has not recorded a segment yet." in raised.body
        assert "1999" not in raised.body

        clock.advance(minutes=20)
        await fleet.report(
            station, microphones=_microphones(example, clock(), FRESH, FRESH), alerts=[]
        )
        await watch.run_once()
        clock.advance(seconds=600)
        await fleet.report(
            station, microphones=_microphones(example, clock(), FRESH, FRESH), alerts=[]
        )
        await watch.run_once()

        [resolved] = outbox.take()
        assert "It recorded nothing for 20 min" in resolved.body
        [alert] = await _alerts(client)
        assert alert["params"]["duration_s"] == 20 * 60


def _station_alert(
    code: str = "storage.critical",
    *,
    severity: str = "critical",
    alert_id: str | None = None,
    subject: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": alert_id or str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{code}:{subject}")),
        "code": code,
        "severity": severity,
        "state": "active",
        "subject": subject,
        "params": params or {},
        "raised_at": iso(T0),
        "acknowledged_at": None,
        "acknowledged_by": None,
        "resolved_at": None,
    }


@pytest.mark.integration
class TestStationCriticalAlerts:
    async def test_two_reports_with_same_critical_alert_send_one_message_and_absence_resolves(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        contract: Contract,
    ) -> None:
        alert = _station_alert("storage.critical", params={"used_percent": 92.0})
        station = await fleet.add("Garten Nord", alerts=[alert])
        await watch.run_once()

        clock.advance(minutes=1)
        await fleet.report(station, alerts=[alert])
        await watch.run_once()

        raised_messages = outbox.take()
        assert len(raised_messages) == 1
        assert raised_messages[0].title == "Garten Nord: storage.critical"
        assert raised_messages[0].urgent is True

        response = await client.get(ALERTS)
        contract.assert_conforms(response)
        [active] = response.json()["items"]
        assert (active["code"], active["severity"], active["state"]) == (
            "storage.critical",
            "critical",
            "active",
        )
        assert active["id"] != alert["id"]

        clock.advance(minutes=10)
        await fleet.report(station, alerts=[])
        await watch.run_once()
        clock.advance(seconds=600)
        await watch.run_once()
        await watch.run_once()

        resolved_messages = outbox.take()
        assert len(resolved_messages) == 1
        assert resolved_messages[0].title == "Garten Nord: storage.critical is over"
        assert resolved_messages[0].urgent is False

        response = await client.get(ALERTS)
        contract.assert_conforms(response)
        [resolved] = response.json()["items"]
        assert resolved["state"] == "resolved"
        assert resolved["params"]["resolution"] == "cleared"

    async def test_warning_station_alert_raises_nothing(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        await fleet.add(
            "Garten Nord", alerts=[_station_alert("storage.warning", severity="warning")]
        )
        await watch.run_once()

        assert outbox.take() == []
        assert await _alerts(client) == []

    async def test_unknown_critical_code_raises_and_resolves_generically(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        contract: Contract,
    ) -> None:
        alert = _station_alert(
            "future.sensor_overheat",
            subject={"type": "sensor", "id": "temp-1"},
            params={"temp_c": 85},
        )
        station = await fleet.add("Garten Nord", alerts=[alert])
        await watch.run_once()

        [raised] = outbox.take()
        assert raised.title == "Garten Nord: future.sensor_overheat"

        clock.advance(minutes=5)
        await fleet.report(station, alerts=[])
        await watch.run_once()
        clock.advance(seconds=600)
        await watch.run_once()

        [resolved] = outbox.take()
        assert resolved.title == "Garten Nord: future.sensor_overheat is over"
        response = await client.get(ALERTS)
        contract.assert_conforms(response)
        [item] = response.json()["items"]
        assert item["subject"] == {"type": "sensor", "id": "temp-1"}
        assert item["state"] == "resolved"

    async def test_null_alerts_decides_nothing(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        alert = _station_alert("storage.critical")
        station = await fleet.add("Garten Nord", alerts=[alert])
        await watch.run_once()
        outbox.take()

        clock.advance(minutes=1)
        await fleet.report(station, alerts=None)
        await watch.run_once()

        assert outbox.take() == []
        [still] = await _alerts(client)
        assert still["state"] == "active"

    async def test_returning_critical_alert_creates_a_new_occurrence_row(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        alert = _station_alert("storage.critical")
        station = await fleet.add("Garten Nord", alerts=[alert])
        await watch.run_once()
        clock.advance(minutes=5)
        await fleet.report(station, alerts=[])
        await watch.run_once()
        clock.advance(seconds=600)
        await watch.run_once()
        clock.advance(minutes=5)
        await fleet.report(station, alerts=[alert])
        await watch.run_once()

        assert len(outbox.take()) == 3
        newest, oldest = await _alerts(client)
        assert (newest["state"], oldest["state"]) == ("active", "resolved")
        assert newest["id"] != oldest["id"]


@pytest.mark.integration
class TestAlertDamping:
    """Resolve hold, per-code push budget, and once-per-episode held logs (F1, F10 / A-1)."""

    async def test_flapping_critical_alert_over_http_intake_stays_within_bounds(
        self,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        """A-1 over real HTTP POST /reports on a short flapping window."""
        alert = _station_alert("storage.critical", params={"used_percent": 92.0})
        station = await fleet.add("Garten Nord", alerts=[alert])
        await watch.run_once()

        for minute in range(1, 16):
            clock.advance(minutes=1)
            alerts = [alert] if minute % 2 == 0 else []
            await fleet.report(station, alerts=alerts)
            await watch.run_once()

        messages = outbox.take()
        raises = [msg for msg in messages if msg.urgent]
        resolves = [msg for msg in messages if not msg.urgent]
        assert len(raises) == 1
        assert resolves == []
        assert await _count(sessions, models.Alert) == 1

    # 22 s alone on a fast workstation: a simulated day of reports.
    @pytest.mark.timeout(120)
    async def test_flapping_critical_alert_for_a_simulated_day_stays_within_bounds(
        self,
        settings: FleetServerSettings,
        engine: AsyncEngine,
        clock: FakeClock,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """A-1: alternating on/off every minute for a day causes <= 2 raises, 2 resolves, 2 rows.

        Drives the 1,440-minute loop through ``accept_report()`` and ``watch.run_once()``
        directly on persistent read/write connections to the real WAL database so the
        full-day acceptance check completes in a few seconds under ``-n 6 --cov``.
        """
        alert = _station_alert("storage.critical", params={"used_percent": 92.0})
        reader = create_fleet_engine(settings.DB_PATH, read_only=True)
        try:
            async with engine.connect() as write_conn, reader.connect() as read_conn:
                write_sessions = async_sessionmaker(
                    bind=write_conn, class_=AsyncSession, expire_on_commit=False
                )
                read_sessions = async_sessionmaker(
                    bind=read_conn, class_=AsyncSession, expire_on_commit=False
                )
                clock.advance(days=-1)
                listening = Listening(clock, monotonic=clock.monotonic)
                clock.advance(days=1)
                watch = Watch(
                    write_sessions=write_sessions,
                    read_sessions=read_sessions,
                    notifier=outbox,
                    settings=settings,
                    clock=clock,
                    listening=listening,
                )

                async with write_sessions() as session:
                    token, _ = await create_token(session, "Garten Nord", now=clock())
                    token_id = token.id
                    await session.commit()

                station_id = str(uuid.UUID(int=uuid7().int))
                base_on_doc = build_report(
                    example,
                    clock(),
                    station_id=station_id,
                    name="Garten Nord",
                    status=None,
                    microphones=None,
                    storage=None,
                    detection_timeline=None,
                    alerts=[alert],
                )
                base_off_doc = {**base_on_doc, "alerts": []}
                base_on_report = StationReport.model_validate(base_on_doc)
                base_off_report = StationReport.model_validate(base_off_doc)

                for minute in range(24 * 60):
                    if minute:
                        clock.advance(minutes=1)
                    now = clock()
                    report_id = uuid7()
                    doc_tpl, report_tpl = (
                        (base_on_doc, base_on_report)
                        if minute % 2 == 0
                        else (base_off_doc, base_off_report)
                    )
                    document = {**doc_tpl, "id": str(report_id), "sent_at": iso(now)}
                    report = report_tpl.model_copy(update={"id": report_id, "sent_at": now})
                    async with write_sessions() as session:
                        bound_token = await session.get(models.Token, token_id)
                        assert bound_token is not None
                        accepted = await accept_report(
                            session,
                            bound_token,
                            report,
                            document,
                            now=now,
                            stalled_after=settings.stalled_after,
                        )
                        assert accepted is True
                        await session.commit()
                    await watch.run_once()

                rows = await _count(write_sessions, models.Alert)
        finally:
            await reader.dispose()

        messages = outbox.take()
        raises = [msg for msg in messages if msg.urgent]
        resolves = [msg for msg in messages if not msg.urgent]
        assert len(raises) <= 2
        assert len(resolves) <= 2
        assert rows <= 2
        assert len(raises) >= 1

    async def test_reappearing_within_hold_continues_same_row_and_resolves_after_hold(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        """Condition absent < 600 s stays active; reappearance continues the same row."""
        alert = _station_alert("storage.critical", params={"used_percent": 92.0})
        station = await fleet.add("Garten Nord", alerts=[alert])
        await watch.run_once()
        [initial_raise] = outbox.take()
        assert initial_raise.urgent is True
        [opened] = await _alerts(client)

        # Absent for 599 s: still active, no resolve message.
        clock.advance(minutes=1)
        await fleet.report(station, alerts=[])
        await watch.run_once()
        clock.advance(seconds=599)
        await watch.run_once()
        assert outbox.take() == []
        [still_open] = await _alerts(client)
        assert (still_open["id"], still_open["state"]) == (opened["id"], "active")

        # Reappears within hold: same row continues, no message sent.
        await fleet.report(station, alerts=[alert])
        await watch.run_once()
        assert outbox.take() == []
        [continued] = await _alerts(client)
        assert (continued["id"], continued["state"]) == (opened["id"], "active")

        # Absent for full 600 s: resolves on the same row with one resolve message.
        clock.advance(minutes=1)
        await fleet.report(station, alerts=[])
        await watch.run_once()
        clock.advance(seconds=599)
        await watch.run_once()
        assert outbox.take() == []
        clock.advance(seconds=1)
        await watch.run_once()
        [resolved_msg] = outbox.take()
        assert resolved_msg.urgent is False
        [ended] = await _alerts(client)
        assert (ended["id"], ended["state"]) == (opened["id"], "resolved")

    async def test_condition_present_for_an_hour_produces_exactly_one_raise(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        """R1: a steady critical condition reported every minute for an hour raises once."""
        alert = _station_alert("storage.critical", params={"used_percent": 93.0})
        station = await fleet.add("Garten Nord", alerts=[alert])
        await watch.run_once()

        for _ in range(60):
            clock.advance(minutes=1)
            await fleet.report(station, alerts=[alert])
            await watch.run_once()

        messages = outbox.take()
        assert len(messages) == 1
        assert messages[0].urgent is True
        [row] = await _alerts(client)
        assert row["state"] == "active"

    async def test_per_code_budget_holds_only_push_and_pushes_another_code_at_once(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        """R1: 5th alert of one code is stored with push held; another code pushes at once."""
        overheats = [
            _station_alert(
                "sensor.overheat",
                subject={"type": "sensor", "id": f"s-{i}"},
                params={"temp_c": 80 + i},
            )
            for i in range(5)
        ]
        storage = _station_alert("storage.critical", params={"used_percent": 95.0})

        with capture_logs() as logs:
            station = await fleet.add("Garten Nord", alerts=overheats)
            await watch.run_once()

            stored = await _alerts(client)
            assert len(stored) == 5
            assert all(item["state"] == "active" for item in stored)
            first_hour = outbox.take()
            assert len(first_hour) == 4
            assert all(msg.urgent for msg in first_hour)

            # A genuinely new critical alert of another code is pushed immediately.
            clock.advance(minutes=1)
            await fleet.report(station, alerts=[*overheats, storage])
            await watch.run_once()
            other_code_msgs = outbox.take()
            assert [msg.title for msg in other_code_msgs] == ["Garten Nord: storage.critical"]

            # Health stays 200 while a push is held by budget (channels are healthy).
            clock.advance(minutes=10)
            await fleet.report(station, alerts=[*overheats, storage])
            await watch.run_once()
            clock.advance(minutes=10)
            await fleet.report(station, alerts=[*overheats, storage])
            await watch.run_once()
            assert (await client.get(HEALTH)).status_code == 200

            # Once the hour rolls over and budget allows, the held 5th alert is pushed once.
            clock.advance(minutes=45)
            await fleet.report(station, alerts=[*overheats, storage])
            await watch.run_once()
            released = outbox.take()
            assert len(released) == 1
            assert released[0].title == "Garten Nord: sensor.overheat"
            assert released[0].urgent is True

            # Subsequent passes do not re-push it.
            clock.advance(minutes=5)
            await fleet.report(station, alerts=[*overheats, storage])
            await watch.run_once()
            assert outbox.take() == []

        held_logs = [entry for entry in logs if entry["event"] == "fleet.station_alerts_held"]
        assert len(held_logs) == 1

    async def test_per_station_budget_stores_extra_alerts_and_holds_only_their_push(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        """Per-station budget (32/h): 33rd alert of a new code is stored, pushed next hour."""
        wave1 = [
            _station_alert(f"wave1.c{i}", alert_id=str(uuid.UUID(int=200 + i))) for i in range(16)
        ]
        wave2 = [
            _station_alert(f"wave2.c{i}", alert_id=str(uuid.UUID(int=300 + i))) for i in range(17)
        ]

        with capture_logs() as logs:
            station = await fleet.add("Garten Nord", alerts=wave1)
            await watch.run_once()
            assert len(outbox.take()) == 16

            # Let wave1 resolve so wave2 fits within the 32-per-report limit cleanly.
            clock.advance(minutes=1)
            await fleet.report(station, alerts=[])
            await watch.run_once()
            clock.advance(seconds=600)
            await fleet.report(station, alerts=[])
            await watch.run_once()
            assert len(outbox.take()) == 16  # 16 resolve messages

            # Wave2 raises 17 distinct codes: first 16 push (32 total raises/h), 17th is held.
            clock.advance(minutes=1)
            await fleet.report(station, alerts=wave2)
            await watch.run_once()
            assert len(outbox.take()) == 16
            active_codes = {item["code"] for item in await _alerts(client, state="active")}
            assert "wave2.c16" in active_codes

            # Another pass while still over budget emits no duplicate held warning.
            clock.advance(minutes=1)
            await fleet.report(station, alerts=wave2)
            await watch.run_once()
            assert outbox.take() == []

            # Advance past 1 hour from wave1 (reporting every 10 min to stay online).
            for _ in range(5):
                clock.advance(minutes=10)
                await fleet.report(station, alerts=wave2)
                await watch.run_once()
            released = outbox.take()
            assert [msg.title for msg in released] == ["Garten Nord: wave2.c16"]

        station_held_logs = [
            entry
            for entry in logs
            if entry["event"] == "fleet.station_alerts_held"
            and entry.get("reason") == "station_budget"
        ]
        assert len(station_held_logs) == 1

    async def test_held_alert_that_resolves_before_budget_allows_is_never_pushed(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        """A-1: an alert held by budget is pushed when budget allows only if still active."""
        faults = [
            _station_alert(
                "power.fault",
                alert_id=str(uuid.UUID(int=100 + i)),
                subject={"type": "rail", "id": f"r-{i}"},
            )
            for i in range(5)
        ]
        station = await fleet.add("Garten Nord", alerts=faults)
        await watch.run_once()
        assert len(outbox.take()) == 4

        # Clear the 5th (unpushed) alert while keeping the first 4 active.
        alerts = await _alerts(client)
        assert len(alerts) == 5
        clock.advance(minutes=1)
        await fleet.report(station, alerts=faults[:4])
        await watch.run_once()
        clock.advance(seconds=600)
        await fleet.report(station, alerts=faults[:4])
        await watch.run_once()
        assert outbox.take() == []

        # Budget opens an hour later: the already-resolved held alert is never pushed.
        clock.advance(hours=1)
        await fleet.report(station, alerts=faults[:4])
        await watch.run_once()
        assert outbox.take() == []
        assert (await client.get(HEALTH)).status_code == 200

    async def test_held_warnings_are_logged_once_per_episode_for_stalls_and_station_alerts(
        self,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """F10: fleet.stalls_held and fleet.station_alerts_held log once per held episode."""
        limit = alerting_module.MAX_STALLS_PER_HOUR
        first = example["microphones"][0]
        mics = []
        for number in range(limit + 2):
            microphone = copy.deepcopy(first)
            microphone["id"] = str(uuid.UUID(int=number + 1))
            microphone["name"] = f"Mikrofon {number}"
            microphone["recording"]["last_segment_at"] = iso(clock() - STALE)
            mics.append(microphone)
        overheats = [
            _station_alert("sensor.overheat", subject={"type": "sensor", "id": f"s-{i}"})
            for i in range(5)
        ]

        with capture_logs() as logs:
            station = await fleet.add("Garten Nord", microphones=mics, alerts=overheats)
            for _ in range(5):
                await watch.run_once()
                clock.advance(minutes=1)
                await fleet.report(station, microphones=mics, alerts=overheats)

        stall_logs = [entry for entry in logs if entry["event"] == "fleet.stalls_held"]
        alert_logs = [entry for entry in logs if entry["event"] == "fleet.station_alerts_held"]
        assert len(stall_logs) == 1
        assert sorted(entry["code"] for entry in alert_logs) == [
            "recording.stalled",
            "sensor.overheat",
        ]

    async def test_station_alert_row_creation_is_capped_and_logged_once_per_episode(
        self,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        """Review Finding 1: a flood of distinct critical alerts stays within the row cap."""
        station = await fleet.add("Garten Nord")

        with capture_logs() as logs:
            # 60 reports at 10 s intervals (10 min), 32 distinct valid critical alerts each = 1,920.
            for batch in range(60):
                clock.advance(seconds=10)
                items = [
                    _station_alert(
                        f"flood.c{idx}",
                        alert_id=str(uuid.UUID(int=10_000 + batch * 32 + idx)),
                        subject={"type": "sensor", "id": f"s-{batch}-{idx}"},
                        params={"n": idx},
                    )
                    for idx in range(32)
                ]
                await fleet.report(station, alerts=items)
                await watch.run_once()

        stored_rows = await _count(sessions, models.Alert)
        pushes = outbox.take()
        assert 32 < stored_rows <= 128
        assert len(pushes) == 32
        row_held_logs = [
            entry for entry in logs if entry["event"] == "fleet.station_alert_rows_held"
        ]
        assert len(row_held_logs) == 1

    async def test_due_messages_queries_use_bounded_indexes_not_full_alerts_scan(
        self,
        app: FastAPI,
        settings: FleetServerSettings,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
    ) -> None:
        """Review Finding 1: due_messages must not scan the full unpruned alerts history."""
        station = await fleet.add("Garten Nord")
        # Seed historical resolved & notified alerts.
        async with sessions() as session:
            for idx in range(100):
                raised = clock() - timedelta(days=30, minutes=idx)
                resolved = raised + timedelta(minutes=10)
                session.add(
                    models.Alert(
                        station_id=uuid.UUID(station.id),
                        code="storage.critical",
                        severity="critical",
                        params={"idx": idx},
                        raised_at=raised,
                        resolved_at=resolved,
                        raise_notified_at=raised,
                        resolve_notified_at=resolved,
                        source_alert_id=uuid.UUID(int=50_000 + idx),
                    )
                )
            # Also seed one pending active alert so the budget-counting query runs too.
            session.add(
                models.Alert(
                    station_id=uuid.UUID(station.id),
                    code="storage.critical",
                    severity="critical",
                    params={"idx": "pending"},
                    raised_at=clock(),
                    source_alert_id=uuid.UUID(int=99_999),
                )
            )
            await session.commit()

        executed: list[tuple[str, Any]] = []

        def _capture(
            _conn: Any,
            _cursor: Any,
            statement: str,
            parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            if "FROM alerts" in statement:
                executed.append((statement, parameters))

        reader_sync = app.state.server._reader.sync_engine
        event.listen(reader_sync, "before_cursor_execute", _capture)
        try:
            await watch.send_due()
        finally:
            event.remove(reader_sync, "before_cursor_execute", _capture)

        assert executed, "expected due_messages to query alerts"
        conn = sqlite3.connect(settings.DB_PATH)
        try:
            plans: list[str] = []
            for statement, params in executed:
                rows = conn.execute(f"EXPLAIN QUERY PLAN {statement}", params).fetchall()
                plan_text = " | ".join(str(row[3]) for row in rows)
                plans.append(plan_text)
        finally:
            conn.close()

        allowed_indexes = (
            "alerts_raise_notified",
            "alerts_pending_raise",
            "alerts_pending_resolve",
        )
        for plan in plans:
            assert any(index_name in plan for index_name in allowed_indexes), (
                f"query did not use a bounded/partial alert index: {plan}"
            )


@pytest.mark.integration
class TestAMessageThatDoesNotLeave:
    async def test_it_stays_due_and_leaves_once_when_the_channel_is_back(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        await fleet.add("Garten Nord")
        clock.advance(minutes=15)
        outbox.down = True
        await watch.run_once()
        await watch.run_once()
        raised_while_down = await _alerts(client)
        outbox.down = False

        await watch.run_once()
        await watch.run_once()

        assert [alert["state"] for alert in raised_while_down] == ["active"]
        assert [message.title for message in outbox.take()] == ["Garten Nord is silent"]

    async def test_an_alert_that_ended_meanwhile_is_told_once_as_over(
        self, fleet: Fleet, clock: FakeClock, watch: Watch, outbox: Outbox
    ) -> None:
        """The message that it is over carries both times; the first one is skipped."""
        station = await fleet.add("Garten Nord")
        clock.advance(minutes=15)
        outbox.down = True
        await watch.run_once()
        clock.advance(minutes=25)
        await fleet.report(station)
        await watch.run_once()
        outbox.down = False

        await watch.run_once()
        await watch.run_once()

        [message] = outbox.take()
        assert message.title == "Garten Nord reports again"
        assert "It was silent for 40 min" in message.body

    async def test_health_says_when_alarms_have_not_left_for_a_quarter_of_an_hour(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        contract: Contract,
    ) -> None:
        """Without a network the server keeps judging, and says that nobody hears it."""
        await fleet.add("Garten Nord")
        clock.advance(minutes=15)
        outbox.down = True
        with capture_logs() as logs:
            await watch.run_once()
            clock.advance(minutes=14, seconds=59)
            await watch.run_once()
            waiting = await client.get(HEALTH)
            clock.advance(seconds=1)
            undelivered = await client.get(HEALTH)
            outbox.down = False
            await watch.run_once()
        delivered = await client.get(HEALTH)

        assert waiting.status_code == 200
        assert undelivered.status_code == 503
        contract.assert_conforms(undelivered)
        assert undelivered.json()["code"] == "messages_undelivered"
        assert delivered.status_code == 200
        assert [
            entry["event"] for entry in logs if entry["event"].startswith("fleet.messages")
        ] == [
            "fleet.messages_undelivered",
            "fleet.messages_delivered_again",
        ]
        assert [message.title for message in outbox.take()] == ["Garten Nord is silent"]

    async def test_a_time_zone_the_server_cannot_load_does_not_hold_the_message(
        self, fleet: Fleet, clock: FakeClock, watch: Watch, outbox: Outbox, example: dict[str, Any]
    ) -> None:
        """A name too long for a file made every round fail before any message (review M1)."""
        for part in ("station", "detection_timeline"):
            example[part]["timezone"] = "x" * 300
        await fleet.add("Garten Nord")
        clock.advance(minutes=15)

        await watch.run_once()

        [message] = outbox.take()
        assert message.title == "Garten Nord is silent"
        assert "UTC" in message.body

    async def test_a_segment_outside_the_calendar_in_its_zone_does_not_hold_the_message(
        self, fleet: Fleet, sessions: Sessions, watch: Watch, outbox: Outbox
    ) -> None:
        """A report stored before the server refused such times (review P2) is still told."""
        station = await fleet.add("Garten Nord")
        async with sessions() as session:
            row = await session.get(models.Station, uuid.UUID(station.id))
            assert row is not None
            stored = copy.deepcopy(row.report)
            for part in ("station", "detection_timeline"):
                stored[part]["timezone"] = "Etc/GMT+12"
            stored["microphones"][0]["recording"]["last_segment_at"] = "0001-01-01T05:00:00Z"
            row.report = stored
            await session.commit()

        await watch.run_once()

        [message] = outbox.take()
        assert message.title.endswith("records nothing")
        assert message.body == "No segment since an unknown time."

    async def test_a_round_that_fails_counts_as_alarms_that_do_not_leave(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        watch: Watch,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Health turns 503 instead of staying 200 while nothing can be sent (review M1)."""
        broken = True
        real = watch_module.due_messages

        async def due(*args: Any, **kwargs: Any) -> Any:
            if broken:
                raise RuntimeError("a message that cannot be read")
            return await real(*args, **kwargs)

        monkeypatch.setattr(watch_module, "due_messages", due)
        monkeypatch.setattr(watch_module, "INTERVAL_S", 0.01)
        failed: list[str] = []
        with capture_logs() as logs:
            watch.start()
            try:
                await _until(lambda: any(e["event"] == "fleet.sending_failed" for e in logs))
                clock.advance(seconds=watch_module.UNDELIVERED_AFTER_S)
                undelivered = await client.get(HEALTH)
                broken = False
                await _until(lambda: not watch.undelivered())
                delivered = await client.get(HEALTH)
            finally:
                await watch.stop()
            failed = [e["event"] for e in logs if e["event"] == "fleet.sending_failed"]

        assert failed
        assert undelivered.status_code == 503
        assert undelivered.json()["code"] == "messages_undelivered"
        assert delivered.status_code == 200

    async def test_a_forgotten_station_sends_nothing_any_more(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
    ) -> None:
        station = await fleet.add("Garten Nord")
        clock.advance(minutes=15)
        outbox.down = True
        await watch.run_once()
        await client.delete(f"{STATIONS}/{station.id}")
        outbox.down = False

        await watch.run_once()

        assert outbox.take() == []
        assert await _alerts(client) == []


@pytest.mark.integration
class TestHistory:
    async def test_rows_older_than_the_history_are_deleted_once_a_day(
        self, fleet: Fleet, sessions: Sessions, clock: FakeClock, watch: Watch
    ) -> None:
        """Ninety days of rows; the daily counts and the alerts stay without limit."""
        await fleet.add("Garten Nord")
        days_reported = await _count(sessions, models.DailyCount)
        clock.advance(days=90)
        await watch.run_once()
        on_the_day = await _count(sessions, models.Sample)
        clock.advance(seconds=1)
        await watch.run_once()
        not_yet_again = await _count(sessions, models.Sample)
        clock.advance(days=1)

        await watch.run_once()

        assert (on_the_day, not_yet_again) == (1, 1)
        assert await _count(sessions, models.Sample) == 0
        assert await _count(sessions, models.DailyCount) == days_reported > 0
        assert await _count(sessions, models.Alert) == 1

    async def test_resolved_alerts_survive_prune_after_400_days_while_old_samples_go(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
    ) -> None:
        """Resolved alerts stay beyond HISTORY_DAYS; only old report samples are pruned."""
        station = await fleet.add("Garten Nord")
        clock.advance(minutes=15)
        await watch.run_once()
        clock.advance(minutes=5)
        await fleet.report(station)
        await watch.run_once()
        [initial_resolved] = await _alerts(client, state="resolved")
        assert await _count(sessions, models.Sample) == 2

        clock.advance(days=400)
        await watch.run_once()

        assert await _count(sessions, models.Sample) == 0
        resolved = await _alerts(client, state="resolved")
        assert [alert["id"] for alert in resolved] == [initial_resolved["id"]]

    async def test_the_length_of_the_history_is_a_setting(
        self,
        fleet: Fleet,
        sessions: Sessions,
        settings: FleetServerSettings,
        engine: AsyncEngine,
        clock: FakeClock,
    ) -> None:
        station = await fleet.add("Garten Nord")
        clock.advance(days=20)
        await fleet.report(station)
        short = settings.model_copy(update={"HISTORY_DAYS": 30})
        clock.advance(days=15)

        async with restarted(short, engine, clock) as server:
            await server.watch.run_once()

        assert await _count(sessions, models.Sample) == 1


@pytest.mark.integration
class TestTheTask:
    async def test_a_report_is_judged_at_once_not_at_the_next_interval(
        self, fleet: Fleet, clock: FakeClock, watch: Watch, outbox: Outbox
    ) -> None:
        """The end of a silence is told within seconds of the report."""
        station = await fleet.add("Garten Nord")
        clock.advance(minutes=15)
        watch.start()
        try:
            await _until(lambda: len(outbox.messages) == 1)
            clock.advance(minutes=5)
            await fleet.report(station)

            await _until(lambda: len(outbox.messages) == 2)
        finally:
            await watch.stop()

        assert [message.title for message in outbox.take()] == [
            "Garten Nord is silent",
            "Garten Nord reports again",
        ]

    async def test_a_pass_that_fails_does_not_end_the_watch(
        self, watch: Watch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        passes: list[str] = []

        async def flaky() -> None:
            passes.append("failed" if not passes else "passed")
            if passes == ["failed"]:
                raise RuntimeError("the database went away")

        monkeypatch.setattr(watch, "judge_once", flaky)
        monkeypatch.setattr(watch_module, "INTERVAL_S", 0.01)
        watch.start()
        try:
            await _until(lambda: len(passes) >= 3)
        finally:
            await watch.stop()

        assert passes[:3] == ["failed", "passed", "passed"]

    async def test_a_message_that_hangs_keeps_no_station_from_being_judged(
        self,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The passes go on while a round of messages waits (review finding 4)."""
        never = asyncio.Event()
        asked: list[str] = []

        class Hanging:
            async def send(self, message: Message) -> None:
                asked.append(message.title)
                await never.wait()

        monkeypatch.setattr(watch, "_notifier", Hanging())
        monkeypatch.setattr(watch_module, "INTERVAL_S", 0.01)
        await fleet.add("Garten Nord")
        clock.advance(minutes=15)
        watch.start()
        try:
            await _until(lambda: asked == ["Garten Nord is silent"])
            await fleet.add("Garten Süd")
            clock.advance(minutes=15)

            deadline = time.monotonic() + 5
            while await _count(sessions, models.Alert) < 2:
                assert time.monotonic() < deadline, "the second silence was not judged"
                await asyncio.sleep(0.01)
            stalled = watch.stalled()
        finally:
            await watch.stop()

        assert not stalled
        assert asked == ["Garten Nord is silent"], "a round was started while one still ran"

    async def test_health_says_when_nobody_judges_any_more(
        self,
        client: httpx.AsyncClient,
        watch: Watch,
        monkeypatch: pytest.MonkeyPatch,
        contract: Contract,
    ) -> None:
        """A server whose watch has stopped raises no alarm: the outside monitor must see it."""
        watch.start()
        try:
            passing = await client.get(HEALTH)
            monkeypatch.setattr(watch_module, "STALLED_AFTER_S", -1.0)

            stalled = await client.get(HEALTH)
        finally:
            await watch.stop()

        assert passing.status_code == 200
        assert stalled.status_code == 503
        contract.assert_conforms(stalled)
        assert stalled.json()["code"] == "watch_stalled"

    async def test_stopping_lets_the_pass_under_way_end(
        self, watch: Watch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Cancelled while the driver opens a connection, a pass would leave it open."""
        entered, release = asyncio.Event(), asyncio.Event()
        ended: list[str] = []

        async def slow() -> None:
            entered.set()
            await release.wait()
            ended.append("pass")

        monkeypatch.setattr(watch, "judge_once", slow)
        watch.start()
        await asyncio.wait_for(entered.wait(), 5)
        stopping = asyncio.create_task(watch.stop())
        await asyncio.sleep(0.05)
        waited = not stopping.done()
        release.set()
        await asyncio.wait_for(stopping, 5)

        assert waited, "stop did not wait for the pass"
        assert ended == ["pass"]

    async def test_stopping_cuts_short_only_the_wait_for_a_channel(
        self,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A channel that hangs does not hold up the stop; its message stays due."""
        never = asyncio.Event()
        asked: list[str] = []

        class Hanging:
            async def send(self, message: Message) -> None:
                asked.append(message.title)
                await never.wait()

        monkeypatch.setattr(watch, "_notifier", Hanging())
        await fleet.add("Garten Nord")
        clock.advance(minutes=15)
        watch.start()
        await _until(lambda: asked == ["Garten Nord is silent"])
        await asyncio.wait_for(watch.stop(), 5)

        async with sessions() as session:
            [alert] = (await session.execute(select(models.Alert))).scalars()
        assert alert.raise_notified_at is None


async def _store_into_report(
    sessions: Sessions, station_id: str, change: Callable[[dict[str, Any]], None]
) -> None:
    """Change a station's stored report, as one stored before a check existed."""
    async with sessions() as session:
        row = await session.get(models.Station, uuid.UUID(station_id))
        assert row is not None
        stored = copy.deepcopy(row.report)
        change(stored)
        row.report = stored
        await session.commit()


@pytest.mark.integration
class TestOneStationCannotSilenceTheFleet:
    """What one token's reports may do to the watch (review P2, P4)."""

    async def test_a_station_that_cannot_be_judged_leaves_the_others_judged(
        self, fleet: Fleet, sessions: Sessions, clock: FakeClock, watch: Watch, outbox: Outbox
    ) -> None:
        broken = await fleet.add("Garten Nord")
        await fleet.add("Garten Süd")

        def year_one(stored: dict[str, Any]) -> None:
            stored["microphones"][0]["recording"]["last_segment_at"] = "0001-01-01T00:00:00+05:00"

        await _store_into_report(sessions, broken.id, year_one)
        clock.advance(minutes=15)

        with capture_logs() as logs:
            await watch.run_once()

        assert "Garten Süd is silent" in [message.title for message in outbox.take()]
        assert "fleet.station_unjudged" in [entry["event"] for entry in logs]
        assert not watch.stalled()

    async def test_a_station_raises_a_bounded_number_of_stalls_an_hour(
        self,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        example: dict[str, Any],
    ) -> None:
        """Microphones that stall and recover by turns would send a message for every turn."""
        limit = alerting_module.MAX_STALLS_PER_HOUR

        def microphones() -> list[dict[str, Any]]:
            """``limit + 2`` microphones, each without a segment for 20 minutes."""
            first = example["microphones"][0]
            made = []
            for number in range(limit + 2):
                microphone = copy.deepcopy(first)
                microphone["id"] = str(uuid.UUID(int=number + 1))
                microphone["name"] = f"Mikrofon {number}"
                microphone["recording"]["last_segment_at"] = iso(clock() - STALE)
                made.append(microphone)
            return made

        station = await fleet.add("Garten Nord", microphones=microphones())

        with capture_logs() as logs:
            await watch.run_once()
        first_hour_rows = await _count(sessions, models.Alert)
        first_hour_pushes = len(outbox.take())
        clock.advance(hours=1, minutes=1)
        await fleet.report(station, microphones=microphones())
        await watch.run_once()
        second_hour_rows = await _count(sessions, models.Alert)
        second_hour_pushes = len(outbox.take())

        assert first_hour_rows == limit
        assert first_hour_pushes == 4
        assert [entry["event"] for entry in logs].count("fleet.stalls_held") == 1
        assert second_hour_rows == limit + 2
        assert second_hour_pushes == 4

    async def test_a_message_every_channel_refuses_holds_up_no_other(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A message too long for every channel, say; the ones after it still leave."""
        sent: list[str] = []

        class Picky:
            async def send(self, message: Message) -> None:
                if message.title.startswith("Garten Nord"):
                    raise NotifyError("every channel refused it")
                sent.append(message.title)

        monkeypatch.setattr(watch, "_notifier", Picky())
        await fleet.add("Garten Nord")
        await fleet.add("Garten Süd")
        clock.advance(minutes=15)

        await watch.run_once()
        clock.advance(seconds=watch_module.UNDELIVERED_AFTER_S)
        health = await client.get(HEALTH)

        assert sent == ["Garten Süd is silent"]
        assert health.status_code == 503, "the refused one still counts as undelivered"

    async def test_a_plain_sentence_that_fails_too_shows_in_health_and_waits(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        watch: Watch,
        outbox: Outbox,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Wanted, not accidental: the round stops, health says so, the messages wait (M1)."""
        broken = True
        real_silent, real_other = messages_module._silent, messages_module._other

        def failing(real: Callable[..., tuple[str, str]]) -> Callable[..., tuple[str, str]]:
            def build(*args: Any) -> tuple[str, str]:
                if broken:
                    raise KeyError("a sentence nobody wrote")
                return real(*args)

            return build

        monkeypatch.setattr(messages_module, "_silent", failing(real_silent))
        monkeypatch.setattr(messages_module, "_other", failing(real_other))
        monkeypatch.setattr(watch_module, "INTERVAL_S", 0.01)
        await fleet.add("Garten Nord")
        await fleet.add("Garten Süd")
        clock.advance(minutes=15)
        with capture_logs() as logs:
            watch.start()
            try:
                await _until(lambda: any(e["event"] == "fleet.sending_failed" for e in logs))
                clock.advance(seconds=watch_module.UNDELIVERED_AFTER_S)
                undelivered = await client.get(HEALTH)
                broken = False
                await _until(lambda: len(outbox.messages) == 2)
                # The round clears the wait once it has marked what it sent.
                await _until(lambda: not watch.undelivered())
                delivered = await client.get(HEALTH)
            finally:
                await watch.stop()

        assert undelivered.status_code == 503
        assert undelivered.json()["code"] == "messages_undelivered"
        assert sorted(message.title for message in outbox.take()) == [
            "Garten Nord is silent",
            "Garten Süd is silent",
        ]
        assert delivered.status_code == 200

    async def test_a_pass_during_a_round_is_sent_without_waiting_for_the_interval(
        self, fleet: Fleet, clock: FakeClock, watch: Watch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The round goes once more when it ends (145277b), not after INTERVAL_S."""
        release = asyncio.Event()
        sent: list[str] = []

        class Slow:
            async def send(self, message: Message) -> None:
                if not sent:
                    await release.wait()
                sent.append(message.title)

        monkeypatch.setattr(watch, "_notifier", Slow())
        monkeypatch.setattr(watch_module, "INTERVAL_S", 3600.0)
        station = await fleet.add("Garten Nord")
        clock.advance(minutes=15)
        watch.start()
        try:
            await _until(lambda: watch._sending is not None)
            clock.advance(minutes=5)
            await fleet.report(station)
            await _until(lambda: watch._send_again)
            release.set()
            await _until(lambda: len(sent) == 2, timeout_s=2.0)
        finally:
            await watch.stop()

        assert sent == ["Garten Nord is silent", "Garten Nord reports again"]
