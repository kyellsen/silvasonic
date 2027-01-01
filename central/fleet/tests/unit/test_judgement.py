"""The state rule of ``FleetStationState``, one test per cause (ADR-0047 §2.6)."""

import copy
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from silvasonic.core.schemas.fleet import JUDGED_MICROPHONES, StationReport
from silvasonic.fleet import judgement
from silvasonic.fleet.judgement import (
    CLOCK_OFFSET_LIMIT_S,
    SilenceRule,
    judged_microphones,
    report_state,
    stalled_microphones,
)

STALLED_AFTER = timedelta(minutes=15)
T0 = datetime(2027, 1, 1, 6, 30, tzinfo=UTC)


def _state(document: dict[str, Any], *, clock_offset_s: float = 0.5) -> str:
    report = StationReport.model_validate(document)
    return report_state(report, clock_offset_s=clock_offset_s, stalled_after=STALLED_AFTER)


def _stall(microphone: dict[str, Any], sent_at: str, minutes: float) -> None:
    last = datetime.fromisoformat(sent_at) - timedelta(minutes=minutes)
    microphone["recording"]["last_segment_at"] = last.isoformat()


@pytest.mark.unit
class TestReportState:
    def test_the_contract_example_is_ok(self, example: dict[str, Any]) -> None:
        assert _state(example) == "ok"

    def test_error_when_the_station_says_so(self, example: dict[str, Any]) -> None:
        example["status"]["state"] = "error"
        assert _state(example) == "error"

    @pytest.mark.parametrize("recording_state", ["stopped", "failed"])
    def test_error_when_an_expected_microphone_does_not_record(
        self, example: dict[str, Any], recording_state: str
    ) -> None:
        example["microphones"][1]["recording"]["state"] = recording_state
        assert _state(example) == "error"

    def test_error_when_an_expected_microphone_is_stalled(self, example: dict[str, Any]) -> None:
        _stall(example["microphones"][0], example["sent_at"], minutes=15)
        assert _state(example) == "error"

    @pytest.mark.parametrize(
        "change",
        [{"enabled": False}, {"enrollment_state": "pending"}, {"enrollment_state": "ignored"}],
    )
    def test_a_microphone_that_shall_not_record_is_no_error(
        self, example: dict[str, Any], change: dict[str, Any]
    ) -> None:
        microphone = example["microphones"][1]
        microphone.update(change)
        microphone["recording"]["state"] = "stopped"
        _stall(microphone, example["sent_at"], minutes=600)
        assert _state(example) == "ok"

    @pytest.mark.parametrize("recording_state", ["unknown", "starting"])
    def test_a_state_that_says_nothing_is_no_error(
        self, example: dict[str, Any], recording_state: str
    ) -> None:
        example["microphones"][0]["recording"]["state"] = recording_state
        assert _state(example) == "ok"

    def test_degraded_when_the_station_says_so(self, example: dict[str, Any]) -> None:
        example["status"]["state"] = "degraded"
        assert _state(example) == "degraded"

    @pytest.mark.parametrize("part", ["status", "microphones", "storage", "detection_timeline"])
    def test_degraded_when_a_part_is_missing(self, example: dict[str, Any], part: str) -> None:
        example[part] = None
        assert _state(example) == "degraded"

    def test_degraded_when_the_clock_is_not_synchronised(self, example: dict[str, Any]) -> None:
        example["status"]["clock"]["synced"] = False
        assert _state(example) == "degraded"

    def test_an_unknown_clock_state_is_not_degraded(self, example: dict[str, Any]) -> None:
        example["status"]["clock"]["synced"] = None
        assert _state(example) == "ok"

    @pytest.mark.parametrize("offset", [CLOCK_OFFSET_LIMIT_S + 0.1, -3600.0])
    def test_degraded_when_the_clock_is_off(self, example: dict[str, Any], offset: float) -> None:
        assert _state(example, clock_offset_s=offset) == "degraded"

    def test_an_offset_at_the_limit_is_ok(self, example: dict[str, Any]) -> None:
        assert _state(example, clock_offset_s=-CLOCK_OFFSET_LIMIT_S) == "ok"

    @pytest.mark.parametrize(
        ("level", "expected"),
        [("normal", "ok"), ("warning", "ok"), ("critical", "degraded"), ("emergency", "degraded")],
    )
    def test_disk_pressure_degrades_from_critical(
        self, example: dict[str, Any], level: str, expected: str
    ) -> None:
        example["storage"]["retention_level"] = level
        assert _state(example) == expected

    def test_error_outranks_degraded(self, example: dict[str, Any]) -> None:
        example["storage"] = None
        example["microphones"][0]["recording"]["state"] = "failed"
        assert _state(example) == "error"

    def test_enabled_enrolled_disconnected_microphone_is_degraded_and_not_stalled(
        self, example: dict[str, Any]
    ) -> None:
        """F3: enabled, enrolled, unplugged mic degrades the station without error or stall."""
        mic = example["microphones"][1]
        mic["enabled"] = True
        mic["enrollment_state"] = "enrolled"
        mic["connection_state"] = "disconnected"
        mic["recording"]["state"] = "stopped"
        _stall(mic, example["sent_at"], minutes=600)
        report = StationReport.model_validate(example)

        assert _state(example) == "degraded"
        assert stalled_microphones(report, STALLED_AFTER) == []
        assert str(mic["id"]) not in [str(m.id) for m in judged_microphones(report)]

    @pytest.mark.parametrize(
        "change",
        [{"enabled": False}, {"enrollment_state": "pending"}, {"enrollment_state": "ignored"}],
    )
    def test_disconnected_microphone_that_is_disabled_or_not_enrolled_stays_ok(
        self, example: dict[str, Any], change: dict[str, Any]
    ) -> None:
        mic = example["microphones"][1]
        mic.update(change)
        mic["connection_state"] = "disconnected"
        mic["recording"]["state"] = "stopped"
        assert _state(example) == "ok"


