"""Station registration, lifecycle transitions, token rules and concurrency (ADR-0057 §2.7)."""

import asyncio
import uuid
from typing import Any

import httpx
import pytest
from silvasonic.fleet import models
from silvasonic.fleet.__main__ import build_parser, run_token_command
from silvasonic.fleet.routes import reports as reports_route
from silvasonic.fleet.routes import stations as stations_route
from silvasonic.fleet.settings import FleetServerSettings
from silvasonic.fleet.tokens import hash_secret, new_secret, prefix_of
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._support import (
    PREFIX,
    Contract,
    FakeClock,
    Fleet,
    bearer,
    build_report,
    iso,
    new_station_id,
)

STATIONS = PREFIX + "/stations"
REPORTS = PREFIX + "/reports"
TOKENS = PREFIX + "/station-tokens"

type Sessions = async_sessionmaker[AsyncSession]


async def _register(
    client: httpx.AsyncClient,
    station_id: str,
    name: str,
    group: str = "default",
) -> httpx.Response:
    return await client.put(f"{STATIONS}/{station_id}", json={"name": name, "group": group})


async def _mint_token(client: httpx.AsyncClient, name: str, station_id: str) -> dict[str, Any]:
    response = await client.post(TOKENS, json={"name": name, "station_id": station_id})
    assert response.status_code == 201, response.text
    result: dict[str, Any] = response.json()
    return result


