"""A report of an earlier station version is still taken (ADR-0047 §4).

Server and stations are updated at different times, so the server must take
the report of every station version before its own.  The documents in
``tests/fixtures/reports/`` are frozen reports, one pair per version: the
full one, built by the Fleet-Agent's own collector from the contract's
example, and the least one, which leaves out every field that had a default
that day.  They are never changed and never removed; a later version adds
its own pair and names it in ``KNOWN``.  A field added to a station schema
as required turns this test red: on the server it would refuse every
station not yet updated.

The first pair was frozen on 2026-12-06 from dev 1a16ccb.
"""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from silvasonic.core.schemas.fleet import StationReport
from silvasonic.fleet import models
from silvasonic.fleet.alerting import read_report
from silvasonic.fleet.tokens import create_token
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from ._support import PREFIX, FakeClock, bearer

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "reports"
FROZEN = sorted(FIXTURES.glob("report_*.json"))

#: Every frozen report so far.  The list only grows (``fixtures/reports/README.md``).
KNOWN = (
    "report_dev_1a16ccb_full.json",
    "report_dev_1a16ccb_least.json",
)

type Sessions = async_sessionmaker[AsyncSession]


def _frozen(path: Path) -> dict[str, Any]:
    document: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return document


@pytest.mark.integration
class TestEarlierStationVersions:
    def test_every_report_ever_frozen_is_still_here(self) -> None:
        names = {path.name for path in FROZEN}
        assert [name for name in KNOWN if name not in names] == []

    def test_every_frozen_report_is_known(self) -> None:
        """A new pair is named in ``KNOWN``, so removing it later turns this test red."""
        assert sorted({path.name for path in FROZEN} - set(KNOWN)) == []

    @pytest.mark.parametrize("path", FROZEN, ids=[path.stem for path in FROZEN])
    async def test_the_report_is_taken_and_read_again(
        self, client: httpx.AsyncClient, sessions: Sessions, clock: FakeClock, path: Path
    ) -> None:
        document = _frozen(path)
        async with sessions() as session:
            _, secret = await create_token(session, "earlier version", now=clock())
            await session.commit()

        with capture_logs() as logs:
            response = await client.post(PREFIX + "/reports", json=document, headers=bearer(secret))
        async with sessions() as session:
            station = await session.get(
                models.Station, StationReport.model_validate(document).station.id
            )

        assert response.status_code == 204, response.text
        assert station is not None
        with capture_logs() as reading:
            assert read_report(station) is not None
        assert [
            entry for entry in logs + reading if entry["event"] == "fleet.report_unreadable"
        ] == []
