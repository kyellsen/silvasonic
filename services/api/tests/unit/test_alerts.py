"""Unit tests: the alerts derived from the station's state, their ids, times and pages."""

import asyncio
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from silvasonic.api import alerts
from silvasonic.api.alerts import Condition, FirstSeen, StationFacts, alerts_of, conditions
from silvasonic.api.heartbeats import Heartbeats
from silvasonic.api.station_status import MicrophoneRow
from silvasonic.apikit.pagination import page_of_sorted
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.models import Microphone
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.alerts import AlertCode, alert_id
from silvasonic.core.schemas.settings import ArchiveSettings

#: The archive block of a station without a budget.
NO_BUDGET = v1.SyncArchive(
    phase="none", budget_bytes=None, used_bytes=0, allowance_bytes=None,
    budget_start=None, budget_end=None, exhausted_on=None,
)  # fmt: skip

NOW = datetime(2026, 11, 9, 6, tzinfo=UTC)
STATION = uuid.UUID(int=7)


def mic(number: int = 1, **values: Any) -> Microphone:
    """An enrolled, connected, enabled microphone with a profile."""
    defaults: dict[str, Any] = {
        "id": uuid.UUID(int=number),
        "hardware_id": f"0869-0389-{number}",
        "enabled": True,
        "enrollment_state": "enrolled",
        "connection_state": "connected",
        "profile_slug": "ultramic_384_evo",
        "first_seen_at": NOW - timedelta(days=3),
    }
    return Microphone(**(defaults | values))


def facts(**values: Any) -> StationFacts:
    """A calm station, changed by ``values``."""
    defaults: dict[str, Any] = {
        "rows": [],
        "heartbeats": Heartbeats(True, {}),
        "storage": v1.StorageUsage(
            total_bytes=100, used_bytes=50, free_bytes=50, used_percent=50.0,
            retention_level="normal",
        ),
        "clock_synced": True,
        "sync": v1.SyncStatus(
            enabled=False, configured=False, target_state="off", state="disabled",
            pending_count=None, pending_bytes=None, last_success_at=None,
            last_connection_error_at=None, last_error=None, target=None, archive=NO_BUDGET,
        ),
        "sync_failing_since": None,
        "location_missing": False,
        "location_missing_since": None,
        "expected_microphones": 0,
    }  # fmt: skip
    return StationFacts(**(defaults | values))


def codes(found: list[Condition]) -> list[str]:
    return [condition.code for condition in found]