@pytest.mark.integration
class TestStationRegistration:
    """R1: ``PUT /stations/{station_id}`` answers 201, 200 and every 409 case."""

    async def test_new_station_returns_201_prepared_and_pending(
        self, client: httpx.AsyncClient, clock: FakeClock, contract: Contract
    ) -> None:
        station_id = new_station_id()

        response = await _register(client, station_id, "Meadow North", group="north-ridge")

        assert response.status_code == 201, response.text
        contract.assert_conforms(response)
        body = response.json()
        assert body["id"] == station_id
        assert body["name"] == "Meadow North"
        assert body["registered_name"] == "Meadow North"
        assert body["group"] == "north-ridge"
        assert body["lifecycle"] == "prepared"
        assert body["prepared_at"] == iso(clock())
        assert body["state"] == "pending"
        assert body["first_report_at"] is None
        assert body["last_report_at"] is None
        assert body["silent_since"] is None
        assert body["clock_offset_s"] is None
        assert body["report"] is None
        assert body["alerts"] == {"critical_count": 0, "warning_count": 0}

    async def test_same_content_again_returns_200_idempotently(
        self, client: httpx.AsyncClient, clock: FakeClock, contract: Contract
    ) -> None:
        station_id = new_station_id()
        first = await _register(client, station_id, "Meadow North", group="north-ridge")
        assert first.status_code == 201
        clock.advance(minutes=2)

        again = await _register(client, station_id, "Meadow North", group="north-ridge")

        assert again.status_code == 200, again.text
        contract.assert_conforms(again)
        assert again.json() == first.json()

    async def test_same_content_again_on_unreported_delivered_station_returns_200(
        self, client: httpx.AsyncClient, contract: Contract
    ) -> None:
        """Idempotent PUT on an unreported delivered station returns 200 and keeps delivered."""
        station_id = new_station_id()
        assert (
            await _register(client, station_id, "Delivered Pending", group="north")
        ).status_code == 201
        delivered = await client.patch(f"{STATIONS}/{station_id}", json={"lifecycle": "delivered"})
        assert delivered.status_code == 200

        again = await _register(client, station_id, "Delivered Pending", group="north")
        assert again.status_code == 200, again.text
        contract.assert_conforms(again)
        assert again.json()["lifecycle"] == "delivered"

        other_name = await _register(client, station_id, "Different Name", group="north")
        assert other_name.status_code == 409
        contract.assert_conforms(other_name)

    async def test_identifier_that_has_reported_returns_409(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        # Both a reporting station created by a report...
        reporting = await fleet.add("Field One")
        refused_reporting = await _register(client, reporting.id, "Field One")
        assert refused_reporting.status_code == 409
        contract.assert_conforms(refused_reporting)

        # ...and a prepared station that has already sent a bench report.
        bench_id = new_station_id()
        assert (await _register(client, bench_id, "Bench One")).status_code == 201
        token = await _mint_token(client, "Bench One", bench_id)
        report = build_report(example, clock(), station_id=bench_id, name="Bench One")
        assert (
            await client.post(REPORTS, json=report, headers=bearer(token["token"]))
        ).status_code == 204

        refused_bench = await _register(client, bench_id, "Bench One")
        assert refused_bench.status_code == 409
        contract.assert_conforms(refused_bench)

    async def test_prepared_identifier_with_different_name_or_group_returns_409(
        self, client: httpx.AsyncClient, contract: Contract
    ) -> None:
        station_id = new_station_id()
        assert (await _register(client, station_id, "Bench One", group="north")).status_code == 201

        other_name = await _register(client, station_id, "Bench Two", group="north")
        assert other_name.status_code == 409
        contract.assert_conforms(other_name)

        other_group = await _register(client, station_id, "Bench One", group="south")
        assert other_group.status_code == 409
        contract.assert_conforms(other_group)

    async def test_name_registered_by_another_station_returns_409(
        self, client: httpx.AsyncClient, contract: Contract
    ) -> None:
        first_id = new_station_id()
        assert (await _register(client, first_id, "Ridge Alpha")).status_code == 201

        exact = await _register(client, new_station_id(), "Ridge Alpha")
        assert exact.status_code == 409
        contract.assert_conforms(exact)

        case_diff = await _register(client, new_station_id(), "ridge alpha")
        assert case_diff.status_code == 409
        contract.assert_conforms(case_diff)

    async def test_name_last_reported_by_another_station_returns_409(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        # Unregistered station reporting a name:
        await fleet.add("Forest East")
        refused_unreg = await _register(client, new_station_id(), "Forest East")
        assert refused_unreg.status_code == 409
        contract.assert_conforms(refused_unreg)

        # Registered station whose reported name differs from its registered name:
        bench_id = new_station_id()
        assert (await _register(client, bench_id, "Label West")).status_code == 201
        token = await _mint_token(client, "Label West", bench_id)
        report = build_report(example, clock(), station_id=bench_id, name="Reported West")
        assert (
            await client.post(REPORTS, json=report, headers=bearer(token["token"]))
        ).status_code == 204

        assert (await _register(client, new_station_id(), "Label West")).status_code == 409
        assert (await _register(client, new_station_id(), "Reported West")).status_code == 409

    async def test_retired_identifier_and_its_name_return_409_until_deleted(
        self, client: httpx.AsyncClient, contract: Contract
    ) -> None:
        station_id = new_station_id()
        assert (await _register(client, station_id, "Retired Box")).status_code == 201
        retired = await client.patch(f"{STATIONS}/{station_id}", json={"lifecycle": "retired"})
        assert retired.status_code == 200

        refused_same_id = await _register(client, station_id, "Retired Box")
        assert refused_same_id.status_code == 409
        contract.assert_conforms(refused_same_id)

        refused_same_name = await _register(client, new_station_id(), "Retired Box")
        assert refused_same_name.status_code == 409
        contract.assert_conforms(refused_same_name)

        # Deleting the retired station frees its name.
        assert (await client.delete(f"{STATIONS}/{station_id}")).status_code == 204
        reused = await _register(client, new_station_id(), "Retired Box")
        assert reused.status_code == 201


@pytest.mark.integration
class TestStationLifecycle:
    """R2: lifecycle transitions, 5-minute deliver guard, atomic retire token revocation."""

    async def test_station_created_by_report_starts_as_reporting(
        self, client: httpx.AsyncClient, fleet: Fleet, contract: Contract
    ) -> None:
        station = await fleet.add("Direct Station")

        response = await client.get(f"{STATIONS}/{station.id}")

        assert response.status_code == 200
        contract.assert_conforms(response)
        body = response.json()
        assert body["lifecycle"] == "reporting"
        assert body["group"] is None
        assert body["prepared_at"] is None
        assert body["registered_name"] is None

    async def test_full_happy_path_prepared_bench_delivered_reporting_retired(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        example: dict[str, Any],
        sessions: Sessions,
        contract: Contract,
    ) -> None:
        station_id = new_station_id()
        assert (
            await _register(client, station_id, "Bench Box", group="batch-1")
        ).status_code == 201
        token = await _mint_token(client, "Bench Box", station_id)

        # Bench report keeps lifecycle = prepared and keeps registered_name.
        bench_report = build_report(
            example, clock(), station_id=station_id, name="Silvasonic Station"
        )
        assert (
            await client.post(REPORTS, json=bench_report, headers=bearer(token["token"]))
        ).status_code == 204
        after_bench = (await client.get(f"{STATIONS}/{station_id}")).json()
        assert after_bench["lifecycle"] == "prepared"
        assert after_bench["name"] == "Silvasonic Station"
        assert after_bench["registered_name"] == "Bench Box"
        assert after_bench["state"] == "ok"
        assert after_bench["first_report_at"] == iso(clock())

        # Deliver refused within five minutes of a report.
        clock.advance(minutes=4, seconds=59)
        too_early = await client.patch(f"{STATIONS}/{station_id}", json={"lifecycle": "delivered"})
        assert too_early.status_code == 409
        contract.assert_conforms(too_early)

        # Allowed at exactly five minutes.
        clock.advance(seconds=1)
        delivered = await client.patch(f"{STATIONS}/{station_id}", json={"lifecycle": "delivered"})
        assert delivered.status_code == 200, delivered.text
        contract.assert_conforms(delivered)
        assert delivered.json()["lifecycle"] == "delivered"

        # First report after delivered transitions to reporting.
        clock.advance(hours=2)
        field_report = build_report(example, clock(), station_id=station_id, name="Bench Box")
        assert (
            await client.post(REPORTS, json=field_report, headers=bearer(token["token"]))
        ).status_code == 204
        after_field = (await client.get(f"{STATIONS}/{station_id}")).json()
        assert after_field["lifecycle"] == "reporting"

        # Add a second token (e.g. rotation), then retire: both tokens are revoked atomically.
        second_token = await _mint_token(client, "Bench Box #2", station_id)
        retired = await client.patch(f"{STATIONS}/{station_id}", json={"lifecycle": "retired"})
        assert retired.status_code == 200, retired.text
        contract.assert_conforms(retired)
        assert retired.json()["lifecycle"] == "retired"

        async with sessions() as session:
            remaining = (
                (
                    await session.execute(
                        select(models.Token).where(models.Token.station_id == uuid.UUID(station_id))
                    )
                )
                .scalars()
                .all()
            )
        assert remaining == []

        clock.advance(minutes=1)
        for secret in (token["token"], second_token["token"]):
            refused = await client.post(
                REPORTS,
                json=build_report(example, clock(), station_id=station_id),
                headers=bearer(secret),
            )
            assert refused.status_code == 401

    async def test_retire_rolls_back_lifecycle_if_token_revocation_fails(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        example: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Review 3 finding 3: retire and token revocation share one transaction."""
        station = await fleet.add("Atomic Retire")

        async def fail_revoke(_session: AsyncSession, _station_id: uuid.UUID) -> int:
            raise RuntimeError("simulated token revocation failure")

        monkeypatch.setattr(stations_route, "revoke_station_tokens", fail_revoke)
        with pytest.raises(RuntimeError, match="simulated token revocation failure"):
            await client.patch(f"{STATIONS}/{station.id}", json={"lifecycle": "retired"})

        after = (await client.get(f"{STATIONS}/{station.id}")).json()
        assert after["lifecycle"] == "reporting"

        clock.advance(minutes=1)
        accepted = await client.post(
            REPORTS,
            json=build_report(example, clock(), station_id=station.id, name=station.name),
            headers=bearer(station.secret),
        )
        assert accepted.status_code == 204

    async def test_unreported_prepared_station_can_be_delivered_or_retired(
        self, client: httpx.AsyncClient, contract: Contract
    ) -> None:
        id_del = new_station_id()
        assert (await _register(client, id_del, "Unseen Deliver")).status_code == 201
        delivered = await client.patch(f"{STATIONS}/{id_del}", json={"lifecycle": "delivered"})
        assert delivered.status_code == 200
        contract.assert_conforms(delivered)
        assert delivered.json()["lifecycle"] == "delivered"
        assert delivered.json()["state"] == "pending"

        # delivered -> retired
        retired_from_del = await client.patch(f"{STATIONS}/{id_del}", json={"lifecycle": "retired"})
        assert retired_from_del.status_code == 200
        assert retired_from_del.json()["lifecycle"] == "retired"

        # prepared -> retired
        id_ret = new_station_id()
        assert (await _register(client, id_ret, "Unseen Retire")).status_code == 201
        retired_from_prep = await client.patch(
            f"{STATIONS}/{id_ret}", json={"lifecycle": "retired"}
        )
        assert retired_from_prep.status_code == 200
        assert retired_from_prep.json()["lifecycle"] == "retired"

    async def test_disallowed_lifecycle_transitions_are_refused(
        self, client: httpx.AsyncClient, fleet: Fleet, contract: Contract
    ) -> None:
        # delivered -> delivered refused (409)
        id_del = new_station_id()
        assert (await _register(client, id_del, "Already Delivered")).status_code == 201
        assert (
            await client.patch(f"{STATIONS}/{id_del}", json={"lifecycle": "delivered"})
        ).status_code == 200
        again_del = await client.patch(f"{STATIONS}/{id_del}", json={"lifecycle": "delivered"})
        assert again_del.status_code == 409
        contract.assert_conforms(again_del)

        # reporting -> delivered refused (409)
        reporting = await fleet.add("Active Station")
        rep_to_del = await client.patch(
            f"{STATIONS}/{reporting.id}", json={"lifecycle": "delivered"}
        )
        assert rep_to_del.status_code == 409
        contract.assert_conforms(rep_to_del)

        # retired -> delivered and retired -> retired refused (409)
        assert (
            await client.patch(f"{STATIONS}/{reporting.id}", json={"lifecycle": "retired"})
        ).status_code == 200
        for target in ("delivered", "retired"):
            refused = await client.patch(f"{STATIONS}/{reporting.id}", json={"lifecycle": target})
            assert refused.status_code == 409
            contract.assert_conforms(refused)

        # PATCH with prepared or reporting refused by contract validation (422)
        for disallowed in ("prepared", "reporting"):
            bad = await client.patch(f"{STATIONS}/{id_del}", json={"lifecycle": disallowed})
            assert bad.status_code == 422
            contract.assert_conforms(bad)

        # Unknown station returns 404
        missing = await client.patch(
            f"{STATIONS}/{new_station_id()}", json={"lifecycle": "retired"}
        )
        assert missing.status_code == 404
        contract.assert_conforms(missing)


@pytest.mark.integration
class TestTokensAndConcurrency:
    """R3: bound tokens on prepared stations, retired refusals, isolation, and races."""

    async def test_token_never_speaks_for_another_station(
        self,
        client: httpx.AsyncClient,
        clock: FakeClock,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        id_a, id_b = new_station_id(), new_station_id()
        assert (await _register(client, id_a, "Station A")).status_code == 201
        assert (await _register(client, id_b, "Station B")).status_code == 201
        token_a = await _mint_token(client, "Station A", id_a)

        # Token bound to A cannot report as B.
        wrong_bound = await client.post(
            REPORTS,
            json=build_report(example, clock(), station_id=id_b, name="Station B"),
            headers=bearer(token_a["token"]),
        )
        assert wrong_bound.status_code == 409
        assert wrong_bound.json()["code"] == "station_mismatch"
        contract.assert_conforms(wrong_bound)

        # Unbound token cannot hijack a prepared station.
        unbound_res = await client.post(TOKENS, json={"name": "Unbound"})
        assert unbound_res.status_code == 201
        unbound_secret = unbound_res.json()["token"]
        hijack = await client.post(
            REPORTS,
            json=build_report(example, clock(), station_id=id_a, name="Station A"),
            headers=bearer(unbound_secret),
        )
        assert hijack.status_code == 409
        assert hijack.json()["code"] == "station_mismatch"
        contract.assert_conforms(hijack)

    async def test_retired_station_is_refused_token_over_api_and_cli_and_report_defense_in_depth(
        self,
        client: httpx.AsyncClient,
        settings: FleetServerSettings,
        sessions: Sessions,
        clock: FakeClock,
        example: dict[str, Any],
        contract: Contract,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        station_id = new_station_id()
        assert (await _register(client, station_id, "Retiring Station")).status_code == 201
        assert (
            await client.patch(f"{STATIONS}/{station_id}", json={"lifecycle": "retired"})
        ).status_code == 200

        # API POST /station-tokens refuses retired station with 409.
        api_token = await client.post(TOKENS, json={"name": "New Token", "station_id": station_id})
        assert api_token.status_code == 409
        contract.assert_conforms(api_token)

        # CLI token create --station refuses retired station with exit code 1.
        rc = await run_token_command(
            build_parser().parse_args(
                ["token", "create", "--name", "CLI Token", "--station", station_id]
            ),
            settings,
        )
        assert rc == 1
        assert "retired" in capsys.readouterr().err.lower()

        # Defense-in-depth: even if a token row existed in the DB for a retired station,
        # accept_report refuses the report with 409.
        secret = new_secret()
        async with sessions() as session:
            session.add(
                models.Token(
                    name="Injected",
                    token_hash=hash_secret(secret),
                    token_prefix=prefix_of(secret),
                    station_id=uuid.UUID(station_id),
                    created_at=clock(),
                    last_used_at=None,
                )
            )
            await session.commit()
        refused = await client.post(
            REPORTS,
            json=build_report(example, clock(), station_id=station_id),
            headers=bearer(secret),
        )
        assert refused.status_code == 409
        contract.assert_conforms(refused)

    async def test_concurrent_retire_against_report_in_flight(
        self,
        client: httpx.AsyncClient,
        sessions: Sessions,
        clock: FakeClock,
        example: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Retiring while a report is mid-body revokes the token before the write lock."""
        station_id = new_station_id()
        assert (await _register(client, station_id, "Racing Box")).status_code == 201
        token = await _mint_token(client, "Racing Box", station_id)

        report_paused = asyncio.Event()
        release_report = asyncio.Event()
        real_read_capped = reports_route.read_capped

        async def paused_read_capped(
            request: Any, limit: int, *, timeout_s: float | None = None
        ) -> bytes:
            data = await real_read_capped(request, limit, timeout_s=timeout_s)
            report_paused.set()
            await release_report.wait()
            return data

        monkeypatch.setattr(reports_route, "read_capped", paused_read_capped)

        report_task = asyncio.create_task(
            client.post(
                REPORTS,
                json=build_report(example, clock(), station_id=station_id),
                headers=bearer(token["token"]),
            )
        )
        await report_paused.wait()

        # Retire commits while the report is paused between token lookup and write lock.
        retire_response = await client.patch(
            f"{STATIONS}/{station_id}", json={"lifecycle": "retired"}
        )
        assert retire_response.status_code == 200
        release_report.set()

        report_response = await report_task
        assert report_response.status_code == 401

        async with sessions() as session:
            station = await session.get(models.Station, uuid.UUID(station_id))
            assert station is not None
            assert station.lifecycle == "retired"
            assert station.first_report_at is None
            samples = await session.scalar(select(func.count()).select_from(models.Sample))
            tokens = await session.scalar(select(func.count()).select_from(models.Token))
        assert (samples, tokens) == (0, 0)

    async def test_concurrent_registrations_of_one_name(
        self, client: httpx.AsyncClient, sessions: Sessions
    ) -> None:
        """Two stations registering the same name concurrently yield one 201 and one 409."""
        id_1, id_2 = new_station_id(), new_station_id()

        r1, r2 = await asyncio.gather(
            _register(client, id_1, "Shared Name"),
            _register(client, id_2, "Shared Name"),
        )

        statuses = sorted([r1.status_code, r2.status_code])
        assert statuses == [201, 409]
        async with sessions() as session:
            count = await session.scalar(select(func.count()).select_from(models.Station))
        assert count == 1


@pytest.mark.integration
class TestLifecycleFilteringAndCompatibility:
    """R7: default ``GET /stations`` returns reported stations; ``?lifecycle=`` returns others."""

    async def test_default_list_hides_unreported_stations_and_lifecycle_param_returns_them(
        self,
        client: httpx.AsyncClient,
        fleet: Fleet,
        clock: FakeClock,
        example: dict[str, Any],
        contract: Contract,
    ) -> None:
        reported = await fleet.add("Active Field")

        unreported_prep = new_station_id()
        assert (await _register(client, unreported_prep, "Bench Pending")).status_code == 201

        bench_seen = new_station_id()
        assert (await _register(client, bench_seen, "Bench Seen")).status_code == 201
        tok = await _mint_token(client, "Bench Seen", bench_seen)
        assert (
            await client.post(
                REPORTS,
                json=build_report(example, clock(), station_id=bench_seen, name="Bench Seen"),
                headers=bearer(tok["token"]),
            )
        ).status_code == 204

        unreported_del = new_station_id()
        assert (await _register(client, unreported_del, "In Transit")).status_code == 201
        assert (
            await client.patch(f"{STATIONS}/{unreported_del}", json={"lifecycle": "delivered"})
        ).status_code == 200

        unreported_ret = new_station_id()
        assert (await _register(client, unreported_ret, "Scrapped Box")).status_code == 201
        assert (
            await client.patch(f"{STATIONS}/{unreported_ret}", json={"lifecycle": "retired"})
        ).status_code == 200

        # Default GET /stations: ONLY stations that have reported (non-null report!).
        default_res = await client.get(STATIONS)
        assert default_res.status_code == 200
        contract.assert_conforms(default_res)
        default_items = default_res.json()["items"]
        assert {item["id"] for item in default_items} == {reported.id, bench_seen}
        assert all(item["report"] is not None for item in default_items)

        # ?lifecycle=prepared returns both unreported and bench-reported prepared stations.
        prep_res = await client.get(STATIONS, params={"lifecycle": "prepared"})
        assert prep_res.status_code == 200
        contract.assert_conforms(prep_res)
        assert {item["id"] for item in prep_res.json()["items"]} == {unreported_prep, bench_seen}

        # ?lifecycle=prepared&state=pending narrows to unreported prepared stations.
        pending_res = await client.get(
            STATIONS, params={"lifecycle": "prepared", "state": "pending"}
        )
        assert pending_res.status_code == 200
        contract.assert_conforms(pending_res)
        assert [item["id"] for item in pending_res.json()["items"]] == [unreported_prep]

        # ?lifecycle=delivered and ?lifecycle=retired and comma-separated lists.
        del_res = await client.get(STATIONS, params={"lifecycle": "delivered"})
        assert [item["id"] for item in del_res.json()["items"]] == [unreported_del]

        ret_res = await client.get(STATIONS, params={"lifecycle": "retired"})
        assert [item["id"] for item in ret_res.json()["items"]] == [unreported_ret]

        both_res = await client.get(STATIONS, params={"lifecycle": "delivered,retired"})
        assert {item["id"] for item in both_res.json()["items"]} == {
            unreported_del,
            unreported_ret,
        }

        # Invalid lifecycle value refused with 422.
        bad_res = await client.get(STATIONS, params={"lifecycle": "archived"})
        assert bad_res.status_code == 422
        contract.assert_conforms(bad_res)

        # Timeline on unreported prepared station returns empty UTC timeline (no 500).
        tl_res = await client.get(
            f"{STATIONS}/{unreported_prep}/stats/detections/timeline", params={"bucket": "day"}
        )
        assert tl_res.status_code == 200
        contract.assert_conforms(tl_res)
        assert tl_res.json() == {"bucket": "day", "timezone": "UTC", "items": []}
