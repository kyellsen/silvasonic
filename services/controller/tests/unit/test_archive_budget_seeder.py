"""Unit tests for ArchiveBudgetSeeder — the archive budget from the station's ``.env``.

ADR-0040 §2.4: a budget is part of setting a station up.  The three
``SILVASONIC_ARCHIVE_BUDGET_*`` variables write it into the ``archive``
object of the ``sync`` section, all or nothing, without touching the rest.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller.seeder import ArchiveBudgetSeeder
from silvasonic.core.database.models.system import SettingsSection

ENV = {
    "SILVASONIC_ARCHIVE_BUDGET_BYTES": "1250000000000",
    "SILVASONIC_ARCHIVE_BUDGET_START": "2027-01-01",
    "SILVASONIC_ARCHIVE_BUDGET_END": "2027-03-31",
}


def _session_with(sync: Any = None) -> tuple[AsyncMock, MagicMock]:
    """Mock session whose ``get()`` returns *sync* for the ``sync`` section."""

    async def _get(model: type, key: str) -> Any:
        return sync if model is SettingsSection and key == "sync" else None

    add = MagicMock()
    session = AsyncMock(add=add)
    session.get = AsyncMock(side_effect=_get)
    return session, add


async def _seed(env: dict[str, str], sync: Any = None) -> MagicMock:
    session, add = _session_with(sync)
    with patch.dict("os.environ", env, clear=True):
        await ArchiveBudgetSeeder().seed(session)
    return add


@pytest.mark.unit
class TestArchiveBudgetSeeder:
    async def test_writes_the_budget_and_keeps_everything_else(self) -> None:
        """Target, poll interval and the other archive settings stay as they were."""
        sync = SettingsSection(
            section="sync",
            value={
                "poll_interval_s": 45,
                "remote_type": "sftp",
                "remote_config": {"host": "nas", "user": "enc:x", "pass": "enc:y"},
                "archive": {"release_silent": ["ultra"], "analysis_wait_h": 12.0},
            },
        )

        await _seed(ENV, sync)

        assert sync.value["poll_interval_s"] == 45
        assert sync.value["remote_config"] == {"host": "nas", "user": "enc:x", "pass": "enc:y"}
        archive = sync.value["archive"]
        assert archive["release_silent"] == ["ultra"]
        assert archive["analysis_wait_h"] == 12.0
        assert archive["budget_bytes"] == 1_250_000_000_000
        assert archive["budget_start"] == "2027-01-01"
        assert archive["budget_end"] == "2027-03-31"

    async def test_env_wins_over_a_budget_in_the_database(self) -> None:
        """While the variables are present they win at every start, like the target."""
        sync = SettingsSection(
            section="sync",
            value={
                "archive": {
                    "budget_bytes": 1,
                    "budget_start": "2026-01-01",
                    "budget_end": "2026-01-31",
                }
            },
        )

        await _seed(ENV, sync)

        assert sync.value["archive"]["budget_bytes"] == 1_250_000_000_000

    async def test_inserts_the_section_when_it_is_missing(self) -> None:
        add = await _seed(ENV)

        [section] = [c.args[0] for c in add.call_args_list]
        assert section.section == "sync"
        assert section.value["archive"]["budget_end"] == "2027-03-31"
        assert section.value["remote_type"] is None

    async def test_no_variables_change_nothing(self) -> None:
        sync = SettingsSection(section="sync", value={"archive": {"budget_bytes": 7}})

        add = await _seed({}, sync)

        assert sync.value == {"archive": {"budget_bytes": 7}}
        add.assert_not_called()

    @pytest.mark.parametrize(
        "env",
        [
            {k: v for k, v in ENV.items() if not k.endswith("_END")},
            {**ENV, "SILVASONIC_ARCHIVE_BUDGET_BYTES": "1.25T"},
            {**ENV, "SILVASONIC_ARCHIVE_BUDGET_START": "01.01.2027"},
            {**ENV, "SILVASONIC_ARCHIVE_BUDGET_END": "2026-12-31"},
            {**ENV, "SILVASONIC_ARCHIVE_BUDGET_BYTES": "0"},
        ],
        ids=["partial", "bytes-not-int", "date-format", "end-before-start", "zero-bytes"],
    )
    async def test_partial_or_invalid_values_change_nothing(self, env: dict[str, str]) -> None:
        sync = SettingsSection(section="sync", value={"archive": {"budget_bytes": None}})

        add = await _seed(env, sync)

        assert sync.value == {"archive": {"budget_bytes": None}}
        add.assert_not_called()