@pytest.mark.unit
class TestConditions:
    """What counts as wrong."""

    def test_calm(self) -> None:
        """A calm station has no condition."""
        assert conditions(facts()) == []

    def test_stalled_microphone(self) -> None:
        """An expected microphone without a Recorder; since its newest segment or first sighting."""
        segment = NOW - timedelta(hours=2)
        rows = [
            MicrophoneRow(mic(1), segment),
            MicrophoneRow(mic(2), None),
            MicrophoneRow(mic(3, enabled=False), None),
        ]
        found = conditions(facts(rows=rows))
        assert codes(found) == [AlertCode.RECORDING_STALLED] * 2
        assert found[0].subject == v1.ResourceRef(type="microphone", id=str(uuid.UUID(int=1)))
        assert found[0].params == {"reason": "no_heartbeat"}
        assert found[0].since == segment
        assert found[1].since == NOW - timedelta(days=3)

    def test_nothing_judged_without_heartbeats(self) -> None:
        """While the heartbeats cannot be read, no microphone counts as stalled."""
        rows = [MicrophoneRow(mic(1), None)]
        assert conditions(facts(rows=rows, heartbeats=Heartbeats(False))) == []

    def test_microphone_missing_condition_and_grace(self) -> None:
        """``microphone.missing`` warns with counts, honours startup grace, and clears (R2)."""
        from silvasonic.api.modules import START_GRACE
        from silvasonic.core.heartbeat import HeartbeatPayload

        # New station without microphones and unknown expectation -> 1 missing of 1.
        (cond,) = conditions(facts(expected_microphones=None, read_at=NOW))
        assert cond.code == AlertCode.MICROPHONE_MISSING
        assert cond.subject is None
        assert cond.params == {"expected_count": 1, "missing_count": 1}
        assert cond.since is None

        # First-sighting timestamp is stamped and cleared when a microphone arrives.
        seen = FirstSeen()
        (raised,) = alerts_of([cond], STATION, seen, NOW)
        assert raised.severity == "warning"
        assert raised.raised_at == NOW
        assert alerts_of([], STATION, seen, NOW + timedelta(seconds=10)) == []

        # One of two expected microphones -> 1 missing of 2.
        rows = [MicrophoneRow(mic(1), None)]
        (one_of_two,) = conditions(
            facts(
                rows=rows,
                heartbeats=Heartbeats(False),
                expected_microphones=2,
                read_at=NOW,
            )
        )
        assert one_of_two.code == AlertCode.MICROPHONE_MISSING
        assert one_of_two.params == {"expected_count": 2, "missing_count": 1}

        # Suppressed while the station is still inside START_GRACE after boot.
        assert (
            conditions(
                facts(
                    expected_microphones=1,
                    booted_at=NOW - START_GRACE + timedelta(seconds=1),
                    read_at=NOW,
                )
            )
            == []
        )
        # Raised once START_GRACE has elapsed.
        assert codes(
            conditions(
                facts(
                    expected_microphones=1,
                    booted_at=NOW - START_GRACE,
                    read_at=NOW,
                )
            )
        ) == [AlertCode.MICROPHONE_MISSING]

        # Past START_GRACE, only boot grace governs suppression (the Controller never
        # reports `controller: starting` in production, so a synthetic one must not suppress).
        starting_controller = HeartbeatPayload(
            service="controller",
            instance_id="controller",
            timestamp=NOW.timestamp(),
            health={
                "status": "ok",
                "live": True,
                "components": {
                    "controller": {"healthy": True, "state": "starting", "required": True}
                },
            },
            activity="idle",
            meta={},
        )
        assert codes(
            conditions(
                facts(
                    expected_microphones=1,
                    heartbeats=Heartbeats(True, {"controller": starting_controller}),
                    booted_at=NOW - timedelta(hours=1),
                    read_at=NOW,
                )
            )
        ) == [AlertCode.MICROPHONE_MISSING]

    @pytest.mark.parametrize(
        ("level", "code"),
        [
            ("warning", AlertCode.STORAGE_WARNING),
            ("critical", AlertCode.STORAGE_CRITICAL),
            ("emergency", AlertCode.STORAGE_CRITICAL),
        ],
    )
    def test_storage(self, level: v1.RetentionLevel, code: AlertCode) -> None:
        """Warning is a warning; critical and emergency are critical."""
        storage = v1.StorageUsage(
            total_bytes=100, used_bytes=90, free_bytes=10, used_percent=90.0, retention_level=level
        )
        (found,) = conditions(facts(storage=storage))
        assert found.code == code
        assert found.params == {"used_percent": 90.0, "retention_level": level}

    def test_clock_location_and_sync(self) -> None:
        """An unsynchronised clock, BirdNET without a location, failing uploads."""
        sync = facts().sync.model_copy(
            update={"target_state": "set", "state": "failing", "pending_count": 4}
        )
        since = NOW - timedelta(hours=1)
        found = conditions(
            facts(
                clock_synced=False,
                location_missing=True,
                location_missing_since=since,
                sync=sync,
                sync_failing_since=since,
            )
        )
        assert codes(found) == [
            AlertCode.CLOCK_UNSYNCED,
            AlertCode.STATION_LOCATION_MISSING,
            AlertCode.SYNC_FAILING,
        ]
        assert found[1].since == since
        assert found[2].params == {"pending_count": 4}
        assert conditions(facts(clock_synced=None)) == []
        # Failing without a target is a refused section that names none: it is raised.
        no_target = sync.model_copy(update={"target_state": "no_target", "pending_count": None})
        assert codes(conditions(facts(sync=no_target))) == [AlertCode.SYNC_FAILING]
        unconfigured = no_target.model_copy(update={"state": "unconfigured"})
        assert conditions(facts(sync=unconfigured)) == []

    def test_sync_failing_reason(self) -> None:
        """The reason the station gives is passed on."""
        sync = facts().sync.model_copy(update={"target_state": "set", "state": "failing"})
        (found,) = conditions(facts(sync=sync, sync_failing_reason="target_full"))
        assert found.params == {"pending_count": None, "reason": "target_full"}