@pytest.mark.unit
class TestDegradedReasons:
    """The server names its own reasons for judging a report ``degraded`` (F3)."""

    def _reasons(self, document: dict[str, Any], *, clock_offset_s: float = 0.5) -> list[str]:
        report = StationReport.model_validate(document)
        return judgement.degraded_reasons(report, clock_offset_s=clock_offset_s)

    def test_healthy_report_has_no_degraded_reasons(self, example: dict[str, Any]) -> None:
        assert self._reasons(example) == []

    def test_disconnected_enrolled_microphone_names_microphone_not_connected(
        self, example: dict[str, Any]
    ) -> None:
        """Older stations send status.state='ok' without component reason; server still names it."""
        example["status"]["state"] = "ok"
        mic = example["microphones"][1]
        mic["enabled"] = True
        mic["enrollment_state"] = "enrolled"
        mic["connection_state"] = "disconnected"
        mic["recording"]["state"] = "stopped"

        assert self._reasons(example) == ["microphone_not_connected"]

    def test_missing_report_part_names_report_incomplete(self, example: dict[str, Any]) -> None:
        example["storage"] = None
        assert self._reasons(example) == ["report_incomplete"]

    def test_unsynced_clock_names_clock_unsynced(self, example: dict[str, Any]) -> None:
        example["status"]["clock"]["synced"] = False
        assert self._reasons(example) == ["clock_unsynced"]

    def test_large_clock_offset_names_clock_offset(self, example: dict[str, Any]) -> None:
        assert self._reasons(example, clock_offset_s=CLOCK_OFFSET_LIMIT_S + 1.0) == ["clock_offset"]

    def test_critical_storage_names_disk_pressure(self, example: dict[str, Any]) -> None:
        example["storage"]["retention_level"] = "critical"
        assert self._reasons(example) == ["disk_pressure"]

    def test_station_self_reported_degraded_names_station_degraded_when_no_other_cause(
        self, example: dict[str, Any]
    ) -> None:
        example["status"]["state"] = "degraded"
        assert self._reasons(example) == ["station_degraded"]

    def test_upgraded_station_with_disconnected_mic_does_not_duplicate_station_degraded(
        self, example: dict[str, Any]
    ) -> None:
        example["status"]["state"] = "degraded"
        mic = example["microphones"][1]
        mic["connection_state"] = "disconnected"
        mic["recording"]["state"] = "stopped"

        assert self._reasons(example) == ["microphone_not_connected"]

    def test_missing_microphone_reports_microphone_missing_reason(
        self, example: dict[str, Any]
    ) -> None:
        """mic2 R4: missing_count > 0 degrades with microphone_missing; absent field stays as is."""
        example["status"]["state"] = "degraded"
        example["status"]["recording"]["recording_count"] = 0
        example["status"]["recording"]["expected_count"] = 0
        example["status"]["recording"]["missing_count"] = 1
        example["microphones"] = []

        assert self._reasons(example) == ["microphone_missing"]
        assert _state(example) == "degraded"

        # Even if status.state were "ok", missing_count > 0 still degrades via shared core rule.
        example["status"]["state"] = "ok"
        assert self._reasons(example) == ["microphone_missing"]
        assert _state(example) == "degraded"

        # missing_count == 0 produces no microphone_missing reason.
        example["status"]["recording"]["missing_count"] = 0
        assert self._reasons(example) == []
        assert _state(example) == "ok"

    def test_older_report_without_missing_count_is_judged_as_before(
        self, example: dict[str, Any]
    ) -> None:
        """mic2 R4/D4: reports omitting missing_count keep existing judgement."""
        example["status"]["recording"].pop("missing_count", None)
        example["status"]["recording"]["recording_count"] = 0
        example["status"]["recording"]["expected_count"] = 0
        example["microphones"] = []
        example["status"]["state"] = "ok"
        assert self._reasons(example) == []
        assert _state(example) == "ok"

        example["status"]["state"] = "degraded"
        assert self._reasons(example) == ["station_degraded"]
        assert _state(example) == "degraded"

    def test_missing_microphone_combines_with_disconnected_and_is_outranked_by_error(
        self, example: dict[str, Any]
    ) -> None:
        example["status"]["recording"]["missing_count"] = 1
        example["microphones"][1]["connection_state"] = "disconnected"
        example["microphones"][1]["recording"]["state"] = "stopped"
        assert self._reasons(example) == ["microphone_not_connected", "microphone_missing"]
        assert _state(example) == "degraded"

        example["microphones"][0]["recording"]["state"] = "failed"
        assert _state(example) == "error"


