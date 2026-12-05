"""Meta: what the server says about itself, and that it is alive."""

import httpx
import pytest
from silvasonic.core.schemas.fleet import FLEET_API_VERSION

from ._support import PREFIX, Contract


@pytest.mark.integration
class TestMeta:
    async def test_info_names_the_fleet_capability(
        self, client: httpx.AsyncClient, contract: Contract
    ) -> None:
        """``fleet`` in ``capabilities`` is how the Console knows what it faces."""
        response = await client.get(PREFIX + "/info")

        assert response.status_code == 200
        contract.assert_conforms(response)
        info = response.json()
        assert info["capabilities"] == ["fleet"]
        assert info["api_version"] == FLEET_API_VERSION
        assert info["setup_required"] is False

    async def test_health_answers_while_the_database_can_be_read(
        self, client: httpx.AsyncClient, contract: Contract
    ) -> None:
        response = await client.get(PREFIX + "/health")

        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        contract.assert_conforms(response)

    async def test_the_container_probe_needs_no_database(self, client: httpx.AsyncClient) -> None:
        response = await client.get("/healthy")

        assert response.json() == {"status": "ok", "service": "fleet"}

    async def test_an_unknown_path_is_a_problem_document(self, client: httpx.AsyncClient) -> None:
        response = await client.get(PREFIX + "/no-such-thing")

        assert response.status_code == 404
        assert response.headers["content-type"] == "application/problem+json"
        assert response.json()["code"] == "not_found"

    async def test_a_station_token_reads_nothing(
        self, client: httpx.AsyncClient, secret: str
    ) -> None:
        """``POST /reports`` is the one thing a station can do here."""
        response = await client.get(
            PREFIX + "/reports", headers={"Authorization": f"Bearer {secret}"}
        )

        assert response.status_code == 405