@pytest.mark.unit
class TestBudget:
    """The archive's budget warns while a target is set; it never holds anything back."""

    def sync(self, target_state: str = "set", **archive: Any) -> v1.SyncStatus:
        return facts().sync.model_copy(
            update={
                "enabled": True,
                "configured": True,
                "target_state": target_state,
                "state": "uploading",
                "archive": NO_BUDGET.model_copy(update=archive),
            }
        )

    def test_ahead_of_pace(self) -> None:
        """More used than the pace allows: ``sync.budget_ahead``, with the forecast."""
        sync = self.sync(
            phase="ahead_of_pace", budget_bytes=90, used_bytes=20, allowance_bytes=11,
            exhausted_on=date(2027, 2, 15),
        )  # fmt: skip
        (found,) = conditions(facts(sync=sync))
        assert found.code == AlertCode.SYNC_BUDGET_AHEAD
        assert found.params == {
            "used_bytes": 20,
            "allowance_bytes": 11,
            "exhausted_on": date(2027, 2, 15),
        }
        assert found.since is None

    @pytest.mark.parametrize("phase", ["exhausted", "ended"])
    def test_exhausted_or_ended(self, phase: str) -> None:
        """Used up, or the period over: ``sync.budget_exhausted``, with the phase."""
        (found,) = conditions(facts(sync=self.sync(phase=phase, budget_bytes=90, used_bytes=95)))
        assert found.code == AlertCode.SYNC_BUDGET_EXHAUSTED
        assert found.params == {"used_bytes": 95, "budget_bytes": 90, "phase": phase}

    @pytest.mark.parametrize("phase", ["none", "not_started", "running"])
    def test_calm_phases(self, phase: str) -> None:
        assert conditions(facts(sync=self.sync(phase=phase))) == []

    @pytest.mark.parametrize("target_state", ["off", "no_target"])
    def test_without_a_target_nothing_warns(self, target_state: str) -> None:
        """No archive, no budget warning, whatever the settings say."""
        sync = self.sync(target_state, phase="exhausted", budget_bytes=90, used_bytes=95)
        assert conditions(facts(sync=sync)) == []


@pytest.mark.unit
class TestAnalysisFailing:
    """An analyzer that fails on everything it finishes."""

    def outcome(self, failed: int, done: int = 0) -> alerts.AnalyzerOutcomes:
        return alerts.AnalyzerOutcomes(
            analyzer="bats",
            failed_count=failed,
            done_count=done,
            first_failed_at=NOW - timedelta(minutes=25) if failed else None,
            last_reason="error" if failed else None,
        )

    def test_threshold_and_success(self) -> None:
        """Twenty failures and no success raise it; one success or fewer failures do not."""
        (found,) = conditions(facts(analysis=[self.outcome(alerts.ANALYSIS_FAILURES)]))
        assert found.code == AlertCode.ANALYSIS_FAILING
        assert found.subject == v1.ResourceRef(type="module", id="bats")
        assert found.params == {"failed_count": 20, "last_reason": "error"}
        assert found.since == NOW - timedelta(minutes=25)
        assert conditions(facts(analysis=[self.outcome(19)])) == []
        assert conditions(facts(analysis=[self.outcome(50, done=1)])) == []