@pytest.mark.unit
class TestStalledMicrophones:
    def test_not_stalled_one_second_before_the_period(self, example: dict[str, Any]) -> None:
        _stall(example["microphones"][0], example["sent_at"], minutes=15 - 1 / 60)
        assert stalled_microphones(StationReport.model_validate(example), STALLED_AFTER) == []

    def test_stalled_at_the_period(self, example: dict[str, Any]) -> None:
        _stall(example["microphones"][0], example["sent_at"], minutes=15)
        stalled = stalled_microphones(StationReport.model_validate(example), STALLED_AFTER)
        assert [str(microphone.id) for microphone in stalled] == [example["microphones"][0]["id"]]

    def test_two_microphones_stall_separately(self, example: dict[str, Any]) -> None:
        for microphone in example["microphones"]:
            _stall(microphone, example["sent_at"], minutes=20)
        report = StationReport.model_validate(example)
        assert len(stalled_microphones(report, STALLED_AFTER)) == 2

    def test_a_microphone_that_never_recorded_is_not_judged(self, example: dict[str, Any]) -> None:
        example["microphones"][0]["recording"]["last_segment_at"] = None
        assert stalled_microphones(StationReport.model_validate(example), STALLED_AFTER) == []

    def test_nothing_is_judged_without_the_microphones(self, example: dict[str, Any]) -> None:
        example["microphones"] = None
        assert stalled_microphones(StationReport.model_validate(example), STALLED_AFTER) == []

    def test_only_the_first_microphones_that_should_record_are_judged(
        self, example: dict[str, Any]
    ) -> None:
        """A station lists every microphone it has seen; more are taken, not judged (S2)."""
        first = example["microphones"][0]
        ignored = copy.deepcopy(first) | {"id": str(uuid.uuid4()), "enabled": False}
        microphones = [ignored]
        for _ in range(JUDGED_MICROPHONES + 8):
            microphone = copy.deepcopy(first) | {"id": str(uuid.uuid4())}
            _stall(microphone, example["sent_at"], minutes=20)
            microphones.append(microphone)
        example["microphones"] = microphones
        report = StationReport.model_validate(example)

        judged = judged_microphones(report)
        stalled = stalled_microphones(report, STALLED_AFTER)

        expected = [microphone["id"] for microphone in microphones[1 : JUDGED_MICROPHONES + 1]]
        assert [str(microphone.id) for microphone in judged] == expected
        assert [str(microphone.id) for microphone in stalled] == expected

    def test_the_stations_clock_decides_not_the_servers(self, example: dict[str, Any]) -> None:
        """A station whose clock is a day off has not stalled for it."""
        shift = timedelta(days=1)
        for key in ("sent_at",):
            example[key] = (datetime.fromisoformat(example[key]) + shift).isoformat()
        for microphone in example["microphones"]:
            _stall(microphone, example["sent_at"], minutes=1)
        assert stalled_microphones(StationReport.model_validate(example), STALLED_AFTER) == []


