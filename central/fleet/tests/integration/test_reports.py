"""``POST /reports``: a station with a token can deliver a report, nobody else can."""

import asyncio
import copy
import json
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from silvasonic.core.schemas.fleet import JUDGED_MICROPHONES, MAX_REPORT_BYTES
from silvasonic.fleet import models
from silvasonic.fleet.reports import TIMELINE_AFTER, TIMELINE_BEFORE
from silvasonic.fleet.routes import reports as reports_route
from silvasonic.fleet.settings import FleetServerSettings
from silvasonic.fleet.tokens import create_token, revoke_token
from silvasonic.fleet.watch import Watch
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from ._support import PREFIX, Contract, FakeClock, bearer, build_report, iso, new_station_id

REPORTS = PREFIX + "/reports"

type Sessions = async_sessionmaker[AsyncSession]


async def _count(sessions: Sessions, model: type[models.Base]) -> int:
    async with sessions() as session:
        return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


async def _station(sessions: Sessions) -> models.Station:
    async with sessions() as session:
        return (await session.execute(select(models.Station))).scalar_one()


@pytest.mark.integration
class TestAcceptingReports:
    async def test_a_report_is_accepted_and_creates_the_station(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        report = build_report(example, clock())
        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204
        contract.assert_conforms(response)
        station = await _station(sessions)
        assert str(station.id) == report["station"]["id"]
        assert station.name == "Garten Nord"
        assert station.first_report_at == station.last_report_at == clock()
        assert station.report_state == "ok"
        assert station.report == report
        assert await _count(sessions, models.Sample) == 1

    async def test_the_report_is_kept_as_received_unknown_fields_included(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        """A field a newer station sends reaches the Console through an older server."""
        report = build_report(example, clock())
        report["station"]["field_of_a_later_version"] = {"a": 1}
        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204
        assert (await _station(sessions)).report == report

    async def test_station_software_slot_arrives_at_server_and_returns_on_get(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        """R6: station.software.slot travels in POST /reports and returns on GET /stations/{id}."""
        report = build_report(example, clock())
        report["station"]["software"]["slot"] = {"booted": "b", "accepted": True}
        response = await client.post(REPORTS, json=report, headers=bearer(secret))
        assert response.status_code == 204

        get_resp = await client.get(f"{PREFIX}/stations/{report['station']['id']}")
        assert get_resp.status_code == 200
        contract.assert_conforms(get_resp)
        assert get_resp.json()["report"]["station"]["software"]["slot"] == {
            "booted": "b",
            "accepted": True,
        }

    async def test_the_first_report_binds_the_token(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        report = build_report(example, clock())
        await client.post(REPORTS, json=report, headers=bearer(secret))

        async with sessions() as session:
            token = (await session.execute(select(models.Token))).scalar_one()
        assert str(token.station_id) == report["station"]["id"]
        assert token.last_used_at == clock()

    async def test_the_numbers_of_the_report_are_kept(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        report = build_report(example, clock.now.replace(microsecond=0), dropped_count=7)
        clock.advance(seconds=0.4)
        await client.post(REPORTS, json=report, headers=bearer(secret))

        async with sessions() as session:
            sample = (await session.execute(select(models.Sample))).scalar_one()
        assert str(sample.id) == report["id"]
        assert sample.received_at == clock()
        assert sample.clock_offset_s == pytest.approx(0.4)
        assert sample.state == "ok"
        assert sample.dropped_count == 7
        assert (sample.recording_count, sample.expected_count) == (2, 2)
        assert sample.clock_synced is True
        assert sample.uptime_s == 864000
        assert sample.used_percent == pytest.approx(31.0)
        assert sample.days_until_cleanup == pytest.approx(9.07)
        assert (sample.upload_state, sample.upload_pending_count) == ("idle", 4)
        assert sample.software_version == report["station"]["software"]["version"]

    async def test_a_report_with_only_its_identity_is_accepted(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        """A station whose database is locked still says that it is alive."""
        report = build_report(
            example, clock(), status=None, microphones=None, storage=None, detection_timeline=None
        )
        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204
        assert (await _station(sessions)).report_state == "degraded"
        async with sessions() as session:
            sample = (await session.execute(select(models.Sample))).scalar_one()
        assert sample.recording_count is None
        assert sample.upload_pending_count is None
        assert await _count(sessions, models.DailyCount) == 0

    async def test_a_later_report_replaces_the_last_one(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        first_at = clock()
        await client.post(REPORTS, json=build_report(example, clock()), headers=bearer(secret))
        clock.advance(seconds=60)
        second = build_report(example, clock(), name="Garten Süd", storage=None)
        response = await client.post(REPORTS, json=second, headers=bearer(secret))

        assert response.status_code == 204
        station = await _station(sessions)
        assert station.name == "Garten Süd"
        assert station.first_report_at == first_at
        assert station.last_report_at == clock()
        assert station.report_state == "degraded"
        assert station.report == second
        assert await _count(sessions, models.Station) == 1
        assert await _count(sessions, models.Sample) == 2

    async def test_the_same_report_twice_leaves_one_row(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        """A station whose answer was lost sends it again at its next interval."""
        report = build_report(example, clock())
        await client.post(REPORTS, json=report, headers=bearer(secret))
        first = await _station(sessions)
        clock.advance(minutes=1)
        again = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert again.status_code == 204
        contract.assert_conforms(again)
        assert await _count(sessions, models.Sample) == 1
        assert (await _station(sessions)).last_report_at == first.last_report_at


@pytest.mark.integration
class TestDailyCounts:
    async def test_the_days_of_the_timeline_are_stored(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        report = build_report(example, clock())
        await client.post(REPORTS, json=report, headers=bearer(secret))

        assert await _count(sessions, models.DailyCount) == len(
            report["detection_timeline"]["items"]
        )

    async def test_a_day_reported_twice_is_stored_once_and_corrected(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        first = build_report(example, clock())
        await client.post(REPORTS, json=first, headers=bearer(secret))
        clock.advance(seconds=60)
        second = build_report(example, clock())
        today = second["detection_timeline"]["items"][-1]
        today["detection_count"] += 5
        today["species_count"] += 1
        await client.post(REPORTS, json=second, headers=bearer(secret))

        days = len(first["detection_timeline"]["items"])
        assert await _count(sessions, models.DailyCount) == days
        async with sessions() as session:
            newest = (
                await session.execute(
                    select(models.DailyCount).order_by(models.DailyCount.day_start.desc()).limit(1)
                )
            ).scalar_one()
        assert newest.detection_count == today["detection_count"]
        assert newest.species_count == today["species_count"]

    async def test_a_timeline_of_another_bucket_is_not_stored(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        report = build_report(example, clock())
        report["detection_timeline"]["bucket"] = "hour"
        await client.post(REPORTS, json=report, headers=bearer(secret))

        assert await _count(sessions, models.DailyCount) == 0

    async def test_daily_categories_store_correct_vanish_downgrade_and_cascade(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        """R4/D4/D5: store, correct, vanish, downgrade to no categories, open enum, delete."""
        first = build_report(example, clock())
        station_id = first["station"]["id"]
        day0, day1 = first["detection_timeline"]["items"]
        day0["categories"] = [
            {
                "category": "bird",
                "record_type": "species",
                "detection_count": 300,
                "species_count": 15,
            },
            {
                "category": "dragon",
                "record_type": "species",
                "detection_count": 12,
                "species_count": 2,
            },
            {
                "category": "human",
                "record_type": "sound_class",
                "detection_count": 4,
                "species_count": 1,
            },
        ]
        day1["detection_count"] = 0
        day1["species_count"] = 0
        day1["categories"] = []

        resp1 = await client.post(REPORTS, json=first, headers=bearer(secret))
        assert resp1.status_code == 204

        tl1 = await client.get(
            f"{PREFIX}/stations/{station_id}/stats/detections/timeline",
            params={"bucket": "day"},
        )
        assert tl1.status_code == 200
        items1 = tl1.json()["items"]
        assert items1[0]["categories"] == [
            {
                "category": "bird",
                "record_type": "species",
                "detection_count": 300,
                "species_count": 15,
            },
            {
                "category": "human",
                "record_type": "sound_class",
                "detection_count": 4,
                "species_count": 1,
            },
            {
                "category": "dragon",
                "record_type": "species",
                "detection_count": 12,
                "species_count": 2,
            },
        ]
        # Empty list means "nothing heard", never conflated with absent.
        assert items1[1]["categories"] == []

        # Re-report day0 with bird corrected and human vanished; day1 now lacks categories (D4).
        clock.advance(seconds=60)
        second = build_report(example, clock())
        second["detection_timeline"]["items"][0]["categories"] = [
            {
                "category": "bird",
                "record_type": "species",
                "detection_count": 350,
                "species_count": 17,
            }
        ]
        second["detection_timeline"]["items"][1].pop("categories", None)
        resp2 = await client.post(REPORTS, json=second, headers=bearer(secret))
        assert resp2.status_code == 204

        tl2 = await client.get(
            f"{PREFIX}/stations/{station_id}/stats/detections/timeline",
            params={"bucket": "day"},
        )
        items2 = tl2.json()["items"]
        assert items2[0]["categories"] == [
            {
                "category": "bird",
                "record_type": "species",
                "detection_count": 350,
                "species_count": 17,
            }
        ]
        assert "categories" not in items2[1]

        # Re-report day0 WITHOUT categories (downgraded station, D4): clears stale rows.
        clock.advance(seconds=60)
        third = build_report(example, clock())
        third["detection_timeline"]["items"][0]["detection_count"] = 500
        third["detection_timeline"]["items"][0]["species_count"] = 22
        third["detection_timeline"]["items"][0].pop("categories", None)
        third["detection_timeline"]["items"][1]["categories"] = [
            {
                "category": "bat",
                "record_type": "species",
                "detection_count": 7,
                "species_count": 2,
            }
        ]
        resp3 = await client.post(REPORTS, json=third, headers=bearer(secret))
        assert resp3.status_code == 204

        tl3 = await client.get(
            f"{PREFIX}/stations/{station_id}/stats/detections/timeline",
            params={"bucket": "day"},
        )
        items3 = tl3.json()["items"]
        assert items3[0]["detection_count"] == 500
        assert "categories" not in items3[0]
        assert items3[1]["categories"] == [
            {
                "category": "bat",
                "record_type": "species",
                "detection_count": 7,
                "species_count": 2,
            }
        ]

        # Deleting the station deletes its daily_category_counts too (D4).
        del_resp = await client.delete(f"{PREFIX}/stations/{station_id}")
        assert del_resp.status_code == 204
        assert await _count(sessions, models.DailyCount) == 0
        assert await _count(sessions, models.DailyCategoryCount) == 0

    async def test_hostile_daily_categories_harm_neither_totals_nor_report(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        """R4: duplicate, negative, huge, long-named, or too-many categories do not harm intake."""
        report = build_report(example, clock())
        station_id = report["station"]["id"]
        day0, day1 = report["detection_timeline"]["items"]
        day0["detection_count"] = 412
        day0["species_count"] = 19
        day0["categories"] = [
            # Valid entry
            {
                "category": "bird",
                "record_type": "species",
                "detection_count": 300,
                "species_count": 15,
            },
            # Duplicate category in the same day
            {
                "category": "bird",
                "record_type": "species",
                "detection_count": 999,
                "species_count": 99,
            },
            # Negative detection_count
            {
                "category": "bat",
                "record_type": "species",
                "detection_count": -5,
                "species_count": 1,
            },
            # Negative species_count
            {
                "category": "mammal",
                "record_type": "species",
                "detection_count": 3,
                "species_count": -1,
            },
            # Huge int64 count
            {
                "category": "amphibian",
                "record_type": "species",
                "detection_count": 2**62,
                "species_count": 2,
            },
            # Very long category name
            {
                "category": "x" * 200,
                "record_type": "species",
                "detection_count": 4,
                "species_count": 1,
            },
        ]
        # Very many categories on day1 (100 distinct valid open-enum categories)
        day1["detection_count"] = 37
        day1["species_count"] = 6
        day1["categories"] = [
            {
                "category": f"cat_{i:03d}",
                "record_type": "species",
                "detection_count": 1,
                "species_count": 1,
            }
            for i in range(100)
        ]

        resp = await client.post(REPORTS, json=report, headers=bearer(secret))
        assert resp.status_code == 204

        # Station, sample, and daily totals are completely intact.
        assert await _count(sessions, models.Station) == 1
        assert await _count(sessions, models.Sample) == 1
        tl = await client.get(
            f"{PREFIX}/stations/{station_id}/stats/detections/timeline",
            params={"bucket": "day"},
        )
        assert tl.status_code == 200
        items = tl.json()["items"]
        assert (items[0]["detection_count"], items[0]["species_count"]) == (412, 19)
        assert items[0]["categories"] == [
            {
                "category": "bird",
                "record_type": "species",
                "detection_count": 300,
                "species_count": 15,
            }
        ]
        assert (items[1]["detection_count"], items[1]["species_count"]) == (37, 6)
        assert len(items[1]["categories"]) <= 32
        assert len(items[1]["categories"]) > 0

    async def test_known_category_gets_its_own_record_type_not_the_reported_one(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        """A report cannot file human voices among the animals; an unknown group keeps its type."""
        report = build_report(example, clock())
        day = report["detection_timeline"]["items"][0]
        day["categories"] = [
            {
                "category": category,
                "record_type": record_type,
                "detection_count": 2,
                "species_count": 1,
            }
            for category, record_type in (
                ("bird", "sound_class"),
                ("human", "species"),
                ("a_later_group", "sound_class"),
            )
        ]

        assert (await client.post(REPORTS, json=report, headers=bearer(secret))).status_code == 204

        timeline = await client.get(
            f"{PREFIX}/stations/{report['station']['id']}/stats/detections/timeline",
            params={"bucket": "day"},
        )
        stored = {
            entry["category"]: entry["record_type"]
            for entry in timeline.json()["items"][0]["categories"]
        }
        assert stored == {
            "bird": "species",
            "human": "sound_class",
            "a_later_group": "sound_class",
        }

    async def test_dropped_daily_categories_log_at_most_once_per_hour_per_station(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        """Dropped daily categories are counted per station and logged at most once an hour."""

        def _hostile_report() -> dict[str, Any]:
            rep = build_report(example, clock())
            rep["detection_timeline"]["items"][0]["categories"] = [
                {
                    "category": "x" * 200,
                    "record_type": "species",
                    "detection_count": 4,
                    "species_count": 1,
                }
            ]
            return rep

        first = _hostile_report()
        station_id = uuid.UUID(first["station"]["id"])

        with capture_logs() as logs:
            assert (
                await client.post(REPORTS, json=first, headers=bearer(secret))
            ).status_code == 204
            clock.advance(minutes=1)
            assert (
                await client.post(REPORTS, json=_hostile_report(), headers=bearer(secret))
            ).status_code == 204
            clock.advance(hours=1)
            assert (
                await client.post(REPORTS, json=_hostile_report(), headers=bearer(secret))
            ).status_code == 204

        drop_logs = [
            entry for entry in logs if entry.get("event") == "fleet.daily_categories_dropped"
        ]
        assert len(drop_logs) == 2
        assert drop_logs[0]["total_dropped"] == 1
        assert drop_logs[1]["total_dropped"] == 3
        assert app.state.category_drops.count(station_id) == 3

        assert (await client.delete(f"{PREFIX}/stations/{station_id}")).status_code == 204
        assert app.state.category_drops.count(station_id) == 0


@pytest.mark.integration
class TestRefusingReports:
    @pytest.mark.parametrize(
        "headers",
        [{}, {"Authorization": "Bearer sft_unknown"}, {"Authorization": "Basic dXNlcjpwYXNz"}],
    )
    async def test_without_a_valid_token_nothing_is_accepted(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        example: dict[str, Any],
        contract: Contract,
        headers: dict[str, str],
    ) -> None:
        response = await client.post(REPORTS, json=build_report(example, clock()), headers=headers)

        assert response.status_code == 401
        assert response.json()["code"] == "unauthenticated"
        assert response.headers["www-authenticate"] == "Bearer"
        contract.assert_conforms(response)
        assert await _count(sessions, models.Station) == 0

    @pytest.mark.parametrize("secret_sent", ["sft_unknown", "sft_" + "x" * 43])
    async def test_a_stranger_never_takes_the_write_lock(
        self,
        client: httpx.AsyncClient,
        settings: FleetServerSettings,
        secret: str,
        clock: FakeClock,
        example: dict[str, Any],
        secret_sent: str,
    ) -> None:
        """Requests without a known token must not starve reports and the watch."""
        holder = sqlite3.connect(settings.DB_PATH, isolation_level=None)
        try:
            holder.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            response = await client.post(
                REPORTS, json=build_report(example, clock()), headers=bearer(secret_sent)
            )
            took_s = time.monotonic() - started
        finally:
            holder.execute("ROLLBACK")
            holder.close()

        assert response.status_code == 401
        assert took_s < 2.0

    async def test_an_unknown_and_a_revoked_token_get_the_same_answer(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        await client.post(REPORTS, json=build_report(example, clock()), headers=bearer(secret))
        async with sessions() as session:
            token = (await session.execute(select(models.Token))).scalar_one()
            assert await revoke_token(session, token.id)
            await session.commit()
        clock.advance(seconds=60)
        report = build_report(example, clock())
        revoked = await client.post(REPORTS, json=report, headers=bearer(secret))
        unknown = await client.post(REPORTS, json=report, headers=bearer("sft_" + "x" * 43))

        assert revoked.status_code == unknown.status_code == 401
        strip = {"request_id"}
        assert {k: v for k, v in revoked.json().items() if k not in strip} == {
            k: v for k, v in unknown.json().items() if k not in strip
        }
        assert await _count(sessions, models.Sample) == 1

    async def test_a_token_bound_to_another_station_is_refused(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        await client.post(REPORTS, json=build_report(example, clock()), headers=bearer(secret))
        clock.advance(seconds=60)
        other = build_report(example, clock(), station_id=new_station_id())
        response = await client.post(REPORTS, json=other, headers=bearer(secret))

        assert response.status_code == 409
        assert response.json()["code"] == "station_mismatch"
        contract.assert_conforms(response)
        assert await _count(sessions, models.Station) == 1

    async def test_an_unbound_token_cannot_take_over_a_known_station(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        """A token that leaked before its use must not report as another station."""
        await client.post(REPORTS, json=build_report(example, clock()), headers=bearer(secret))
        async with sessions() as session:
            _, leaked = await create_token(session, "not yet used", now=clock())
            await session.commit()
        clock.advance(seconds=60)
        response = await client.post(
            REPORTS, json=build_report(example, clock()), headers=bearer(leaked)
        )

        assert response.status_code == 409
        assert response.json()["code"] == "station_mismatch"
        contract.assert_conforms(response)
        assert await _count(sessions, models.Sample) == 1
        async with sessions() as session:
            unbound = await session.execute(
                select(models.Token).where(models.Token.station_id.is_(None))
            )
            assert len(unbound.all()) == 1

    async def test_a_second_token_can_take_over_a_station(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        """Rotation: create a second token for the station's id, then revoke the first."""
        await client.post(REPORTS, json=build_report(example, clock()), headers=bearer(secret))
        async with sessions() as session:
            _, second = await create_token(
                session,
                "Garten Nord, new",
                now=clock(),
                station_id=uuid.UUID(example["station"]["id"]),
            )
            await session.commit()
        clock.advance(seconds=60)
        response = await client.post(
            REPORTS, json=build_report(example, clock()), headers=bearer(second)
        )

        assert response.status_code == 204
        assert await _count(sessions, models.Station) == 1
        assert await _count(sessions, models.Sample) == 2

    @pytest.mark.parametrize(
        ("path", "raw"),
        [
            (("storage", "used_percent"), "NaN"),
            (("storage", "used_percent"), "Infinity"),
            (("storage", "used_percent"), "-Infinity"),
            (("storage", "used_percent"), "1e400"),
            (("dropped_count",), str(2**63)),
            (("dropped_count",), "1e30"),
            (("dropped_count",), '"99999999999999999999"'),
            (("status", "uptime_s"), str(2**64)),
            (("status", "uptime_s"), str(-(2**63) - 1)),
        ],
    )
    async def test_a_number_the_server_cannot_store_is_refused(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        contract: Contract,
        path: tuple[str, ...],
        raw: str,
    ) -> None:
        """Before review finding 8 each of these was a 500, every minute."""
        report = build_report(example, clock())
        target = report
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = "__NUMBER__"
        body = json.dumps(report).replace('"__NUMBER__"', raw)

        response = await client.post(
            REPORTS,
            content=body,
            headers={**bearer(secret), "content-type": "application/json"},
        )

        assert response.status_code == 422, response.text
        assert response.json()["code"] == "validation_failed"
        contract.assert_conforms(response)
        assert await _count(sessions, models.Sample) == 0

    async def test_the_largest_integer_that_fits_is_accepted(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        report = build_report(example, clock(), dropped_count=2**63 - 1)
        report["status"]["uptime_s"] = 2**63 - 1

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204, response.text
        assert await _count(sessions, models.Sample) == 1

    async def test_a_body_that_is_too_large_is_refused(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        report = build_report(example, clock())
        report["station"]["padding"] = "x" * MAX_REPORT_BYTES
        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 413
        assert response.json()["code"] == "payload_too_large"
        contract.assert_conforms(response)
        assert await _count(sessions, models.Station) == 0

    async def test_a_body_that_hides_its_length_is_refused_while_it_is_read(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        report = build_report(example, clock())
        report["station"]["padding"] = "x" * MAX_REPORT_BYTES
        body = json.dumps(report).encode()

        async def chunks() -> AsyncIterator[bytes]:
            for start in range(0, len(body), 65536):
                yield body[start : start + 65536]

        response = await client.post(REPORTS, content=chunks(), headers=bearer(secret))

        assert response.status_code == 413

    async def test_a_report_just_under_the_limit_is_accepted(
        self, client: httpx.AsyncClient, clock: FakeClock, secret: str, example: dict[str, Any]
    ) -> None:
        report = build_report(example, clock())
        report["station"]["padding"] = ""
        room = MAX_REPORT_BYTES - len(json.dumps(report).encode())
        report["station"]["padding"] = "x" * room
        body = json.dumps(report).encode()
        assert len(body) == MAX_REPORT_BYTES
        headers = {**bearer(secret), "Content-Type": "application/json"}
        response = await client.post(REPORTS, content=body, headers=headers)

        assert response.status_code == 204

    async def test_an_invalid_report_names_its_fields(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        report = build_report(example, clock(), dropped_count=-1)
        del report["station"]["name"]
        report["microphones"][0]["connection_state"] = "plugged"
        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 422
        problem = response.json()
        assert problem["code"] == "validation_failed"
        assert {error["pointer"] for error in problem["errors"]} == {
            "/dropped_count",
            "/station/name",
            "/microphones/0/connection_state",
        }
        contract.assert_conforms(response)
        assert await _count(sessions, models.Station) == 0

    async def test_a_body_that_is_not_json_is_refused(
        self, client: httpx.AsyncClient, secret: str, contract: Contract
    ) -> None:
        response = await client.post(REPORTS, content=b"{not json", headers=bearer(secret))

        assert response.status_code == 422
        contract.assert_conforms(response)

    async def test_reports_that_come_too_fast_are_refused(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        await client.post(REPORTS, json=build_report(example, clock()), headers=bearer(secret))
        clock.advance(seconds=4)
        response = await client.post(
            REPORTS, json=build_report(example, clock()), headers=bearer(secret)
        )

        assert response.status_code == 429
        assert response.json()["code"] == "rate_limited"
        assert response.headers["retry-after"] == "6"
        contract.assert_conforms(response)
        assert await _count(sessions, models.Sample) == 1

    async def test_a_clock_set_back_refuses_no_report(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        """A report after the server's clock was stepped back an hour is not too fast."""
        await client.post(REPORTS, json=build_report(example, clock()), headers=bearer(secret))
        clock.advance(minutes=1)
        clock.step(hours=-1)
        response = await client.post(
            REPORTS, json=build_report(example, clock()), headers=bearer(secret)
        )

        assert response.status_code == 204, response.text
        assert await _count(sessions, models.Sample) == 2

    async def test_a_refused_report_does_not_extend_the_wait(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        await client.post(REPORTS, json=build_report(example, clock()), headers=bearer(secret))
        clock.advance(seconds=9)
        await client.post(REPORTS, json=build_report(example, clock()), headers=bearer(secret))
        clock.advance(seconds=1)
        response = await client.post(
            REPORTS, json=build_report(example, clock()), headers=bearer(secret)
        )

        assert response.status_code == 204

    async def test_two_stations_report_side_by_side(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        async with sessions() as session:
            _, other_secret = await create_token(session, "Waldrand", now=clock())
            await session.commit()
        north = build_report(example, clock())
        forest = build_report(example, clock(), station_id=new_station_id(), name="Waldrand")
        first = await client.post(REPORTS, json=north, headers=bearer(secret))
        second = await client.post(REPORTS, json=forest, headers=bearer(other_secret))

        assert (first.status_code, second.status_code) == (204, 204)
        assert await _count(sessions, models.Station) == 2


@pytest.mark.integration
class TestClientsThatHoldTheServer:
    """What a client may hold of the server before it is known (review P1)."""

    @staticmethod
    def _stalled_body(
        sent: asyncio.Event, release: asyncio.Event | None = None
    ) -> AsyncIterator[bytes]:
        async def chunks() -> AsyncIterator[bytes]:
            yield b'{"id": "'
            sent.set()
            await (release or asyncio.Event()).wait()  # the rest never comes until released
            yield b""

        return chunks()

    async def test_a_client_without_a_known_token_is_answered_before_its_body_is_read(
        self, client: httpx.AsyncClient, contract: Contract
    ) -> None:
        sent = asyncio.Event()
        headers = {**bearer("sft_" + "x" * 43), "Content-Length": str(MAX_REPORT_BYTES)}

        response = await asyncio.wait_for(
            client.post(REPORTS, content=self._stalled_body(sent), headers=headers), 5
        )

        assert response.status_code == 401
        assert not sent.is_set()
        contract.assert_conforms(response)

    async def test_a_body_that_does_not_arrive_in_time_is_refused(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        contract: Contract,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(reports_route, "READ_TIMEOUT_S", 0.2)
        sent = asyncio.Event()

        response = await asyncio.wait_for(
            client.post(REPORTS, content=self._stalled_body(sent), headers=bearer(secret)), 5
        )

        assert sent.is_set()
        assert response.status_code == 408
        assert response.json()["code"] == "request_timeout"
        contract.assert_conforms(response)
        assert await _count(sessions, models.Station) == 0

        clock.advance(seconds=11)
        again = await client.post(
            REPORTS, json=build_report(example, clock()), headers=bearer(secret)
        )
        assert again.status_code == 204, "a timed-out upload frees its token"

    async def test_a_body_that_trickles_is_refused_when_its_time_is_up(
        self, client: httpx.AsyncClient, secret: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The time is for the whole body: a byte now and then does not extend it."""
        monkeypatch.setattr(reports_route, "READ_TIMEOUT_S", 0.2)

        async def trickle() -> AsyncIterator[bytes]:
            while True:
                yield b" "
                await asyncio.sleep(0.05)

        response = await asyncio.wait_for(
            client.post(REPORTS, content=trickle(), headers=bearer(secret)), 5
        )

        assert response.status_code == 408

    async def test_a_token_that_reported_just_now_is_refused_before_its_body(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        """The rate limit costs the server no body (review of 2026-12-06, B1)."""
        await client.post(REPORTS, json=build_report(example, clock()), headers=bearer(secret))
        clock.advance(seconds=4)
        sent = asyncio.Event()

        response = await asyncio.wait_for(
            client.post(REPORTS, content=self._stalled_body(sent), headers=bearer(secret)), 5
        )

        assert response.status_code == 429
        assert response.headers["retry-after"] == "6"
        assert not sent.is_set()

    async def test_one_token_sends_one_report_at_a_time(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        contract: Contract,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One token cannot hold every connection with slow uploads (review B1).

        The five-second read timeout is an upper bound for a loaded runner;
        the test releases the stalled body via an event once the concurrent
        checks finish.
        """
        monkeypatch.setattr(reports_route, "READ_TIMEOUT_S", 5.0)
        async with sessions() as session:
            _, other_secret = await create_token(session, "Waldrand", now=clock())
            await session.commit()
        sent = asyncio.Event()
        release = asyncio.Event()
        slow = asyncio.create_task(
            client.post(REPORTS, content=self._stalled_body(sent, release), headers=bearer(secret))
        )
        await asyncio.wait_for(sent.wait(), 5)
        # Past the ten seconds of the rate limit, the upload still running.
        clock.advance(seconds=11)

        second = await client.post(
            REPORTS, json=build_report(example, clock()), headers=bearer(secret)
        )
        forest = build_report(example, clock(), station_id=new_station_id(), name="Waldrand")
        other = await client.post(REPORTS, json=forest, headers=bearer(other_secret))
        release.set()
        first = await asyncio.wait_for(slow, 5)
        again = await client.post(
            REPORTS, json=build_report(example, clock()), headers=bearer(secret)
        )

        assert second.status_code == 429
        assert second.json()["detail"] == "This token is sending a report already."
        assert second.headers["retry-after"] == "5"
        contract.assert_conforms(second)
        assert other.status_code == 204, "another token is not held up"
        assert first.status_code == 422
        assert again.status_code == 204, "the token is free once its upload ended"

    async def test_a_refused_body_counts_against_the_ten_seconds(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        """Refused bodies back to back would cost the event loop what taken ones may not."""
        refused = await _post_raw(client, secret, b"{}")
        clock.advance(seconds=4)
        too_soon = await client.post(
            REPORTS, json=build_report(example, clock()), headers=bearer(secret)
        )
        clock.advance(seconds=6)
        taken = await client.post(
            REPORTS, json=build_report(example, clock()), headers=bearer(secret)
        )

        assert refused.status_code == 422
        assert too_soon.status_code == 429
        assert too_soon.headers["retry-after"] == "6"
        contract.assert_conforms(too_soon)
        assert taken.status_code == 204, taken.text

    @pytest.mark.parametrize("minutes", [-5, 5], ids=["back", "forward"])
    async def test_a_wall_clock_stepped_does_not_shorten_the_ten_seconds(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        minutes: int,
    ) -> None:
        """The seconds between bodies run on the monotonic clock (review of B1, L1)."""
        refused = await _post_raw(client, secret, b"{}")
        clock.step(minutes=minutes)
        too_soon = await client.post(
            REPORTS, json=build_report(example, clock()), headers=bearer(secret)
        )
        clock.advance(seconds=10)
        taken = await client.post(
            REPORTS, json=build_report(example, clock()), headers=bearer(secret)
        )

        assert refused.status_code == 422
        assert too_soon.status_code == 429
        assert too_soon.headers["retry-after"] == "10"
        assert taken.status_code == 204, taken.text

    @pytest.mark.parametrize("status", ["401", "413", "422", "429"])
    async def test_every_refusal_closes_the_connection(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        status: str,
    ) -> None:
        """A refused client keeps nothing it could go on feeding (review B1, S1)."""
        headers = bearer(secret)
        content: bytes | None = None
        body: dict[str, Any] | None = build_report(example, clock())
        if status == "401":
            headers = bearer("sft_" + "x" * 43)
        elif status == "413":
            headers = {**headers, "Content-Length": str(MAX_REPORT_BYTES + 1)}
            body, content = None, b"{}"
        elif status == "422":
            body, content = None, b"[]"
        else:
            await client.post(REPORTS, json=build_report(example, clock()), headers=headers)

        response = await client.post(REPORTS, json=body, content=content, headers=headers)

        assert str(response.status_code) == status
        assert response.headers["connection"] == "close"

    async def test_a_database_that_cannot_be_used_closes_the_connection_too(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        contract: Contract,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The token's lookup comes before the body, so its 503 is a refusal like the others."""

        async def locked(*_: Any) -> None:
            raise OperationalError("SELECT", {}, Exception("database is locked"))

        monkeypatch.setattr(reports_route, "find_token", locked)

        response = await client.post(
            REPORTS, json=build_report(example, clock()), headers=bearer(secret)
        )

        assert response.status_code == 503
        assert response.json()["code"] == "database_unavailable"
        assert response.headers["connection"] == "close"
        contract.assert_conforms(response)


def _post_raw(client: httpx.AsyncClient, secret: str, body: str | bytes) -> Any:
    headers = {**bearer(secret), "content-type": "application/json"}
    return client.post(REPORTS, content=body, headers=headers)


@pytest.mark.integration
class TestWhatOneTokenMaySend:
    """A station token lives on a device in the field; what it sends is bounded (review P2-P4)."""

    async def test_an_integer_given_as_text_must_fit_64_bits_as_well(
        self, client: httpx.AsyncClient, clock: FakeClock, secret: str, example: dict[str, Any]
    ) -> None:
        """Validation turns the text into an integer; only the server's own check refuses it."""
        report = build_report(example, clock(), dropped_count="99999999999999999999")

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 422, response.text
        assert response.json()["detail"] == "Integers must fit 64 bits."

    @pytest.mark.parametrize(
        ("where", "value"),
        [
            ("segment", "0001-01-01T00:00:00+05:00"),
            ("segment", "9999-12-31T23:59:59-05:00"),
            ("status_time", "1969-12-31T23:59:59Z"),
            ("status_time", "2200-01-01T00:00:00Z"),
        ],
    )
    async def test_a_time_outside_1970_to_2200_is_refused(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        contract: Contract,
        where: str,
        value: str,
    ) -> None:
        """Year 1 with an offset leaves the calendar when moved to UTC, in every later pass."""
        report = build_report(example, clock())
        if where == "segment":
            report["microphones"][0]["recording"]["last_segment_at"] = value
        else:
            report["status"]["time"] = value

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 422, response.text
        assert response.json()["detail"] == "Times must lie between 1970 and 2200."
        contract.assert_conforms(response)
        assert await _count(sessions, models.Station) == 0

    async def test_a_station_whose_clock_was_never_set_is_taken(
        self, client: httpx.AsyncClient, clock: FakeClock, secret: str, example: dict[str, Any]
    ) -> None:
        report = build_report(example, clock())
        report["sent_at"] = report["status"]["time"] = "1970-01-01T00:00:42Z"

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204, response.text

    async def test_a_body_nested_too_deeply_is_refused_not_a_500(
        self, client: httpx.AsyncClient, secret: str
    ) -> None:
        """On a large stack the parser took this; GitHub's runner did (2026-12-06)."""
        response = await _post_raw(client, secret, "[" * 100_000 + "]" * 100_000)

        assert response.status_code == 422
        assert response.json()["detail"] == reports_route.NESTED_TOO_DEEPLY

    @pytest.mark.parametrize("field", ["hardware", "notes"], ids=["known", "unknown"])
    @pytest.mark.parametrize(("levels", "status"), [(60, 204), (61, 422), (1000, 422)])
    async def test_a_report_is_nested_64_levels_at_most(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        levels: int,
        status: int,
        field: str,
    ) -> None:
        """SQLite stops at 1000 levels; a field the models drop is kept all the same."""
        report = build_report(example, clock())
        nested: dict[str, Any] = {}
        for _ in range(levels):
            nested = {"n": nested}
        # The report, its list of microphones, the microphone, the field: four levels.
        report["microphones"][0][field] = nested

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == status, response.text
        if status == 422:
            assert response.json()["detail"] == reports_route.NESTED_TOO_DEEPLY
            assert await _count(sessions, models.Station) == 0

    async def test_brackets_inside_strings_are_no_nesting(
        self, client: httpx.AsyncClient, clock: FakeClock, secret: str, example: dict[str, Any]
    ) -> None:
        """Only structure counts: a name may hold brackets, quotes and backslashes."""
        name = "[" * 100 + '"' + "{" * 100 + "\\" + "[" * 100
        report = build_report(example, clock(), name=name)

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204, response.text

    async def test_a_body_nested_too_deeply_never_reaches_the_parser(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        secret: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The refusal does not depend on where the parser's stack ends."""
        parsed: list[bytes] = []
        real = reports_route.load_json

        def load_json(body: bytes) -> Any:
            parsed.append(body)
            return real(body)

        monkeypatch.setattr(reports_route, "load_json", load_json)

        deep = await _post_raw(client, secret, '{"a": ' + "[" * 65 + "]" * 65 + "}")
        clock.advance(seconds=10)
        shallow = await _post_raw(client, secret, '{"a": ' + "[" * 63 + "]" * 63 + "}")

        assert deep.json()["detail"] == reports_route.NESTED_TOO_DEEPLY
        assert shallow.json()["detail"] == "The report is invalid."
        assert len(parsed) == 1, "only the shallow body was parsed"

    async def test_a_report_with_more_microphones_than_are_judged_is_taken(
        self, client: httpx.AsyncClient, clock: FakeClock, secret: str, example: dict[str, Any]
    ) -> None:
        """A station lists every microphone it has seen; refusing it would silence it (S2)."""
        count = JUDGED_MICROPHONES + 8
        report = build_report(example, clock())
        first = report["microphones"][0]
        microphones = []
        for number in range(count):
            microphone = copy.deepcopy(first)
            microphone["id"] = new_station_id()
            microphone["hardware_id"] = f"usb-{number}"
            microphones.append(microphone)
        report["microphones"] = microphones

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204, response.text

    async def test_the_timeline_keeps_only_midnights_near_the_servers_clock(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        """3500 starts fit 256 KB; every report would add as many rows, kept forever."""
        report = build_report(example, clock())
        midnight = clock().replace(hour=0, minute=0, second=0, microsecond=0)
        starts = [midnight - timedelta(minutes=10 * step) for step in range(3500)]
        tomorrow = midnight + timedelta(days=1)
        starts += [tomorrow, midnight + timedelta(days=5), midnight - timedelta(days=40), midnight]
        report["detection_timeline"]["timezone"] = "UTC"
        report["detection_timeline"]["items"] = [
            {"start": iso(start), "detection_count": 1, "species_count": 1} for start in starts
        ]

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204, response.text
        async with sessions() as session:
            days = (await session.execute(select(models.DailyCount.day_start))).scalars().all()
        # The midnights from nine days back to tomorrow, each once.
        assert len(days) == (TIMELINE_BEFORE + TIMELINE_AFTER).days == 10
        assert all(day.time() == datetime.min.time() for day in days)
        assert min(days) >= clock() - TIMELINE_BEFORE
        assert max(days) == tomorrow

    async def test_a_timeline_in_a_zone_the_server_cannot_load_keeps_utc_midnights(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        report = build_report(example, clock())
        midnight = clock().replace(hour=0, minute=0, second=0, microsecond=0)
        report["detection_timeline"]["timezone"] = "x" * 300
        report["detection_timeline"]["items"] = [
            {"start": iso(midnight), "detection_count": 1, "species_count": 1},
            {"start": "2027-01-01T00:00:00+05:00", "detection_count": 1, "species_count": 1},
        ]

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204, response.text
        assert await _count(sessions, models.DailyCount) == 1


def _alert_item(
    *,
    code: str = "storage.critical",
    params: Mapping[str, Any] | None = None,
    alert_id: str | None = None,
    severity: str = "critical",
    subject: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "id": alert_id or str(uuid.uuid4()),
        "code": code,
        "severity": severity,
        "state": "active",
        "subject": subject,
        "params": {} if params is None else dict(params),
        "raised_at": "2027-01-01T06:25:00Z",
        "acknowledged_at": None,
        "acknowledged_by": None,
        "resolved_at": None,
    }


def _params_of_exact_bytes(target_bytes: int) -> dict[str, Any]:
    """Build scalar params with <=16 keys, <=64-char keys, <=256-char strings of exact byte size."""
    params: dict[str, Any] = {f"k{i}": "a" * 220 for i in range(8)}
    base = len(json.dumps(params, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    # Adding ,"k8":"<pad>" adds 8 + len(pad) bytes.
    pad = target_bytes - base - 8
    assert 0 <= pad <= 256
    params["k8"] = "a" * pad
    encoded = json.dumps(params, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(encoded) == target_bytes
    return params


@pytest.mark.integration
class TestAlertIntakeBounds:
    """Station-supplied alerts are bounded at intake; offending items are dropped (F4 / A-4)."""

    async def test_an_hour_of_oversized_alerts_stores_nothing_of_them_and_keeps_the_rest(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        """Turned-around F4 scenario: 60 min of oversized alerts stores 0 of them, keeps reports."""
        valid_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, "valid-storage-critical"))
        station_id = uuid.UUID(example["station"]["id"])

        with capture_logs() as logs:
            for minute in range(60):
                if minute:
                    clock.advance(minutes=1)
                oversized = _alert_item(
                    code="a." + "b" * 60_000,
                    params={"blob": "x" * 150_000},
                )
                alerts = [oversized]
                if minute == 0:
                    alerts.insert(
                        0,
                        _alert_item(
                            code="storage.critical",
                            params={"used_percent": 95.0},
                            alert_id=valid_id,
                        ),
                    )
                report = build_report(example, clock(), alerts=alerts)
                response = await client.post(REPORTS, json=report, headers=bearer(secret))
                assert response.status_code == 204, response.text
                await watch.run_once()

            # After a full hour since the first drop, another oversized item logs once more.
            clock.advance(minutes=1)
            report = build_report(
                example,
                clock(),
                alerts=[_alert_item(code="a." + "b" * 60_000, params={"blob": "x" * 150_000})],
            )
            response = await client.post(REPORTS, json=report, headers=bearer(secret))
            assert response.status_code == 204, response.text
            await watch.run_once()

        station = await _station(sessions)
        assert station.report is not None
        assert station.report["alerts"] == []
        assert await _count(sessions, models.Sample) == 61
        assert await _count(sessions, models.DailyCount) == len(
            example["detection_timeline"]["items"]
        )
        async with sessions() as session:
            stored_alerts = (await session.execute(select(models.Alert))).scalars().all()
        assert [alert.code for alert in stored_alerts] == ["storage.critical"]
        assert app.state.alert_drops.count(station_id) == 61
        drop_logs = [entry for entry in logs if entry["event"] == "fleet.station_alerts_dropped"]
        assert len(drop_logs) == 2

    @pytest.mark.parametrize(
        ("code", "kept"),
        [
            ("a." + "b" * 61, True),  # 63 chars: below bound
            ("a." + "b" * 62, True),  # 64 chars: at bound
            ("a." + "b" * 63, False),  # 65 chars: above bound
        ],
        ids=["len_63", "len_64", "len_65"],
    )
    async def test_alert_code_length_bound(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        code: str,
        kept: bool,
    ) -> None:
        item = _alert_item(code=code)
        report = build_report(example, clock(), alerts=[item])

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204, response.text
        station = await _station(sessions)
        assert station.report is not None
        assert len(station.report["alerts"]) == (1 if kept else 0)
        assert app.state.alert_drops.count(station.id) == (0 if kept else 1)

    @pytest.mark.parametrize(
        ("code", "kept"),
        [
            ("storage.critical", True),
            ("a.b", True),
            ("a1_b.c2_d.e3", True),
            ("", False),
            ("nodot", False),
            ("Storage.critical", False),
            ("storage.critical-now", False),
            ("storage..critical", False),
            (".storage.critical", False),
            ("storage.critical.", False),
            ("storage.critical\n", False),
            ("storage critical.x", False),
            ("1storage.critical", False),
        ],
    )
    async def test_alert_code_pattern_bound(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        code: str,
        kept: bool,
    ) -> None:
        report = build_report(example, clock(), alerts=[_alert_item(code=code)])

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204, response.text
        station = await _station(sessions)
        assert station.report is not None
        assert len(station.report["alerts"]) == (1 if kept else 0)
        assert app.state.alert_drops.count(station.id) == (0 if kept else 1)

    @pytest.mark.parametrize(
        ("key_count", "kept"),
        [(15, True), (16, True), (17, False)],
        ids=["keys_15", "keys_16", "keys_17"],
    )
    async def test_alert_params_key_count_bound(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        key_count: int,
        kept: bool,
    ) -> None:
        params = {f"k{i}": i for i in range(key_count)}
        report = build_report(example, clock(), alerts=[_alert_item(params=params)])

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204, response.text
        station = await _station(sessions)
        assert station.report is not None
        assert len(station.report["alerts"]) == (1 if kept else 0)
        assert app.state.alert_drops.count(station.id) == (0 if kept else 1)

    @pytest.mark.parametrize(
        ("key_len", "kept"),
        [(63, True), (64, True), (65, False)],
        ids=["key_len_63", "key_len_64", "key_len_65"],
    )
    async def test_alert_params_key_length_bound(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        key_len: int,
        kept: bool,
    ) -> None:
        params: dict[str, Any] = {"k" * key_len: 1}
        report = build_report(example, clock(), alerts=[_alert_item(params=params)])

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204, response.text
        station = await _station(sessions)
        assert station.report is not None
        assert len(station.report["alerts"]) == (1 if kept else 0)
        assert app.state.alert_drops.count(station.id) == (0 if kept else 1)

    @pytest.mark.parametrize(
        ("value", "kept"),
        [
            ("s" * 255, True),  # 255 chars: below bound
            ("s" * 256, True),  # 256 chars: at bound
            ("s" * 257, False),  # 257 chars: above bound
            (42, True),
            (3.14, True),
            (True, True),
            (False, True),
            (None, True),
            ([], False),
            ([1, 2], False),
            ({}, False),
            ({"nested": 1}, False),
        ],
        ids=[
            "str_255",
            "str_256",
            "str_257",
            "int",
            "float",
            "true",
            "false",
            "null",
            "empty_list",
            "list",
            "empty_dict",
            "dict",
        ],
    )
    async def test_alert_params_value_type_and_string_length_bound(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        value: Any,
        kept: bool,
    ) -> None:
        report = build_report(example, clock(), alerts=[_alert_item(params={"v": value})])

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204, response.text
        station = await _station(sessions)
        assert station.report is not None
        assert len(station.report["alerts"]) == (1 if kept else 0)
        assert app.state.alert_drops.count(station.id) == (0 if kept else 1)

    @pytest.mark.parametrize(
        ("size_bytes", "kept"),
        [(2047, True), (2048, True), (2049, False)],
        ids=["bytes_2047", "bytes_2048", "bytes_2049"],
    )
    async def test_alert_params_serialised_size_bound(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        size_bytes: int,
        kept: bool,
    ) -> None:
        params = _params_of_exact_bytes(size_bytes)
        report = build_report(example, clock(), alerts=[_alert_item(params=params)])

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204, response.text
        station = await _station(sessions)
        assert station.report is not None
        assert len(station.report["alerts"]) == (1 if kept else 0)
        assert app.state.alert_drops.count(station.id) == (0 if kept else 1)

    async def test_drop_counts_and_hourly_logs_are_per_station(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        async with sessions() as session:
            _, other_secret = await create_token(session, "Waldrand", now=clock())
            await session.commit()
        other_id = new_station_id()
        bad = _alert_item(code="BAD")

        with capture_logs() as logs:
            r1 = await client.post(
                REPORTS, json=build_report(example, clock(), alerts=[bad]), headers=bearer(secret)
            )
            r2 = await client.post(
                REPORTS,
                json=build_report(
                    example, clock(), station_id=other_id, name="Waldrand", alerts=[bad, bad]
                ),
                headers=bearer(other_secret),
            )
            clock.advance(minutes=1)
            r3 = await client.post(
                REPORTS, json=build_report(example, clock(), alerts=[bad]), headers=bearer(secret)
            )

        assert (r1.status_code, r2.status_code, r3.status_code) == (204, 204, 204)
        assert app.state.alert_drops.count(uuid.UUID(example["station"]["id"])) == 2
        assert app.state.alert_drops.count(uuid.UUID(other_id)) == 2
        drop_logs = [entry for entry in logs if entry["event"] == "fleet.station_alerts_dropped"]
        assert len(drop_logs) == 2
        assert {entry["station_id"] for entry in drop_logs} == {example["station"]["id"], other_id}

    async def test_lone_utf16_surrogate_in_alert_drops_only_that_item_and_accepts_report(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        """Review Finding 2: lone UTF-16 surrogates drop only the offending alert item, not 500."""
        valid_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, "valid-beside-surrogate"))
        report = build_report(
            example,
            clock(),
            alerts=[
                _alert_item(
                    code="storage.critical",
                    params={"used_percent": 95.0},
                    alert_id=valid_id,
                ),
                _alert_item(code="sensor.bad_value", params={"msg": "SURROGATE_TOKEN"}),
                _alert_item(code="sensor.bad_key", params={"SURROGATE_TOKEN": "ok"}),
                _alert_item(
                    code="sensor.bad_subject",
                    subject={"type": "sensor", "id": "SURROGATE_TOKEN"},
                ),
            ],
        )
        raw_body = json.dumps(report).replace("SURROGATE_TOKEN", r"\ud800")

        response = await client.post(
            REPORTS,
            content=raw_body.encode("utf-8"),
            headers={**bearer(secret), "Content-Type": "application/json"},
        )

        assert response.status_code == 204, response.text
        await watch.run_once()
        station = await _station(sessions)
        assert station.report is not None
        assert [item["id"] for item in station.report["alerts"]] == [valid_id]
        assert app.state.alert_drops.count(station.id) == 3
        async with sessions() as session:
            stored_alerts = (await session.execute(select(models.Alert))).scalars().all()
        assert [alert.code for alert in stored_alerts] == ["storage.critical"]

    @pytest.mark.parametrize(
        ("subject", "kept"),
        [
            ({"type": "m" * 63, "id": "i" * 127}, True),
            ({"type": "m" * 64, "id": "i" * 128}, True),
            ({"type": "m" * 65, "id": "ok"}, False),
            ({"type": "ok", "id": "i" * 129}, False),
        ],
        ids=["below", "at", "type_over", "id_over"],
    )
    async def test_alert_subject_length_bound(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
        subject: dict[str, str],
        kept: bool,
    ) -> None:
        """Review Finding 4: subject.type and subject.id bounds enforced at intake."""
        report = build_report(example, clock(), alerts=[_alert_item(subject=subject)])

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204, response.text
        station = await _station(sessions)
        assert station.report is not None
        assert len(station.report["alerts"]) == (1 if kept else 0)
        assert app.state.alert_drops.count(station.id) == (0 if kept else 1)

    async def test_multibyte_utf8_params_stored_size_matches_2048_byte_bound_in_sqlite(
        self,
        app: FastAPI,
        settings: FleetServerSettings,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        watch: Watch,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        """Review Finding 4: stored SQLite JSON for multi-byte UTF-8 params never exceeds 2 KiB."""
        at_limit_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, "emoji-at-limit"))
        at_limit = {"k0": "\U0001f426" * 169 + "a" * 11}
        over_limit = {"k0": "\U0001f426" * 170}
        report = build_report(
            example,
            clock(),
            alerts=[
                _alert_item(code="sensor.emoji_ok", params=at_limit, alert_id=at_limit_id),
                _alert_item(code="sensor.emoji_over", params=over_limit),
            ],
        )

        response = await client.post(REPORTS, json=report, headers=bearer(secret))

        assert response.status_code == 204, response.text
        await watch.run_once()
        station = await _station(sessions)
        assert station.report is not None
        assert [item["id"] for item in station.report["alerts"]] == [at_limit_id]
        assert app.state.alert_drops.count(station.id) == 1
        conn = sqlite3.connect(settings.DB_PATH)
        try:
            [(raw_params,)] = conn.execute("SELECT params FROM alerts").fetchall()
        finally:
            conn.close()
        assert len(raw_params.encode("utf-8")) <= 2048


@pytest.mark.integration
class TestStructuredReportLogging:
    """F4: every accepted or refused report logs station id, status and bytes, never an address."""

    async def test_accepted_report_logs_station_id_status_and_bytes_without_address(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        report = build_report(example, clock())
        payload = json.dumps(report).encode()
        headers = {
            **bearer(secret),
            "Content-Type": "application/json",
            "X-Forwarded-For": "203.0.113.42",
        }
        with capture_logs() as logs:
            response = await client.post(REPORTS, content=payload, headers=headers)

        assert response.status_code == 204
        accepted = [entry for entry in logs if entry.get("event") == "fleet.report_accepted"]
        assert len(accepted) == 1
        entry = accepted[0]
        assert entry["log_level"] == "info"
        assert str(entry["station_id"]) == report["station"]["id"]
        assert entry["status"] == 204
        assert entry["bytes"] == len(payload)
        assert "203.0.113.42" not in str(entry)
        assert "127.0.0.1" not in str(entry)
        assert secret not in str(entry)

    async def test_refused_reports_log_status_bytes_and_known_station_id_without_address(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        secret: str,
        example: dict[str, Any],
    ) -> None:
        # 1) Unknown token -> 401 before body, station_id=None, bytes=0.
        bad_token = "sft_" + "z" * 43
        with capture_logs() as logs:
            r401 = await client.post(
                REPORTS,
                json=build_report(example, clock()),
                headers={**bearer(bad_token), "X-Forwarded-For": "203.0.113.42"},
            )
        assert r401.status_code == 401
        refused_401 = [entry for entry in logs if entry.get("event") == "fleet.report_refused"]
        assert len(refused_401) == 1
        assert refused_401[0]["log_level"] == "info"
        assert refused_401[0]["station_id"] is None
        assert refused_401[0]["status"] == 401
        assert refused_401[0]["bytes"] == 0
        assert "203.0.113.42" not in str(refused_401[0])
        assert bad_token not in str(refused_401[0])

        # 2) Bind token with a valid report, then trigger 429 and 422.
        first = build_report(example, clock())
        assert (await client.post(REPORTS, json=first, headers=bearer(secret))).status_code == 204

        with capture_logs() as logs:
            r429 = await client.post(
                REPORTS,
                json=build_report(example, clock()),
                headers={**bearer(secret), "X-Forwarded-For": "203.0.113.42"},
            )
        assert r429.status_code == 429
        refused_429 = [entry for entry in logs if entry.get("event") == "fleet.report_refused"]
        assert len(refused_429) == 1
        assert str(refused_429[0]["station_id"]) == first["station"]["id"]
        assert refused_429[0]["status"] == 429
        assert refused_429[0]["bytes"] == 0
        assert "203.0.113.42" not in str(refused_429[0])

        clock.advance(seconds=15)
        bad_body = b'{"not": "a report"}'
        with capture_logs() as logs:
            r422 = await client.post(
                REPORTS,
                content=bad_body,
                headers={
                    **bearer(secret),
                    "Content-Type": "application/json",
                    "X-Forwarded-For": "203.0.113.42",
                },
            )
        assert r422.status_code == 422
        refused_422 = [entry for entry in logs if entry.get("event") == "fleet.report_refused"]
        assert len(refused_422) == 1
        assert str(refused_422[0]["station_id"]) == first["station"]["id"]
        assert refused_422[0]["status"] == 422
        assert refused_422[0]["bytes"] == len(bad_body)
        assert "203.0.113.42" not in str(refused_422[0])