@pytest.mark.unit
class TestAnalysisStalled:
    """An analyzer that finishes nothing while recordings wait."""

    def outcome(self, **values: Any) -> alerts.AnalyzerOutcomes:
        defaults: dict[str, Any] = {
            "oldest_waiting_at": NOW - timedelta(hours=2),
            "last_finished_at": NOW - timedelta(hours=3),
            "enabled_at": NOW - timedelta(days=2),
        }
        return alerts.AnalyzerOutcomes("bats", 0, 0, None, None, **(defaults | values))

    def judged(self, booted_at: datetime | None = None, **values: Any) -> list[Condition]:
        return conditions(
            facts(analysis=[self.outcome(**values)], booted_at=booted_at, read_at=NOW)
        )

    def test_raised_since_the_last_finish(self) -> None:
        """Nothing finished for longer than the stall, a recording waiting: raised."""
        (found,) = self.judged(booted_at=NOW - timedelta(days=5))
        assert found.code == AlertCode.ANALYSIS_STALLED
        assert found.subject == v1.ResourceRef(type="module", id="bats")
        assert found.since == NOW - timedelta(hours=3)
        assert found.params == {
            "oldest_waiting_at": NOW - timedelta(hours=2),
            "last_finished_at": NOW - timedelta(hours=3),
        }

    def test_starts_that_hold_it_back(self) -> None:
        """A recent finish, switching on or boot hold it back; nothing waiting clears it."""
        recent = NOW - alerts.ANALYSIS_STALL + timedelta(minutes=1)
        assert self.judged(last_finished_at=recent) == []
        assert self.judged(enabled_at=recent) == []
        assert self.judged(booted_at=recent) == []
        assert self.judged(oldest_waiting_at=None) == []

    def test_never_finished(self) -> None:
        """No finish and no other start known: since the oldest waiting recording."""
        (found,) = self.judged(last_finished_at=None, enabled_at=None)
        assert found.since == NOW - timedelta(hours=2)


@pytest.mark.unit
class TestAnalysisLagging:
    """A working analyzer that does not keep up."""

    def test_raised_once_the_lag_has_passed(self) -> None:
        """Since the oldest lagging recording passed the lag; nothing lagging, nothing raised."""
        oldest = NOW - timedelta(hours=15)
        lagging = alerts.AnalyzerOutcomes(
            "bats", 0, 0, None, None, oldest_lagging_at=oldest, lagging_count=7
        )
        (found,) = conditions(facts(analysis=[lagging], read_at=NOW))
        assert found.code == AlertCode.ANALYSIS_LAGGING
        assert found.subject == v1.ResourceRef(type="module", id="bats")
        assert found.since == oldest + alerts.ANALYSIS_LAG
        assert found.params == {"oldest_waiting_at": oldest, "lagging_count": 7}
        in_time = alerts.AnalyzerOutcomes("bats", 0, 0, None, None)
        assert conditions(facts(analysis=[in_time], read_at=NOW)) == []

    def test_since_follows_the_archive_wait(self) -> None:
        """The lag the facts carry dates the alert."""
        oldest = NOW - timedelta(hours=15)
        lagging = alerts.AnalyzerOutcomes(
            "bats", 0, 0, None, None, oldest_lagging_at=oldest, lagging_count=1
        )
        lag = timedelta(hours=3)
        (found,) = conditions(facts(analysis=[lagging], read_at=NOW, analysis_lag=lag))
        assert found.since == oldest + lag

    def test_lag_is_half_the_wait_never_less_than_the_stall(self) -> None:
        """12 h at the default day; half of any wait; the stall as the floor."""
        assert alerts.analysis_lag(ArchiveSettings()) == timedelta(hours=12)
        assert alerts.analysis_lag(ArchiveSettings(analysis_wait_h=48)) == timedelta(hours=24)
        assert alerts.analysis_lag(ArchiveSettings(analysis_wait_h=0)) == alerts.ANALYSIS_STALL

    def test_a_stalled_analyzer_is_not_also_lagging(self) -> None:
        """A dead worker lags too; only the stall is raised, as its remedy differs."""
        dead = alerts.AnalyzerOutcomes(
            "bats",
            0,
            0,
            None,
            None,
            oldest_waiting_at=NOW - timedelta(hours=2),
            last_finished_at=NOW - timedelta(hours=20),
            enabled_at=NOW - timedelta(days=2),
            oldest_lagging_at=NOW - timedelta(hours=20),
            lagging_count=3,
        )
        found = conditions(facts(analysis=[dead], read_at=NOW))
        assert codes(found) == [AlertCode.ANALYSIS_STALLED]


