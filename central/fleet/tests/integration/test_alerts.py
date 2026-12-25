"""``GET /alerts``: what was wrong when, resolved alerts included."""

import uuid
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from silvasonic.fleet import models
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._support import PREFIX, Contract, FakeClock, Fleet, iso

ALERTS = PREFIX + "/alerts"
MICROPHONE = "0193a000-0000-7000-8000-0000000000a1"

type Sessions = async_sessionmaker[AsyncSession]


async def _add(
    sessions: Sessions,
    station_id: str,
    code: str,
    *,
    raised_at: datetime,
    resolved_at: datetime | None = None,
    microphone: str | None = None,
    params: dict[str, Any] | None = None,
) -> str:
    """Store an alert as the judgement would; return its id."""
    alert = models.Alert(
        station_id=uuid.UUID(station_id),
        code=code,
        severity="critical",
        subject_type="microphone" if microphone else None,
        subject_id=microphone,
        params=params or {},
        raised_at=raised_at,
        resolved_at=resolved_at,
    )
    async with sessions() as session:
        session.add(alert)
        await session.commit()
    return str(alert.id)


def _ids(response: httpx.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


@pytest.mark.integration
class TestListingAlerts:
    async def test_without_an_alert_the_list_is_empty(
        self, client: httpx.AsyncClient, fleet: Fleet, contract: Contract
    ) -> None:
        await fleet.add("Garten Nord")

        response = await client.get(ALERTS)

        assert response.status_code == 200
        contract.assert_conforms(response)
        assert response.json() == {"items": [], "next_cursor": None}

    async def test_an_alert_names_its_station_and_what_it_is_about(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        contract: Contract,
    ) -> None:
        station = await fleet.add("Garten Nord")
        silent = await _add(sessions, station.id, "station.silent", raised_at=clock())
        clock.advance(minutes=5)
        stalled = await _add(
            sessions,
            station.id,
            "recording.stalled",
            raised_at=clock(),
            microphone=MICROPHONE,
            params={"microphone_name": "Ultramic 384 EVO"},
        )

        response = await client.get(ALERTS)

        assert response.status_code == 200
        contract.assert_conforms(response)
        newest, oldest = response.json()["items"]
        assert newest == {
            "id": stalled,
            "station_id": station.id,
            "code": "recording.stalled",
            "severity": "critical",
            "state": "active",
            "subject": {"type": "microphone", "id": MICROPHONE},
            "params": {"microphone_name": "Ultramic 384 EVO"},
            "raised_at": iso(clock()),
            "acknowledged_at": None,
            "acknowledged_by": None,
            "resolved_at": None,
        }
        assert (oldest["id"], oldest["code"], oldest["subject"]) == (silent, "station.silent", None)

    async def test_a_resolved_alert_stays_with_the_time_it_ended(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        contract: Contract,
    ) -> None:
        """The list is where one looks up what was disturbed when."""
        station = await fleet.add("Garten Nord")
        raised = clock() - timedelta(hours=3)
        await _add(sessions, station.id, "station.silent", raised_at=raised, resolved_at=clock())

        response = await client.get(ALERTS)

        contract.assert_conforms(response)
        [alert] = response.json()["items"]
        assert alert["state"] == "resolved"
        assert (alert["raised_at"], alert["resolved_at"]) == (iso(raised), iso(clock()))

    async def test_the_list_can_be_filtered_by_state(
        self, client: httpx.AsyncClient, fleet: Fleet, sessions: Sessions, clock: FakeClock
    ) -> None:
        station = await fleet.add("Garten Nord")
        earlier = clock() - timedelta(hours=3)
        over = await _add(
            sessions, station.id, "station.silent", raised_at=earlier, resolved_at=clock()
        )
        running = await _add(
            sessions, station.id, "recording.stalled", raised_at=clock(), microphone=MICROPHONE
        )

        async def ids(state: str) -> list[str]:
            return _ids(await client.get(ALERTS, params={"state": state}))

        assert await ids("active") == [running]
        assert await ids("resolved") == [over]
        assert await ids("active,resolved") == [running, over]
        assert await ids("acknowledged") == []
        assert await ids("acknowledged,active") == [running]

    async def test_the_list_can_be_filtered_by_station(
        self, client: httpx.AsyncClient, fleet: Fleet, sessions: Sessions, clock: FakeClock
    ) -> None:
        north = await fleet.add("Garten Nord")
        forest = await fleet.add("Waldrand")
        idle = await fleet.add("Bachlauf")
        of_north = await _add(sessions, north.id, "station.silent", raised_at=clock())
        clock.advance(minutes=1)
        of_forest = await _add(sessions, forest.id, "station.silent", raised_at=clock())

        async def ids(station_id: str) -> list[str]:
            return _ids(await client.get(ALERTS, params={"station_id": station_id}))

        assert await ids(north.id) == [of_north]
        assert await ids(f"{forest.id},{north.id}") == [of_forest, of_north]
        assert await ids(idle.id) == []

    async def test_the_list_comes_in_pages_newest_first(
        self, client: httpx.AsyncClient, fleet: Fleet, sessions: Sessions, clock: FakeClock
    ) -> None:
        station = await fleet.add("Garten Nord")
        expected: list[str] = []
        for _ in range(3):
            clock.advance(minutes=1)
            alert = await _add(
                sessions, station.id, "station.silent", raised_at=clock(), resolved_at=clock()
            )
            expected.insert(0, alert)

        first = await client.get(ALERTS, params={"limit": 2})
        second = await client.get(
            ALERTS, params={"limit": 2, "cursor": first.json()["next_cursor"]}
        )

        assert _ids(first) + _ids(second) == expected
        assert second.json()["next_cursor"] is None

    @pytest.mark.parametrize(
        ("params", "pointer", "code"),
        [
            ({"state": "snoozed"}, "state", "not_allowed"),
            ({"station_id": "garten-nord"}, "station_id", "invalid_format"),
            ({"limit": 0}, "limit", "out_of_range"),
            ({"cursor": "not-a-cursor"}, "cursor", "invalid_cursor"),
        ],
    )
    async def test_a_parameter_that_makes_no_sense_is_refused(
        self, client: httpx.AsyncClient, params: dict[str, Any], pointer: str, code: str
    ) -> None:
        response = await client.get(ALERTS, params=params)

        assert response.status_code == 422
        [error] = response.json()["errors"]
        assert (error["pointer"], error["code"]) == (pointer, code)


@pytest.mark.integration
class TestAcknowledging:
    async def test_acknowledging_is_reserved(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        contract: Contract,
    ) -> None:
        station = await fleet.add("Garten Nord")
        alert = await _add(sessions, station.id, "station.silent", raised_at=clock())

        response = await client.post(f"{ALERTS}/{alert}/acknowledge")

        assert response.status_code == 404
        contract.assert_conforms(response)
        assert response.json()["code"] == "module_unavailable"
        assert _ids(await client.get(ALERTS, params={"state": "active"})) == [alert]
