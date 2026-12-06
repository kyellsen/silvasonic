"""``POST /reports``: a station with a token can deliver a report, nobody else can."""

import json
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from silvasonic.fleet import models
from silvasonic.fleet.reports import MAX_REPORT_BYTES
from silvasonic.fleet.settings import FleetServerSettings
from silvasonic.fleet.tokens import create_token, revoke_token
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._support import PREFIX, Contract, FakeClock, bearer, build_report, new_station_id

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
        report = build_report(example, clock())
        await client.post(REPORTS, json=report, headers=bearer(secret))
        first = await _station(sessions)
        clock.advance(seconds=1)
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
