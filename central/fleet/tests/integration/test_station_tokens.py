"""Station tokens over the API: create, list, revoke (ADR-0047 §2.3)."""

import uuid
from typing import Any

import httpx
import pytest
from silvasonic.core.schemas.fleet import STATION_TOKEN_PREFIX
from silvasonic.fleet import models
from silvasonic.fleet.tokens import hash_secret
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._support import PREFIX, Contract, FakeClock, Fleet, bearer, build_report, iso

TOKENS = PREFIX + "/station-tokens"

type Sessions = async_sessionmaker[AsyncSession]


async def _create(
    client: httpx.AsyncClient, name: str, station_id: str | None = None
) -> dict[str, Any]:
    body = {"name": name} if station_id is None else {"name": name, "station_id": station_id}
    response = await client.post(TOKENS, json=body)
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


@pytest.mark.integration
class TestCreatingAToken:
    async def test_a_new_token_shows_its_secret_once(
        self, client: httpx.AsyncClient, clock: FakeClock, contract: Contract
    ) -> None:
        response = await client.post(TOKENS, json={"name": "Garten Nord"})

        assert response.status_code == 201
        contract.assert_conforms(response)
        created = response.json()
        assert created["token"].startswith(STATION_TOKEN_PREFIX)
        assert created["token_prefix"] == created["token"][:8]
        assert created["name"] == "Garten Nord"
        assert (created["station_id"], created["last_used_at"]) == (None, None)
        assert created["created_at"] == iso(clock())

        listed = await client.get(TOKENS)

        contract.assert_conforms(listed)
        [token] = listed.json()["items"]
        assert "token" not in token
        assert token == {key: value for key, value in created.items() if key != "token"}

    async def test_only_the_hash_of_the_secret_is_stored(
        self, client: httpx.AsyncClient, sessions: Sessions
    ) -> None:
        created = await _create(client, "Garten Nord")

        async with sessions() as session:
            stored = (await session.execute(select(models.Token))).scalar_one()

        assert stored.token_hash == hash_secret(created["token"])
        assert created["token"] not in (stored.token_hash, stored.token_prefix, stored.name)

    async def test_a_station_reports_with_the_new_token_and_is_bound_to_it(
        self, client: httpx.AsyncClient, clock: FakeClock, example: dict[str, Any]
    ) -> None:
        created = await _create(client, "Garten Nord")
        clock.advance(minutes=1)
        report = build_report(example, clock())

        accepted = await client.post(
            PREFIX + "/reports", json=report, headers=bearer(created["token"])
        )

        assert accepted.status_code == 204
        [token] = (await client.get(TOKENS)).json()["items"]
        assert token["station_id"] == report["station"]["id"]
        assert token["last_used_at"] == iso(clock())

    @pytest.mark.parametrize(
        ("body", "pointer", "code"),
        [
            ({}, "/name", "required"),
            ({"name": ""}, "/name", "too_short"),
            ({"name": "n" * 101}, "/name", "too_long"),
            ({"name": 7}, "/name", "invalid_type"),
        ],
    )
    async def test_a_token_needs_a_name(
        self,
        client: httpx.AsyncClient,
        contract: Contract,
        body: dict[str, Any],
        pointer: str,
        code: str,
    ) -> None:
        response = await client.post(TOKENS, json=body)

        assert response.status_code == 422
        contract.assert_conforms(response)
        [error] = response.json()["errors"]
        assert (error["pointer"], error["code"]) == (pointer, code)
        assert (await client.get(TOKENS)).json()["items"] == []


@pytest.mark.integration
class TestListingTokens:
    async def test_without_a_token_the_list_is_empty(
        self, client: httpx.AsyncClient, contract: Contract
    ) -> None:
        response = await client.get(TOKENS)

        assert response.status_code == 200
        contract.assert_conforms(response)
        assert response.json() == {"items": [], "next_cursor": None}

    async def test_tokens_are_ordered_by_name_and_come_in_pages(
        self, client: httpx.AsyncClient
    ) -> None:
        for name in ("Waldrand", "bachlauf", "Garten Nord"):
            await _create(client, name)

        first = await client.get(TOKENS, params={"limit": 2})
        second = await client.get(
            TOKENS, params={"limit": 2, "cursor": first.json()["next_cursor"]}
        )

        names = [item["name"] for page in (first, second) for item in page.json()["items"]]
        assert names == ["bachlauf", "Garten Nord", "Waldrand"]
        assert second.json()["next_cursor"] is None


@pytest.mark.integration
class TestRevokingAToken:
    async def test_a_revoked_token_is_refused_and_the_stations_data_stays(
        self, client: httpx.AsyncClient, fleet: Fleet, clock: FakeClock, contract: Contract
    ) -> None:
        station = await fleet.add("Garten Nord")
        [token] = (await client.get(TOKENS)).json()["items"]

        response = await client.delete(f"{TOKENS}/{token['id']}")

        assert response.status_code == 204
        contract.assert_conforms(response)
        clock.advance(minutes=1)
        refused = await client.post(
            PREFIX + "/reports", json=station.last_report, headers=bearer(station.secret)
        )
        assert refused.status_code == 401
        assert (await client.get(TOKENS)).json()["items"] == []
        [kept] = (await client.get(PREFIX + "/stations")).json()["items"]
        assert kept["id"] == station.id

    async def test_a_station_goes_on_with_a_second_token(
        self, client: httpx.AsyncClient, fleet: Fleet, clock: FakeClock, example: dict[str, Any]
    ) -> None:
        """Changing a token: create the new one, move the station, revoke the old one."""
        station = await fleet.add("Garten Nord")
        [old] = (await client.get(TOKENS)).json()["items"]
        new = await _create(client, "Garten Nord, second token", station_id=station.id)
        await client.delete(f"{TOKENS}/{old['id']}")
        clock.advance(minutes=1)

        report = build_report(example, clock(), station_id=station.id)
        accepted = await client.post(PREFIX + "/reports", json=report, headers=bearer(new["token"]))

        assert accepted.status_code == 204
        assert len((await client.get(PREFIX + "/stations")).json()["items"]) == 1

    async def test_a_token_for_a_station_is_bound_to_it_from_the_start(
        self, client: httpx.AsyncClient, fleet: Fleet, contract: Contract
    ) -> None:
        station = await fleet.add("Garten Nord")

        response = await client.post(
            TOKENS, json={"name": "Garten Nord, second token", "station_id": station.id}
        )

        assert response.status_code == 201
        contract.assert_conforms(response)
        assert response.json()["station_id"] == station.id

    async def test_a_token_for_a_station_nobody_knows_is_not_found(
        self, client: httpx.AsyncClient, sessions: Sessions, contract: Contract
    ) -> None:
        response = await client.post(
            TOKENS, json={"name": "Garten Nord", "station_id": str(uuid.uuid4())}
        )

        assert response.status_code == 404
        contract.assert_conforms(response)
        async with sessions() as session:
            assert (await session.execute(select(models.Token))).first() is None

    async def test_revoking_an_unknown_token_is_not_found(
        self, client: httpx.AsyncClient, contract: Contract
    ) -> None:
        await _create(client, "Garten Nord")

        response = await client.delete(f"{TOKENS}/{uuid.uuid4()}")

        assert response.status_code == 404
        contract.assert_conforms(response)
        assert len((await client.get(TOKENS)).json()["items"]) == 1
