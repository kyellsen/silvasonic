"""Stations as the Console reads them: none, one and several (ADR-0047 §2.6)."""

import copy
import uuid
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from silvasonic.fleet import models
from silvasonic.fleet.settings import FleetServerSettings
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ._support import PREFIX, Contract, FakeClock, Fleet, bearer, build_report, iso, restarted

STATIONS = PREFIX + "/stations"
MICROPHONE = "0193a000-0000-7000-8000-0000000000a1"

type Sessions = async_sessionmaker[AsyncSession]


async def _count(sessions: Sessions, model: type[models.Base]) -> int:
    async with sessions() as session:
        return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


async def _add_alert(
    sessions: Sessions,
    station_id: str,
    *,
    raised_at: datetime,
    severity: str = "critical",
    resolved_at: datetime | None = None,
) -> None:
    async with sessions() as session:
        session.add(
            models.Alert(
                station_id=uuid.UUID(station_id),
                code="recording.stalled",
                severity=severity,
                subject_type="microphone",
                subject_id=MICROPHONE,
                raised_at=raised_at,
                resolved_at=resolved_at,
            )
        )
        await session.commit()


def _names(response: httpx.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return [item["name"] for item in response.json()["items"]]


@pytest.mark.integration
class TestListingStations:
    async def test_without_a_station_the_list_is_empty(
        self, client: httpx.AsyncClient, contract: Contract
    ) -> None:
        response = await client.get(STATIONS)

        assert response.status_code == 200
        contract.assert_conforms(response)
        assert response.json() == {"items": [], "next_cursor": None}

    async def test_a_token_that_never_reported_is_no_station(
        self, client: httpx.AsyncClient, secret: str
    ) -> None:
        assert (await client.get(STATIONS)).json()["items"] == []

    async def test_one_station_appears_with_its_report_as_received(
        self, client: httpx.AsyncClient, fleet: Fleet, clock: FakeClock, contract: Contract
    ) -> None:
        """A field of a later station version passes through the server untouched."""
        station = await fleet.add("Garten Nord", field_of_a_later_version={"a": 1})

        response = await client.get(STATIONS)

        assert response.status_code == 200
        contract.assert_conforms(response)
        [item] = response.json()["items"]
        assert item["id"] == station.id
        assert item["name"] == "Garten Nord"
        assert item["state"] == "ok"
        assert item["first_report_at"] == item["last_report_at"] == iso(clock())
        assert item["silent_since"] is None
        assert item["clock_offset_s"] == 0.0
        assert item["alerts"] == {"critical_count": 0, "warning_count": 0}
        assert item["report"] == station.last_report
        assert item["report"]["field_of_a_later_version"] == {"a": 1}

    async def test_the_last_report_replaces_the_one_before(
        self, client: httpx.AsyncClient, fleet: Fleet, clock: FakeClock
    ) -> None:
        station = await fleet.add("Garten Nord")
        first_contact = iso(clock())
        clock.advance(minutes=1)
        await fleet.report(station, dropped_count=3)

        [item] = (await client.get(STATIONS)).json()["items"]

        assert item["first_report_at"] == first_contact
        assert item["last_report_at"] == iso(clock())
        assert item["report"]["dropped_count"] == 3

    async def test_the_clock_offset_is_positive_when_the_station_clock_is_behind(
        self, client: httpx.AsyncClient, fleet: Fleet, clock: FakeClock, example: dict[str, Any]
    ) -> None:
        station = await fleet.add("Garten Nord")
        clock.advance(minutes=1)
        behind = build_report(
            example, clock() - timedelta(seconds=90), station_id=station.id, name=station.name
        )
        await client.post(PREFIX + "/reports", json=behind, headers=bearer(station.secret))

        [item] = (await client.get(STATIONS)).json()["items"]

        assert item["clock_offset_s"] == 90.0
        assert item["state"] == "degraded"

    async def test_stations_are_ordered_by_name_without_regard_to_case(
        self, client: httpx.AsyncClient, fleet: Fleet
    ) -> None:
        for name in ("Waldrand", "bachlauf", "Garten Nord"):
            await fleet.add(name)

        assert _names(await client.get(STATIONS)) == ["bachlauf", "Garten Nord", "Waldrand"]

    async def test_the_list_comes_in_pages(
        self, client: httpx.AsyncClient, fleet: Fleet, contract: Contract
    ) -> None:
        for name in ("Waldrand", "bachlauf", "Garten Nord"):
            await fleet.add(name)

        first = await client.get(STATIONS, params={"limit": 2})
        contract.assert_conforms(first)
        cursor = first.json()["next_cursor"]
        second = await client.get(STATIONS, params={"limit": 2, "cursor": cursor})

        assert _names(first) == ["bachlauf", "Garten Nord"]
        assert _names(second) == ["Waldrand"]
        assert second.json()["next_cursor"] is None

    @pytest.mark.parametrize(
        ("params", "pointer", "code"),
        [
            ({"limit": 0}, "limit", "out_of_range"),
            ({"limit": 501}, "limit", "out_of_range"),
            ({"cursor": "not-a-cursor"}, "cursor", "invalid_cursor"),
            ({"state": "asleep"}, "state", "not_allowed"),
        ],
    )
    async def test_a_parameter_that_makes_no_sense_is_refused(
        self, client: httpx.AsyncClient, params: dict[str, Any], pointer: str, code: str
    ) -> None:
        response = await client.get(STATIONS, params=params)

        assert response.status_code == 422
        [error] = response.json()["errors"]
        assert (error["pointer"], error["code"]) == (pointer, code)

    async def test_active_alerts_are_counted_by_severity(
        self, client: httpx.AsyncClient, fleet: Fleet, sessions: Sessions, clock: FakeClock
    ) -> None:
        station = await fleet.add("Garten Nord")
        other = await fleet.add("Waldrand")
        earlier = clock() - timedelta(hours=2)
        await _add_alert(sessions, station.id, raised_at=earlier, resolved_at=clock())
        await _add_alert(sessions, station.id, raised_at=clock())
        await _add_alert(sessions, other.id, raised_at=clock(), severity="warning")

        items = (await client.get(STATIONS)).json()["items"]

        assert [item["alerts"] for item in items] == [
            {"critical_count": 1, "warning_count": 0},
            {"critical_count": 0, "warning_count": 1},
        ]


@pytest.mark.integration
class TestStationState:
    async def test_the_state_is_what_the_last_report_says(
        self, client: httpx.AsyncClient, fleet: Fleet
    ) -> None:
        await fleet.add("a ok")
        await fleet.add("b degraded", storage=None)
        await fleet.add("c error", segment_age=timedelta(minutes=20))

        items = (await client.get(STATIONS)).json()["items"]

        assert [item["state"] for item in items] == ["ok", "degraded", "error"]

    async def test_a_station_is_silent_after_the_silence_period_and_not_a_second_sooner(
        self, client: httpx.AsyncClient, fleet: Fleet, clock: FakeClock, contract: Contract
    ) -> None:
        station = await fleet.add("Garten Nord")
        last_contact = iso(clock())
        clock.advance(minutes=14, seconds=59)
        [before] = (await client.get(STATIONS)).json()["items"]
        clock.advance(seconds=1)

        response = await client.get(f"{STATIONS}/{station.id}")

        contract.assert_conforms(response)
        after = response.json()
        assert (before["state"], before["silent_since"]) == ("ok", None)
        assert (after["state"], after["silent_since"]) == ("silent", last_contact)
        assert after["report"] == station.last_report

    async def test_silence_outranks_what_the_last_report_said(
        self, client: httpx.AsyncClient, fleet: Fleet, clock: FakeClock
    ) -> None:
        await fleet.add("Garten Nord", segment_age=timedelta(minutes=20))
        clock.advance(minutes=15)

        [item] = (await client.get(STATIONS)).json()["items"]

        assert item["state"] == "silent"

    async def test_a_report_ends_the_silence(
        self, client: httpx.AsyncClient, fleet: Fleet, clock: FakeClock
    ) -> None:
        station = await fleet.add("Garten Nord")
        clock.advance(hours=2)
        await fleet.report(station, dropped_count=119)

        [item] = (await client.get(STATIONS)).json()["items"]

        assert (item["state"], item["silent_since"]) == ("ok", None)

    async def test_the_silence_period_is_a_setting(
        self,
        fleet: Fleet,
        settings: FleetServerSettings,
        engine: AsyncEngine,
        clock: FakeClock,
    ) -> None:
        await fleet.add("Garten Nord")
        impatient = settings.model_copy(update={"SILENT_AFTER_S": 120.0})
        clock.advance(days=-1)
        async with restarted(impatient, engine, clock) as server:
            client = server.client
            clock.advance(days=1, minutes=2)

            [item] = (await client.get(STATIONS)).json()["items"]

        assert item["state"] == "silent"

    async def test_after_a_restart_nobody_is_silent_until_the_server_listened_for_one_period(
        self,
        fleet: Fleet,
        settings: FleetServerSettings,
        engine: AsyncEngine,
        clock: FakeClock,
    ) -> None:
        """While the server was down no station could report: that is not their silence."""
        await fleet.add("Garten Nord")
        last_contact = iso(clock())
        clock.advance(hours=3)
        async with restarted(settings, engine, clock) as server:
            client = server.client
            [at_start] = (await client.get(STATIONS)).json()["items"]
            clock.advance(minutes=14, seconds=59)
            [before] = (await client.get(STATIONS)).json()["items"]
            clock.advance(seconds=1)
            [after] = (await client.get(STATIONS)).json()["items"]

        assert (at_start["state"], before["state"]) == ("ok", "ok")
        assert (after["state"], after["silent_since"]) == ("silent", last_contact)

    async def test_the_list_can_be_filtered_by_state(
        self, client: httpx.AsyncClient, fleet: Fleet, clock: FakeClock
    ) -> None:
        """The filter judges silence as the answer does."""
        awake = await fleet.add("a awake")
        await fleet.add("b degraded, then silent", storage=None)
        await fleet.add("c error, then silent", segment_age=timedelta(minutes=20))
        clock.advance(minutes=14)
        await fleet.report(awake)
        clock.advance(minutes=1)

        async def names(state: str) -> list[str]:
            return _names(await client.get(STATIONS, params={"state": state}))

        assert await names("ok") == ["a awake"]
        assert await names("silent") == ["b degraded, then silent", "c error, then silent"]
        assert await names("degraded") == []
        assert await names("error") == []
        assert len(await names("ok,silent")) == 3
        repeated = await client.get(STATIONS, params=[("state", "ok"), ("state", "silent")])
        assert len(_names(repeated)) == 3

    async def test_the_filter_knows_the_restart_too(
        self,
        fleet: Fleet,
        settings: FleetServerSettings,
        engine: AsyncEngine,
        clock: FakeClock,
    ) -> None:
        await fleet.add("Garten Nord", storage=None)
        clock.advance(hours=3)
        async with restarted(settings, engine, clock) as server:
            client = server.client
            silent = await client.get(STATIONS, params={"state": "silent"})
            degraded = await client.get(STATIONS, params={"state": "degraded"})

        assert _names(silent) == []
        assert _names(degraded) == ["Garten Nord"]

    async def test_degraded_reasons_named_for_disconnected_mic_from_older_station(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        """F3: server names ``microphone_not_connected`` even when an older station sent ``ok``."""
        mics = copy.deepcopy(example["microphones"])
        mics[1]["enabled"] = True
        mics[1]["enrollment_state"] = "enrolled"
        mics[1]["connection_state"] = "disconnected"
        mics[1]["recording"]["state"] = "stopped"
        status = copy.deepcopy(example["status"])
        status["state"] = "ok"

        station = await fleet.add("Garten Nord", status=status, microphones=mics)

        list_response = await client.get(STATIONS)
        single_response = await client.get(f"{STATIONS}/{station.id}")

        assert list_response.status_code == 200
        assert single_response.status_code == 200
        contract.assert_conforms(list_response)
        contract.assert_conforms(single_response)
        [listed] = list_response.json()["items"]
        single = single_response.json()
        assert listed["state"] == "degraded"
        assert listed["degraded_reasons"] == ["microphone_not_connected"]
        assert single["state"] == "degraded"
        assert single["degraded_reasons"] == ["microphone_not_connected"]

    async def test_degraded_reasons_empty_for_ok_error_and_silent_stations(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
    ) -> None:
        ok_station = await fleet.add("a ok")
        err_station = await fleet.add("b error", segment_age=timedelta(minutes=20))
        silent_station = await fleet.add("c silent", storage=None)

        clock.advance(minutes=14)
        await fleet.report(ok_station)
        await fleet.report(err_station, segment_age=timedelta(minutes=20))
        clock.advance(minutes=1)

        items = {item["id"]: item for item in (await client.get(STATIONS)).json()["items"]}
        assert (items[ok_station.id]["state"], items[ok_station.id]["degraded_reasons"]) == (
            "ok",
            [],
        )
        assert (items[err_station.id]["state"], items[err_station.id]["degraded_reasons"]) == (
            "error",
            [],
        )
        assert (
            items[silent_station.id]["state"],
            items[silent_station.id]["degraded_reasons"],
        ) == ("silent", [])


@pytest.mark.integration
class TestOneStation:
    async def test_one_station_is_the_item_of_the_list(
        self, client: httpx.AsyncClient, fleet: Fleet, contract: Contract
    ) -> None:
        station = await fleet.add("Garten Nord")
        await fleet.add("Waldrand")

        response = await client.get(f"{STATIONS}/{station.id}")

        assert response.status_code == 200
        contract.assert_conforms(response)
        assert response.json() == (await client.get(STATIONS)).json()["items"][0]

    async def test_an_unknown_station_is_not_found(
        self, client: httpx.AsyncClient, fleet: Fleet, contract: Contract
    ) -> None:
        await fleet.add("Garten Nord")

        response = await client.get(f"{STATIONS}/{uuid.uuid4()}")

        assert response.status_code == 404
        contract.assert_conforms(response)
        assert response.json()["code"] == "not_found"

    async def test_what_is_no_id_is_refused(self, client: httpx.AsyncClient) -> None:
        response = await client.get(f"{STATIONS}/garten-nord")

        assert response.status_code == 422
        assert response.json()["errors"][0]["code"] == "invalid_format"


@pytest.mark.integration
class TestForgettingAStation:
    async def test_a_forgotten_station_is_gone_with_everything_it_sent(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        contract: Contract,
    ) -> None:
        station = await fleet.add("Garten Nord")
        kept = await fleet.add("Waldrand")
        await _add_alert(sessions, station.id, raised_at=clock())
        await _add_alert(sessions, kept.id, raised_at=clock())

        response = await client.delete(f"{STATIONS}/{station.id}")

        assert response.status_code == 204
        contract.assert_conforms(response)
        assert _names(await client.get(STATIONS)) == ["Waldrand"]
        assert await _count(sessions, models.Sample) == 1
        assert await _count(sessions, models.Alert) == 1
        assert await _count(sessions, models.Token) == 1
        days_of_one_station = len(station.last_report["detection_timeline"]["items"])
        assert await _count(sessions, models.DailyCount) == days_of_one_station

    async def test_a_forgotten_station_needs_a_new_token_to_come_back(
        self, client: httpx.AsyncClient, fleet: Fleet, clock: FakeClock, example: dict[str, Any]
    ) -> None:
        station = await fleet.add("Garten Nord")
        await client.delete(f"{STATIONS}/{station.id}")
        clock.advance(minutes=1)

        report = build_report(example, clock(), station_id=station.id)
        response = await client.post(
            PREFIX + "/reports", json=report, headers=bearer(station.secret)
        )

        assert response.status_code == 401
        assert (await client.get(STATIONS)).json()["items"] == []

    async def test_forgetting_an_unknown_station_is_not_found(
        self, client: httpx.AsyncClient, fleet: Fleet, contract: Contract
    ) -> None:
        await fleet.add("Garten Nord")

        response = await client.delete(f"{STATIONS}/{uuid.uuid4()}")

        assert response.status_code == 404
        contract.assert_conforms(response)
        assert len((await client.get(STATIONS)).json()["items"]) == 1


def _day(start: str, detections: int, species: int) -> dict[str, Any]:
    return {"start": start, "detection_count": detections, "species_count": species}


def _timeline(*days: dict[str, Any], timezone: str = "UTC") -> dict[str, Any]:
    return {"bucket": "day", "timezone": timezone, "items": list(days)}


@pytest.mark.integration
class TestDetectionTimeline:
    def _url(self, station_id: object) -> str:
        return f"{STATIONS}/{station_id}/stats/detections/timeline"

    async def test_the_days_are_those_the_station_reported(
        self, client: httpx.AsyncClient, fleet: Fleet, contract: Contract
    ) -> None:
        station = await fleet.add("Garten Nord")
        await fleet.add(
            "Waldrand", detection_timeline=_timeline(_day("2027-01-01T00:00:00Z", 1, 1))
        )

        response = await client.get(self._url(station.id), params={"bucket": "day"})

        assert response.status_code == 200
        contract.assert_conforms(response)
        assert response.json() == {
            "bucket": "day",
            "timezone": "UTC",
            "items": [
                _day("2026-12-31T00:00:00Z", 412, 19),
                _day("2027-01-01T00:00:00Z", 37, 6),
            ],
        }

    async def test_days_stay_after_they_left_the_report(
        self, client: httpx.AsyncClient, fleet: Fleet, clock: FakeClock
    ) -> None:
        """The report carries eight days; the server keeps every day it ever got."""
        station = await fleet.add(
            "Garten Nord",
            detection_timeline=_timeline(
                _day("2026-12-30T00:00:00Z", 5, 2), _day("2026-12-31T00:00:00Z", 400, 18)
            ),
        )
        clock.advance(minutes=1)
        await fleet.report(
            station,
            detection_timeline=_timeline(
                _day("2026-12-31T00:00:00Z", 412, 19), _day("2027-01-01T00:00:00Z", 37, 6)
            ),
        )

        response = await client.get(self._url(station.id), params={"bucket": "day"})

        assert response.json()["items"] == [
            _day("2026-12-30T00:00:00Z", 5, 2),
            _day("2026-12-31T00:00:00Z", 412, 19),
            _day("2027-01-01T00:00:00Z", 37, 6),
        ]

    async def test_from_is_inclusive_and_to_exclusive(
        self, client: httpx.AsyncClient, fleet: Fleet
    ) -> None:
        station = await fleet.add("Garten Nord")
        params = {"bucket": "day", "from": "2026-12-31T00:00:00Z", "to": "2027-01-01T00:00:00Z"}

        response = await client.get(self._url(station.id), params=params)

        assert response.json()["items"] == [_day("2026-12-31T00:00:00Z", 412, 19)]

    async def test_the_days_are_those_of_the_stations_time_zone(
        self, client: httpx.AsyncClient, fleet: Fleet
    ) -> None:
        berlin = _timeline(_day("2026-12-31T23:00:00Z", 37, 6), timezone="Europe/Berlin")
        station = await fleet.add("Garten Nord", detection_timeline=berlin)

        response = await client.get(self._url(station.id), params={"bucket": "day"})

        assert response.json() == berlin

    async def test_a_report_without_the_timeline_keeps_the_days_and_names_the_stations_zone(
        self, client: httpx.AsyncClient, fleet: Fleet, clock: FakeClock
    ) -> None:
        station = await fleet.add("Garten Nord")
        clock.advance(minutes=1)
        await fleet.report(station, detection_timeline=None)

        response = await client.get(self._url(station.id), params={"bucket": "day"})

        assert response.json()["timezone"] == station.last_report["station"]["timezone"]
        assert len(response.json()["items"]) == 2

    @pytest.mark.parametrize("bucket", ["hour", "week", "month"])
    async def test_any_bucket_but_day_is_not_supported(
        self, client: httpx.AsyncClient, fleet: Fleet, contract: Contract, bucket: str
    ) -> None:
        station = await fleet.add("Garten Nord")

        response = await client.get(self._url(station.id), params={"bucket": bucket})

        assert response.status_code == 422
        contract.assert_conforms(response)
        [error] = response.json()["errors"]
        assert (error["pointer"], error["code"]) == ("bucket", "not_supported")

    @pytest.mark.parametrize(
        ("params", "pointer", "code"),
        [
            ({}, "bucket", "required"),
            ({"bucket": "day", "from": "yesterday"}, "from", "invalid_format"),
            (
                {"bucket": "day", "from": "2027-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"},
                "to",
                "invalid_range",
            ),
        ],
    )
    async def test_a_parameter_that_makes_no_sense_is_refused(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        params: dict[str, str],
        pointer: str,
        code: str,
    ) -> None:
        station = await fleet.add("Garten Nord")

        response = await client.get(self._url(station.id), params=params)

        assert response.status_code == 422
        [error] = response.json()["errors"]
        assert (error["pointer"], error["code"]) == (pointer, code)

    async def test_an_unknown_station_is_not_found(
        self, client: httpx.AsyncClient, contract: Contract
    ) -> None:
        response = await client.get(self._url(uuid.uuid4()), params={"bucket": "day"})

        assert response.status_code == 404
        contract.assert_conforms(response)
        assert response.json()["code"] == "not_found"

    async def test_timeline_delivers_categories_with_constant_query_count(
        self,
        app: Any,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        contract: Contract,
    ) -> None:
        """R4: GET timeline delivers categories in order with O(1) SQL queries."""
        from datetime import UTC, datetime, timedelta

        from sqlalchemy import event

        one_day = {
            **_day("2027-01-01T00:00:00Z", 37, 6),
            "categories": [
                {
                    "category": "human",
                    "record_type": "sound_class",
                    "detection_count": 2,
                    "species_count": 1,
                },
                {
                    "category": "bird",
                    "record_type": "species",
                    "detection_count": 35,
                    "species_count": 6,
                },
            ],
        }
        station_small = await fleet.add("Small", detection_timeline=_timeline(one_day))

        base = datetime(2027, 1, 1, 0, 0, tzinfo=UTC)
        many_days = [
            {
                **_day((base - timedelta(days=offset)).isoformat().replace("+00:00", "Z"), 20, 4),
                "categories": [
                    {
                        "category": "bird",
                        "record_type": "species",
                        "detection_count": 15,
                        "species_count": 3,
                    },
                    {
                        "category": "bat",
                        "record_type": "species",
                        "detection_count": 5,
                        "species_count": 1,
                    },
                ],
            }
            for offset in range(7, -1, -1)
        ]
        station_many = await fleet.add("Many", detection_timeline=_timeline(*many_days))

        sync_engine = app.state.sessions.kw["bind"].sync_engine
        queries: list[str] = []

        def _count_query(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
            queries.append(statement)

        event.listen(sync_engine, "before_cursor_execute", _count_query)
        try:
            queries.clear()
            small_resp = await client.get(self._url(station_small.id), params={"bucket": "day"})
            small_queries = len(queries)

            queries.clear()
            many_resp = await client.get(self._url(station_many.id), params={"bucket": "day"})
            many_queries = len(queries)
        finally:
            event.remove(sync_engine, "before_cursor_execute", _count_query)

        assert small_resp.status_code == 200
        assert many_resp.status_code == 200
        contract.assert_conforms(small_resp)
        contract.assert_conforms(many_resp)
        # Ordered in SPECIES_CATEGORY_ORDER (bird before human)
        assert small_resp.json()["items"][0]["categories"] == [
            {
                "category": "bird",
                "record_type": "species",
                "detection_count": 35,
                "species_count": 6,
            },
            {
                "category": "human",
                "record_type": "sound_class",
                "detection_count": 2,
                "species_count": 1,
            },
        ]
        assert len(many_resp.json()["items"]) == 8
        assert all(len(item["categories"]) == 2 for item in many_resp.json()["items"])
        assert many_queries == small_queries
        assert many_queries <= 4


@pytest.mark.integration
class TestWhatTheServerDoesNotHold:
    async def test_the_history_of_reports_is_reserved(
        self, client: httpx.AsyncClient, fleet: Fleet, contract: Contract
    ) -> None:
        station = await fleet.add("Garten Nord")

        response = await client.get(f"{STATIONS}/{station.id}/reports")

        assert response.status_code == 404
        contract.assert_conforms(response)
        assert response.json()["code"] == "module_unavailable"

    @pytest.mark.parametrize(
        ("method", "resource"),
        [
            ("GET", "microphones"),
            ("GET", "recordings/0193a000-0000-7000-8000-0000000000b1/audio"),
            ("GET", "stats/detections/heatmap"),
            ("PATCH", "settings/recording"),
        ],
    )
    async def test_any_other_station_path_is_unavailable(
        self, client: httpx.AsyncClient, fleet: Fleet, method: str, resource: str
    ) -> None:
        """A station's resources keep their paths; the fleet server holds one of them."""
        station = await fleet.add("Garten Nord")

        response = await client.request(method, f"{STATIONS}/{station.id}/{resource}")

        assert response.status_code == 404
        assert response.headers["content-type"] == "application/problem+json"
        assert response.json()["code"] == "module_unavailable"

    async def test_missing_microphone_report_degrades_with_reason_and_no_push_alert(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        sessions: Sessions,
        clock: FakeClock,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        """mic2 R4: missing_count degrades with microphone_missing and triggers no push alert."""
        from silvasonic.fleet.alerting import judge
        from silvasonic.fleet.judgement import SilenceRule

        status_doc = copy.deepcopy(example["status"])
        status_doc["state"] = "degraded"
        status_doc["recording"] = {
            "recording_count": 0,
            "expected_count": 0,
            "missing_count": 1,
            "last_segment_at": None,
        }
        status_doc["alerts"] = {"critical_count": 0, "warning_count": 1}
        warning_alert = {
            "id": str(uuid.uuid4()),
            "code": "microphone.missing",
            "severity": "warning",
            "state": "active",
            "subject": None,
            "params": {"expected_count": 1, "missing_count": 1},
            "raised_at": iso(clock()),
            "acknowledged_at": None,
            "acknowledged_by": None,
            "resolved_at": None,
        }
        station = await fleet.add(
            "Bench One",
            status=status_doc,
            microphones=[],
            alerts=[warning_alert],
        )

        response = await client.get(f"{STATIONS}/{station.id}")
        assert response.status_code == 200
        contract.assert_conforms(response)
        body = response.json()
        assert body["state"] == "degraded"
        assert body["degraded_reasons"] == ["microphone_missing"]
        assert body["report"]["status"]["recording"]["missing_count"] == 1

        # Warning-only missing microphone raises no fleet alert row and sends no push.
        rule = SilenceRule.at(
            clock(),
            listening_since=clock() - timedelta(hours=1),
            silent_after=timedelta(minutes=15),
        )
        async with sessions() as session:
            changes = await judge(
                session,
                now=clock(),
                rule=rule,
                stalled_after=timedelta(minutes=15),
            )
            await session.commit()
        assert changes.raised == 0
        assert (await client.get(PREFIX + "/alerts")).json()["items"] == []