@pytest.mark.unit
class TestOutcomeCache:
    """The analyzers' outcomes are read again only once the reading is stale."""

    async def test_reuse_and_refresh(self) -> None:
        """Fresh: reused. Stale, or other analyzers switched on: read again."""
        reads: list[int] = []

        async def read() -> alerts.AnalysisReading:
            reads.append(len(reads))
            return alerts.AnalysisReading([], pending_count=len(reads))

        cache = alerts.OutcomeCache(refresh_s=60)
        first = await cache.get({"bats"}, NOW, read)
        assert await cache.get({"bats"}, NOW + timedelta(seconds=59), read) is first
        assert await cache.get({"bats", "birdnet"}, NOW + timedelta(seconds=59), read) != first
        await cache.get({"bats", "birdnet"}, NOW + timedelta(seconds=120), read)
        assert len(reads) == 3

    async def test_one_reading_at_a_time(self) -> None:
        """Requests that miss together wait for one reading instead of each taking one."""
        reads: list[None] = []
        release = asyncio.Event()

        async def read() -> alerts.AnalysisReading:
            reads.append(None)
            await release.wait()
            return alerts.AnalysisReading([], pending_count=len(reads))

        cache = alerts.OutcomeCache(refresh_s=60)
        waiting = [asyncio.create_task(cache.get({"birdnet"}, NOW, read)) for _ in range(3)]
        await asyncio.sleep(0)
        release.set()
        first, second, third = await asyncio.gather(*waiting)
        assert len(reads) == 1
        assert first is second is third

    async def test_waiters_share_a_failure(self) -> None:
        """A reading that fails fails its waiters too; the next request reads anew."""
        reads: list[None] = []
        release = asyncio.Event()

        async def failing() -> alerts.AnalysisReading:
            reads.append(None)
            await release.wait()
            raise TimeoutError("database is locked")

        cache = alerts.OutcomeCache(refresh_s=60)
        waiting = [asyncio.create_task(cache.get({"birdnet"}, NOW, failing)) for _ in range(3)]
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(*waiting, return_exceptions=True)
        assert len(reads) == 1
        assert all(isinstance(result, TimeoutError) for result in results)

        async def working() -> alerts.AnalysisReading:
            return alerts.AnalysisReading([], pending_count=0)

        assert (await cache.get({"birdnet"}, NOW, working)).pending_count == 0

    async def test_cancelled_reading_passes_on_no_old_failure(self) -> None:
        """A reading cancelled after an earlier failure leaves its waiter to read anew."""
        cache = alerts.OutcomeCache(refresh_s=60)

        async def failing() -> alerts.AnalysisReading:
            raise TimeoutError("database is locked")

        with pytest.raises(TimeoutError):
            await cache.get({"birdnet"}, NOW, failing)

        started = asyncio.Event()

        async def hanging() -> alerts.AnalysisReading:
            started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        async def working() -> alerts.AnalysisReading:
            return alerts.AnalysisReading([], pending_count=7)

        reader = asyncio.create_task(cache.get({"birdnet"}, NOW, hanging))
        await started.wait()
        waiter = asyncio.create_task(cache.get({"birdnet"}, NOW, working))
        await asyncio.sleep(0)
        reader.cancel()
        assert (await waiter).pending_count == 7
        with pytest.raises(asyncio.CancelledError):
            await reader

    async def test_another_lag_reads_again(self) -> None:
        """A changed archive wait is a different reading."""
        reads: list[None] = []

        async def read() -> alerts.AnalysisReading:
            reads.append(None)
            return alerts.AnalysisReading([], pending_count=0)

        cache = alerts.OutcomeCache(refresh_s=60)
        await cache.get({"bats"}, NOW, read, timedelta(hours=12))
        await cache.get({"bats"}, NOW, read, timedelta(hours=12))
        await cache.get({"bats"}, NOW, read, timedelta(hours=6))
        assert len(reads) == 2

    async def test_a_waiter_under_another_lag_does_not_take_the_failure(self) -> None:
        """A failed reading fails only the waiters of its own key; another lag reads anew."""
        release = asyncio.Event()

        async def failing() -> alerts.AnalysisReading:
            await release.wait()
            raise TimeoutError("database is locked")

        async def working() -> alerts.AnalysisReading:
            return alerts.AnalysisReading([], pending_count=3)

        cache = alerts.OutcomeCache(refresh_s=60)
        reader = asyncio.create_task(cache.get({"bats"}, NOW, failing, timedelta(hours=12)))
        await asyncio.sleep(0)
        waiter = asyncio.create_task(cache.get({"bats"}, NOW, working, timedelta(hours=6)))
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(TimeoutError):
            await reader
        assert (await waiter).pending_count == 3

    async def test_zero_never_reuses(self) -> None:
        """``refresh_s=0`` reads on every request."""
        reads: list[None] = []

        async def read() -> alerts.AnalysisReading:
            reads.append(None)
            return alerts.AnalysisReading([], pending_count=0)

        cache = alerts.OutcomeCache(refresh_s=0)
        await cache.get(set(), NOW, read)
        await cache.get(set(), NOW, read)
        assert len(reads) == 2


