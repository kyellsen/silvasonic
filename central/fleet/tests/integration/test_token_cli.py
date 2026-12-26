"""The token commands, on a database file beside a running server (ADR-0047 §2.3)."""

import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from silvasonic.core.schemas.fleet import STATION_TOKEN_PREFIX
from silvasonic.fleet.__main__ import build_parser, run_token_command
from silvasonic.fleet.settings import FleetServerSettings

from ._support import PREFIX, FakeClock, bearer, build_report


async def _run(settings: FleetServerSettings, *argv: str) -> int:
    return await run_token_command(build_parser().parse_args(["token", *argv]), settings)


def _field(output: str, name: str) -> str:
    found = re.search(rf"^{name}:\s+(\S+)$", output, flags=re.MULTILINE)
    assert found, f"no {name} in {output!r}"
    return found.group(1)


@pytest.mark.integration
class TestTokenCommands:
    async def test_create_works_before_the_first_start(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The command creates the database file when the server never ran."""
        settings = FleetServerSettings(DB_PATH=tmp_path / "new" / "fleet.db")
        settings.DB_PATH.parent.mkdir()

        assert await _run(settings, "create", "--name", "Garten Nord") == 0

        assert settings.DB_PATH.exists()
        assert _field(capsys.readouterr().out, "token").startswith(STATION_TOKEN_PREFIX)

    async def test_a_created_token_is_accepted_by_the_running_server(
        self,
        settings: FleetServerSettings,
        client: httpx.AsyncClient,
        clock: FakeClock,
        example: dict[str, Any],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert await _run(settings, "create", "--name", "Garten Nord") == 0
        secret = _field(capsys.readouterr().out, "token")

        response = await client.post(
            PREFIX + "/reports", json=build_report(example, clock()), headers=bearer(secret)
        )

        assert response.status_code == 204

    async def test_the_secret_is_shown_once_and_never_listed(
        self, settings: FleetServerSettings, capsys: pytest.CaptureFixture[str]
    ) -> None:
        await _run(settings, "create", "--name", "Garten Nord")
        created = capsys.readouterr().out
        secret, token_id = _field(created, "token"), _field(created, "id")

        assert await _run(settings, "list") == 0

        listed = capsys.readouterr().out
        assert token_id in listed
        assert "Garten Nord" in listed
        assert "not bound yet" in listed
        assert "last used: never" in listed
        assert secret not in listed
        assert secret[:8] in listed

    async def test_a_revoked_token_is_refused_from_then_on(
        self,
        settings: FleetServerSettings,
        client: httpx.AsyncClient,
        clock: FakeClock,
        example: dict[str, Any],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        await _run(settings, "create", "--name", "Garten Nord")
        created = capsys.readouterr().out
        secret, token_id = _field(created, "token"), _field(created, "id")

        assert await _run(settings, "revoke", token_id) == 0
        assert capsys.readouterr().out == f"revoked {token_id}\n"

        response = await client.post(
            PREFIX + "/reports", json=build_report(example, clock()), headers=bearer(secret)
        )
        assert response.status_code == 401
        assert await _run(settings, "list") == 0
        assert token_id not in capsys.readouterr().out

    async def test_create_for_a_station_nobody_knows_fails(
        self, settings: FleetServerSettings, capsys: pytest.CaptureFixture[str]
    ) -> None:
        station = "0190f4a2-0000-7000-8000-000000000001"
        assert await _run(settings, "create", "--name", "Garten Nord", "--station", station) == 1
        assert station in capsys.readouterr().err

    async def test_revoking_an_unknown_token_fails(
        self, settings: FleetServerSettings, capsys: pytest.CaptureFixture[str]
    ) -> None:
        unknown = "0193b6f8-0000-7000-8000-000000000000"

        assert await _run(settings, "revoke", unknown) == 1

        assert f"no token with id {unknown}" in capsys.readouterr().out