@pytest.mark.unit
class TestSilenceRule:
    PERIOD = timedelta(minutes=15)
    LONG_AGO = T0 - timedelta(days=1)

    def _rule(self, now: datetime, since: datetime | None = None) -> SilenceRule:
        return SilenceRule.at(now, listening_since=since or self.LONG_AGO, silent_after=self.PERIOD)

    def test_not_silent_one_second_before_the_period(self) -> None:
        rule = self._rule(T0 + self.PERIOD - timedelta(seconds=1))
        assert rule.judge(T0) is False

    def test_silent_at_the_period(self) -> None:
        rule = self._rule(T0 + self.PERIOD)
        assert rule.judge(T0) is True

    def test_the_servers_own_outage_is_not_a_stations_silence(self) -> None:
        """After a start the server cannot tell for one period, then it can."""
        started = T0 + timedelta(hours=3)
        early = self._rule(started + self.PERIOD - timedelta(seconds=1), started)
        on_time = self._rule(started + self.PERIOD, started)
        assert (early.listened, early.judge(T0)) == (False, None)
        assert (on_time.listened, on_time.judge(T0)) == (True, True)

    def test_a_report_after_the_start_is_judged_at_once(self) -> None:
        started = T0 + timedelta(hours=3)
        rule = self._rule(started + timedelta(minutes=2), started)
        assert rule.judge(started + timedelta(minutes=1)) is False

    def test_while_the_server_cannot_tell_the_alert_from_before_the_restart_holds(self) -> None:
        started = T0 + timedelta(hours=3)
        rule = self._rule(started + timedelta(minutes=2), started)
        assert rule.shown(T0, alerted=True) is True
        assert rule.shown(T0, alerted=False) is False

    def test_once_the_server_can_tell_the_alert_does_not_matter(self) -> None:
        rule = self._rule(T0 + self.PERIOD)
        assert rule.shown(T0, alerted=False) is True
        assert rule.shown(T0 + timedelta(seconds=1), alerted=True) is False