@pytest.mark.unit
class TestAlerts:
    """Ids, times, counts and order."""

    def test_ids(self) -> None:
        """Stable for station, code and subject; different when any of them differs."""
        first = alert_id(STATION, "recording.stalled", ("microphone", "a"))
        assert first == alert_id(STATION, "recording.stalled", ("microphone", "a"))
        assert first.version == 5
        assert first != alert_id(STATION, "recording.stalled", ("microphone", "b"))
        assert first != alert_id(uuid.UUID(int=8), "recording.stalled", ("microphone", "a"))
        assert alert_id(STATION, "clock.unsynced") != alert_id(STATION, "storage.warning")

    def test_first_seen(self) -> None:
        """Kept while active, forgotten when it clears, new when it returns."""
        seen = FirstSeen()
        a, b = uuid.UUID(int=1), uuid.UUID(int=2)
        assert seen.update([a], NOW) == {a: NOW}
        later = NOW + timedelta(minutes=5)
        assert seen.update([a, b], later) == {a: NOW, b: later}
        assert seen.update([b], later + timedelta(minutes=1)) == {b: later}
        assert seen.update([a, b], later + timedelta(minutes=2))[a] == later + timedelta(minutes=2)

    def test_alerts_of(self) -> None:
        """A known start wins; otherwise the first sighting; always active, never acknowledged."""
        seen = FirstSeen()
        since = NOW - timedelta(hours=3)
        found = [
            Condition(AlertCode.CLOCK_UNSYNCED),
            Condition(AlertCode.SYNC_FAILING, since=since),
        ]
        clock, sync = alerts_of(found, STATION, seen, NOW)
        assert (clock.raised_at, sync.raised_at) == (NOW, since)
        assert (clock.severity, clock.state, clock.acknowledged_at) == ("warning", "active", None)
        assert clock.id == alert_id(STATION, "clock.unsynced")
        again, _ = alerts_of(found, STATION, seen, NOW + timedelta(minutes=1))
        assert again.raised_at == NOW
        stalled = Condition(
            AlertCode.RECORDING_STALLED, v1.ResourceRef(type="microphone", id="m"), since=since
        )
        (alert,) = alerts_of([stalled], STATION, seen, NOW)
        assert alert.id == alert_id(STATION, "recording.stalled", ("microphone", "m"))
        assert alerts.counts([alert, clock, sync]) == v1.AlertCounts(
            critical_count=1, warning_count=2
        )

    def test_pages(self) -> None:
        """Most urgent first, then newest; the cursor walks the list without gaps."""
        found = [
            Condition(AlertCode.SYNC_FAILING, since=NOW - timedelta(hours=2)),
            Condition(AlertCode.STORAGE_CRITICAL, since=NOW - timedelta(hours=5)),
            Condition(AlertCode.CLOCK_UNSYNCED, since=NOW - timedelta(hours=1)),
            Condition(AlertCode.RECORDING_STALLED, v1.ResourceRef(type="microphone", id="m")),
        ]
        items = alerts_of(found, STATION, FirstSeen(), NOW)
        walked: list[str] = []
        cursor = None
        while True:
            page, cursor = page_of_sorted(
                items, alerts.ALERT_ORDER, limit=1, cursor=cursor, key_of=alerts.sort_key
            )
            walked += [alert.code for alert in page]
            if cursor is None:
                break
        assert walked == [
            "recording.stalled",
            "storage.critical",
            "clock.unsynced",
            "sync.failing",
        ]
        with pytest.raises(ApiError):
            page_of_sorted(
                items, alerts.ALERT_ORDER, limit=1, cursor="bm9wZQ", key_of=alerts.sort_key
            )
