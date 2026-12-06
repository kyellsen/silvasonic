"""Unit tests for the archive settings and the budget pace (ADR-0040)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from silvasonic.core.archive import (
    WARNING_PHASES,
    BudgetPhase,
    allowance,
    archived_bytes,
    budget_state,
)
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas.settings import ArchiveSettings, SyncSettings

#: 90 days, 2027-01-01 to 2027-03-31: 1 GB a day.
BUDGET = ArchiveSettings(
    budget_bytes=90_000_000_000, budget_start=date(2027, 1, 1), budget_end=date(2027, 3, 31)
)
GB = 1_000_000_000


def _at(month: int, day: int, hour: int = 0) -> datetime:
    return datetime(2027, month, day, hour, tzinfo=UTC)


@pytest.mark.unit
class TestSettings:
    """The ``archive`` object of the ``sync`` section."""

    def test_defaults(self) -> None:
        """Every file goes up, the wait is a day, no budget."""
        archive = SyncSettings().archive
        assert archive.release_silent == []
        assert archive.analysis_wait_h == 24.0
        assert archive.budget_bytes is None

    def test_a_budget_needs_its_period(self) -> None:
        with pytest.raises(ValidationError, match="budget_start and budget_end"):
            ArchiveSettings(budget_bytes=1)

    def test_the_period_must_not_run_backwards(self) -> None:
        with pytest.raises(ValidationError, match="before budget_start"):
            ArchiveSettings(
                budget_bytes=1, budget_start=date(2027, 2, 1), budget_end=date(2027, 1, 1)
            )

    def test_dates_come_from_json(self) -> None:
        """The row stores dates as ISO strings."""
        archive = ArchiveSettings.model_validate(
            {"budget_bytes": 5, "budget_start": "2027-01-01", "budget_end": "2027-03-31"}
        )
        assert archive.budget_end == date(2027, 3, 31)
        assert archive.model_dump(mode="json")["budget_start"] == "2027-01-01"

    def test_removed_class_settings_are_ignored(self) -> None:
        """A row written by the classes design still loads."""
        archive = ArchiveSettings.model_validate(
            {"activity": True, "continuous": False, "sample": {"period_s": 600, "length_s": 60}}
        )
        assert archive.release_silent == []


@pytest.mark.unit
class TestAllowance:
    """``budget * (days since start + 1) / days``, never more than the budget."""

    def test_first_moment_allows_one_day(self) -> None:
        assert allowance(BUDGET, _at(1, 1)) == 1 * GB

    def test_grows_with_the_days(self) -> None:
        assert allowance(BUDGET, _at(1, 11)) == 11 * GB
        assert allowance(BUDGET, _at(1, 11, 12)) == int(11.5 * GB)

    def test_last_day_allows_the_whole_budget(self) -> None:
        assert allowance(BUDGET, _at(3, 31, 23)) == 90 * GB

    def test_outside_the_period(self) -> None:
        assert allowance(BUDGET, datetime(2026, 12, 31, 23, tzinfo=UTC)) is None
        assert allowance(BUDGET, _at(4, 1)) is None

    def test_no_budget(self) -> None:
        assert allowance(ArchiveSettings(), _at(1, 1)) is None


@pytest.mark.unit
class TestBudgetState:
    """The budget reports and warns; it never holds anything back."""

    def test_no_budget(self) -> None:
        state = budget_state(ArchiveSettings(), 10**15, _at(1, 1))
        assert state.phase is BudgetPhase.NONE
        assert state.phase not in WARNING_PHASES

    def test_before_the_period(self) -> None:
        state = budget_state(BUDGET, 0, datetime(2026, 12, 31, tzinfo=UTC))
        assert state.phase is BudgetPhase.NOT_STARTED
        assert state.allowance_bytes is None

    def test_within_the_pace(self) -> None:
        """On 2027-01-11 the allowance is 11 GB."""
        state = budget_state(BUDGET, 10 * GB, _at(1, 11))
        assert state.phase is BudgetPhase.RUNNING
        assert state.allowance_bytes == 11 * GB
        assert state.exhausted_on is None

    def test_ahead_of_the_pace_projects_the_end(self) -> None:
        """20 GB in 10 days: 2 GB a day, the other 70 GB last 35 more days."""
        state = budget_state(BUDGET, 20 * GB, _at(1, 11))
        assert state.phase is BudgetPhase.AHEAD_OF_PACE
        assert state.phase in WARNING_PHASES
        assert state.exhausted_on == date(2027, 2, 15)

    def test_exhausted(self) -> None:
        state = budget_state(BUDGET, 90 * GB, _at(3, 1))
        assert state.phase is BudgetPhase.EXHAUSTED
        assert state.exhausted_on is None

    def test_ended(self) -> None:
        state = budget_state(BUDGET, 0, _at(4, 1))
        assert state.phase is BudgetPhase.ENDED
        assert state.phase in WARNING_PHASES

    def test_nothing_uploaded_projects_nothing(self) -> None:
        state = budget_state(BUDGET, 0, _at(1, 11))
        assert state.phase is BudgetPhase.RUNNING
        assert state.exhausted_on is None


@pytest.mark.unit
async def test_archived_bytes_reads_the_sum() -> None:
    """The period's bytes come back as an int, bounded in epoch microseconds."""
    result = MagicMock()
    result.scalar_one.return_value = 1234
    session = AsyncMock()
    session.execute.return_value = result

    assert await archived_bytes(session, _at(1, 1), _at(4, 1)) == 1234
    params = session.execute.call_args.args[1]
    assert params == {"start": to_epoch_us(_at(1, 1)), "end": to_epoch_us(_at(4, 1))}
