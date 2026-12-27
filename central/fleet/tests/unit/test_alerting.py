"""What is wrong with a station, from its stored row and a set clock (ADR-0047 §2.6)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from silvasonic.core.schemas.alerts import AlertCode
from silvasonic.fleet import models
from silvasonic.fleet.alerting import (
    CLEARED,
    NOT_EXPECTED,
    RECORDING,
    REPORTED,
    Changes,
    Verdict,
    read_report,
    resolution_of,
    timestamp,
    verdict_of,
)
from silvasonic.fleet.judgement import SilenceRule

PERIOD = timedelta(minutes=15)
SILENT = AlertCode.STATION_SILENT.value
STALLED = AlertCode.RECORDING_STALLED.value
DUPLICATE = AlertCode.STATION_DUPLICATE.value


def _station(
    document: dict[str, Any] | None,
    *,
    last_report_at: datetime | None,
    lifecycle: str = "reporting",
    board_serial: str | None = None,
    previous_board_serial: str | None = None,
    board_serial_changed_at: datetime | None = None,
    duplicate_seen_at: datetime | None = None,
) -> models.Station:
    station_id = (
        uuid.UUID(document["station"]["id"])
        if document is not None
        else uuid.UUID("0193a000-0000-7000-8000-000000000001")
    )
    name = document["station"]["name"] if document is not None else "Bench One"
    return models.Station(
        id=station_id,
        name=name,
        first_report_at=last_report_at,
        last_report_at=last_report_at,
        last_sent_at=datetime.fromisoformat(document["sent_at"]) if document is not None else None,
        clock_offset_s=0.0 if document is not None else None,
        report_state="ok" if document is not None else None,
        report=document,
        lifecycle=lifecycle,
        board_serial=board_serial,
        previous_board_serial=previous_board_serial,
        board_serial_changed_at=board_serial_changed_at,
        duplicate_seen_at=duplicate_seen_at,
    )


def _stall(microphone: dict[str, Any], sent_at: str, minutes: float) -> str:
    last = datetime.fromisoformat(sent_at) - timedelta(minutes=minutes)
    microphone["recording"]["last_segment_at"] = timestamp(last)
    return timestamp(last)


def _verdict(
    document: dict[str, Any], *, age: timedelta = timedelta(0), listened: bool = True
) -> Verdict:
    """The verdict ``age`` after the report arrived."""
    arrived = datetime(2027, 1, 1, 6, 30, 2, tzinfo=UTC)
    now = arrived + age
    station = _station(document, last_report_at=arrived)
    since = arrived - timedelta(days=1) if listened else now
    rule = SilenceRule.at(now, listening_since=since, silent_after=PERIOD)
    return verdict_of(station, read_report(station), rule=rule, stalled_after=PERIOD, now=now)


@pytest.mark.unit
class TestVerdict:
    def test_verdict_of_requires_now_argument(self, example: dict[str, Any]) -> None:
        """R7: omitting ``now`` raises TypeError instead of falling back to ``rule.cutoff``."""
        arrived = datetime(2027, 1, 1, 6, 30, 2, tzinfo=UTC)
        station = _station(example, last_report_at=arrived)
        rule = SilenceRule.at(
            arrived, listening_since=arrived - timedelta(days=1), silent_after=PERIOD
        )
        with pytest.raises(TypeError):
            cast(Any, verdict_of)(station, read_report(station), rule=rule, stalled_after=PERIOD)

    def test_the_verdict_is_the_same_without_a_stored_report(self, example: dict[str, Any]) -> None:
        arrived = datetime(2027, 1, 1, 6, 30, 2, tzinfo=UTC)
        station = _station(None, last_report_at=None, lifecycle="prepared")
        rule = SilenceRule.at(
            arrived + timedelta(hours=2),
            listening_since=arrived - timedelta(days=1),
            silent_after=PERIOD,
        )
        verdict = verdict_of(
            station,
            read_report(station),
            rule=rule,
            stalled_after=PERIOD,
            now=arrived + timedelta(hours=2),
        )
        assert verdict.conditions == []
        assert verdict.unknown == frozenset()

    @pytest.mark.parametrize("lifecycle", ["prepared", "delivered"])
    def test_prepared_and_delivered_stations_are_never_judged_silent(
        self, example: dict[str, Any], lifecycle: str
    ) -> None:
        arrived = datetime(2027, 1, 1, 6, 30, 2, tzinfo=UTC)
        now = arrived + timedelta(hours=3)
        station = _station(example, last_report_at=arrived, lifecycle=lifecycle)
        rule = SilenceRule.at(now, listening_since=arrived - timedelta(days=1), silent_after=PERIOD)

        verdict = verdict_of(
            station, read_report(station), rule=rule, stalled_after=PERIOD, now=now
        )

        assert [c.code for c in verdict.conditions] == []
        assert SILENT not in verdict.unknown

    def test_retired_station_produces_no_conditions_and_no_unknowns(
        self, example: dict[str, Any]
    ) -> None:
        arrived = datetime(2027, 1, 1, 6, 30, 2, tzinfo=UTC)
        now = arrived + timedelta(hours=3)
        _stall(example["microphones"][0], example["sent_at"], minutes=20)
        station = _station(
            example,
            last_report_at=arrived,
            lifecycle="retired",
            board_serial="SN-A",
            previous_board_serial="SN-B",
            board_serial_changed_at=arrived,
            duplicate_seen_at=arrived,
        )
        rule = SilenceRule.at(now, listening_since=arrived - timedelta(days=1), silent_after=PERIOD)

        verdict = verdict_of(
            station, read_report(station), rule=rule, stalled_after=PERIOD, now=now
        )

        assert verdict == Verdict()

    def test_station_duplicate_condition_follows_15_minute_flip_window(
        self, example: dict[str, Any]
    ) -> None:
        arrived = datetime(2027, 1, 1, 6, 30, 2, tzinfo=UTC)
        station = _station(
            example,
            last_report_at=arrived,
            lifecycle="reporting",
            board_serial="10000000aaaa1111",
            previous_board_serial="10000000bbbb2222",
            board_serial_changed_at=arrived,
            duplicate_seen_at=arrived,
        )
        rule = SilenceRule.at(
            arrived + timedelta(minutes=14, seconds=59),
            listening_since=arrived - timedelta(days=1),
            silent_after=PERIOD,
        )
        active = verdict_of(
            station,
            read_report(station),
            rule=rule,
            stalled_after=PERIOD,
            now=arrived + timedelta(minutes=14, seconds=59),
        )
        [cond] = [c for c in active.conditions if c.code is AlertCode.STATION_DUPLICATE]
        assert cond.subject_id is None
        assert cond.params["board_serial"] == "10000000aaaa1111"
        assert cond.params["previous_board_serial"] == "10000000bbbb2222"

        expired_at = arrived + timedelta(minutes=15)
        expired_rule = SilenceRule.at(
            expired_at, listening_since=arrived - timedelta(days=1), silent_after=PERIOD
        )
        after = verdict_of(
            station,
            read_report(station),
            rule=expired_rule,
            stalled_after=PERIOD,
            now=expired_at,
        )
        assert [c for c in after.conditions if c.code is AlertCode.STATION_DUPLICATE] == []

    def test_a_station_that_just_reported_has_nothing_wrong(self, example: dict[str, Any]) -> None:
        verdict = _verdict(example)
        assert (verdict.conditions, verdict.unknown) == ([], frozenset())

    def test_not_silent_one_second_before_the_period(self, example: dict[str, Any]) -> None:
        assert _verdict(example, age=PERIOD - timedelta(seconds=1)).conditions == []

    def test_silent_at_the_period(self, example: dict[str, Any]) -> None:
        [condition] = _verdict(example, age=PERIOD).conditions

        assert (condition.code, condition.subject_id) == (AlertCode.STATION_SILENT, None)
        assert condition.params == {"last_report_at": "2027-01-01T06:30:02Z"}

    def test_nothing_is_judged_silent_before_the_server_listened_for_one_period(
        self, example: dict[str, Any]
    ) -> None:
        verdict = _verdict(example, age=timedelta(hours=3), listened=False)

        assert verdict.conditions == []
        assert verdict.unknown == {SILENT}

    def test_a_stalled_microphone_on_a_reporting_station_is_a_condition(
        self, example: dict[str, Any]
    ) -> None:
        since = _stall(example["microphones"][0], example["sent_at"], minutes=15)

        [condition] = _verdict(example).conditions

        assert condition.code is AlertCode.RECORDING_STALLED
        assert condition.subject_id == example["microphones"][0]["id"]
        assert condition.params == {
            "microphone_name": example["microphones"][0]["name"],
            "last_segment_at": since,
        }

    def test_a_stall_keeps_the_microphones_name_short(self, example: dict[str, Any]) -> None:
        """An alert is kept for good: a long name would fill the disk (review S3)."""
        example["microphones"][0]["name"] = "Mic\u202e " + "y" * 250_000
        _stall(example["microphones"][0], example["sent_at"], minutes=15)

        [condition] = _verdict(example).conditions

        assert condition.params["microphone_name"] == "Mic " + "y" * 75 + "…"

    def test_a_microphone_is_not_stalled_one_second_before_the_period(
        self, example: dict[str, Any]
    ) -> None:
        _stall(example["microphones"][0], example["sent_at"], minutes=15 - 1 / 60)
        assert _verdict(example).conditions == []

    def test_two_microphones_stall_separately(self, example: dict[str, Any]) -> None:
        for microphone in example["microphones"]:
            _stall(microphone, example["sent_at"], minutes=20)

        conditions = _verdict(example).conditions

        assert {condition.key for condition in conditions} == {
            (STALLED, microphone["id"]) for microphone in example["microphones"]
        }

    @pytest.mark.parametrize(
        "change",
        [{"enabled": False}, {"enrollment_state": "pending"}, {"enrollment_state": "ignored"}],
    )
    def test_a_disabled_or_unenrolled_microphone_never_stalls(
        self, example: dict[str, Any], change: dict[str, Any]
    ) -> None:
        example["microphones"][0].update(change)
        _stall(example["microphones"][0], example["sent_at"], minutes=60 * 24)

        assert _verdict(example).conditions == []

    def test_a_stall_stands_while_the_station_is_silent(self, example: dict[str, Any]) -> None:
        """The report said it; nothing newer says otherwise."""
        _stall(example["microphones"][0], example["sent_at"], minutes=20)

        conditions = _verdict(example, age=timedelta(hours=2)).conditions

        assert sorted(str(condition.code) for condition in conditions) == [STALLED, SILENT]

    def test_without_the_microphones_a_stall_cannot_be_told(self, example: dict[str, Any]) -> None:
        example["microphones"] = None

        verdict = _verdict(example)

        assert verdict.conditions == []
        assert verdict.unknown == {STALLED}

    def test_a_report_the_server_can_no_longer_read_is_not_judged_for_stalls(
        self, example: dict[str, Any]
    ) -> None:
        example["microphones"][0].pop("recording")

        verdict = _verdict(example, age=PERIOD)

        assert [condition.code for condition in verdict.conditions] == [AlertCode.STATION_SILENT]
        assert verdict.unknown == {STALLED}
        assert verdict.station_alerts_unknown is True

    def test_a_critical_station_alert_is_a_condition_keyed_by_alert_id(
        self, example: dict[str, Any]
    ) -> None:
        alert_id = uuid.uuid5(uuid.NAMESPACE_DNS, "storage-critical")
        example["alerts"] = [
            {
                "id": str(alert_id),
                "code": "storage.critical",
                "severity": "critical",
                "state": "active",
                "subject": None,
                "params": {"used_percent": 92.5},
                "raised_at": "2027-01-01T06:25:00Z",
                "acknowledged_at": None,
                "acknowledged_by": None,
                "resolved_at": None,
            }
        ]

        verdict = _verdict(example)

        assert verdict.station_alerts_unknown is False
        [condition] = verdict.conditions
        assert condition.code == "storage.critical"
        assert condition.severity == "critical"
        assert condition.source_alert_id == alert_id
        assert condition.params == {"used_percent": 92.5}

    def test_a_warning_station_alert_raises_nothing(self, example: dict[str, Any]) -> None:
        example["alerts"] = [
            {
                "id": str(uuid.uuid4()),
                "code": "storage.warning",
                "severity": "warning",
                "state": "active",
                "subject": None,
                "params": {"used_percent": 75.0},
                "raised_at": "2027-01-01T06:25:00Z",
                "acknowledged_at": None,
                "acknowledged_by": None,
                "resolved_at": None,
            },
            {
                "id": str(uuid.uuid4()),
                "code": "clock.unsynced",
                "severity": "info",
                "state": "active",
                "subject": None,
                "params": {},
                "raised_at": "2027-01-01T06:25:00Z",
                "acknowledged_at": None,
                "acknowledged_by": None,
                "resolved_at": None,
            },
        ]

        assert _verdict(example).conditions == []

    def test_an_unknown_critical_code_is_handled_by_severity_alone(
        self, example: dict[str, Any]
    ) -> None:
        alert_id = uuid.uuid4()
        example["alerts"] = [
            {
                "id": str(alert_id),
                "code": "power.battery_empty",
                "severity": "critical",
                "state": "active",
                "subject": {"type": "battery", "id": "main"},
                "params": {"voltage": 10.2},
                "raised_at": "2027-01-01T06:25:00Z",
                "acknowledged_at": None,
                "acknowledged_by": None,
                "resolved_at": None,
            }
        ]

        [condition] = _verdict(example).conditions

        assert condition.code == "power.battery_empty"
        assert condition.subject_type == "battery"
        assert condition.subject_id == "main"
        assert condition.source_alert_id == alert_id

    def test_station_alerts_missing_marks_them_unknown(self, example: dict[str, Any]) -> None:
        example["alerts"] = None

        verdict = _verdict(example)

        assert verdict.conditions == []
        assert verdict.station_alerts_unknown is True

    def test_station_recording_stalled_alert_is_forwarded_and_unified_with_fleet_judgement(
        self, example: dict[str, Any]
    ) -> None:
        """Station and fleet recording.stalled for one microphone are one condition (F2 / A-2)."""
        mic = example["microphones"][0]
        mic["recording"]["last_segment_at"] = None
        mic["recording"]["state"] = "failed"
        example["alerts"] = [
            {
                "id": str(uuid.uuid4()),
                "code": "recording.stalled",
                "severity": "critical",
                "state": "active",
                "subject": {"type": "microphone", "id": mic["id"]},
                "params": {"reason": "failed"},
                "raised_at": "2027-01-01T06:25:00Z",
                "acknowledged_at": None,
                "acknowledged_by": None,
                "resolved_at": None,
            }
        ]

        [station_only] = _verdict(example).conditions
        assert station_only.code is AlertCode.RECORDING_STALLED
        assert station_only.subject_type == "microphone"
        assert station_only.subject_id == mic["id"]
        assert station_only.key == (STALLED, mic["id"])

        # When both witnesses see the same microphone stalled, still one unified condition.
        _stall(mic, example["sent_at"], minutes=20)
        [both] = _verdict(example).conditions
        assert both.code is AlertCode.RECORDING_STALLED
        assert both.subject_id == mic["id"]
        assert both.key == (STALLED, mic["id"])

    def test_never_recorded_mic_strips_station_supplied_last_segment_at(
        self, example: dict[str, Any]
    ) -> None:
        """Round 3 Finding 2: spoofed last_segment_at is cleared when mic never recorded."""
        mic = example["microphones"][0]
        mic["recording"]["last_segment_at"] = None
        mic["recording"]["state"] = "failed"
        example["alerts"] = [
            {
                "id": str(uuid.uuid4()),
                "code": "recording.stalled",
                "severity": "critical",
                "state": "active",
                "subject": {"type": "microphone", "id": mic["id"]},
                "params": {"reason": "failed", "last_segment_at": "1999-01-01T00:00:00Z"},
                "raised_at": "2027-01-01T06:25:00Z",
                "acknowledged_at": None,
                "acknowledged_by": None,
                "resolved_at": None,
            }
        ]

        [condition] = _verdict(example).conditions
        assert "last_segment_at" not in condition.params
        assert condition.params["reason"] == "failed"


def _alert(
    code: str,
    params: dict[str, Any],
    subject_id: str | None = None,
    *,
    absent_since: datetime | None = None,
) -> models.Alert:
    return models.Alert(
        id=uuid.uuid4(),
        station_id=uuid.uuid4(),
        code=code,
        severity="critical",
        subject_type="microphone" if subject_id else None,
        subject_id=subject_id,
        params=params,
        raised_at=datetime(2027, 1, 1, 6, 45, 2, tzinfo=UTC),
        absent_since=absent_since,
    )


@pytest.mark.unit
class TestResolution:
    def test_the_end_of_a_silence_keeps_what_tells_whether_the_station_ran(
        self, example: dict[str, Any]
    ) -> None:
        example["dropped_count"] = 39
        example["status"]["uptime_s"] = 864000
        back = datetime(2027, 1, 1, 7, 10, 2, tzinfo=UTC)
        station = _station(example, last_report_at=back)
        alert = _alert(SILENT, {"last_report_at": "2027-01-01T06:30:02Z"})

        resolution = resolution_of(alert, station, read_report(station))

        assert resolution == {
            "resolution": REPORTED,
            "duration_s": 40 * 60,
            "uptime_s": 864000,
            "dropped_count": 39,
        }

    def test_a_report_without_status_leaves_the_uptime_open(self, example: dict[str, Any]) -> None:
        example["status"] = None
        station = _station(example, last_report_at=datetime(2027, 1, 1, 7, 10, 2, tzinfo=UTC))
        alert = _alert(SILENT, {"last_report_at": "2027-01-01T06:30:02Z"})

        resolution = resolution_of(alert, station, read_report(station))

        assert (resolution["uptime_s"], resolution["duration_s"]) == (None, 2400)

    def test_a_stall_ends_with_a_newer_segment_measured_by_the_stations_clock(
        self, example: dict[str, Any]
    ) -> None:
        microphone = example["microphones"][0]
        station = _station(example, last_report_at=datetime(2027, 1, 3, tzinfo=UTC))
        newest = datetime.fromisoformat(microphone["recording"]["last_segment_at"])
        before = timestamp(newest - timedelta(minutes=50))
        alert = _alert(STALLED, {"last_segment_at": before}, subject_id=microphone["id"])

        resolution = resolution_of(alert, station, read_report(station))

        assert resolution == {"resolution": RECORDING, "duration_s": 50 * 60}

    @pytest.mark.parametrize("change", [{"enabled": False}, {"enrollment_state": "ignored"}])
    def test_a_stall_ends_when_the_microphone_shall_no_longer_record(
        self, example: dict[str, Any], change: dict[str, Any]
    ) -> None:
        microphone = example["microphones"][0]
        microphone.update(change)
        station = _station(example, last_report_at=datetime(2027, 1, 1, 7, tzinfo=UTC))
        alert = _alert(STALLED, {}, subject_id=microphone["id"])

        assert resolution_of(alert, station, read_report(station)) == {"resolution": NOT_EXPECTED}

    def test_a_stall_ends_when_the_microphone_is_gone_from_the_report(
        self, example: dict[str, Any]
    ) -> None:
        station = _station(example, last_report_at=datetime(2027, 1, 1, 7, tzinfo=UTC))
        alert = _alert(STALLED, {}, subject_id=str(uuid.uuid4()))

        assert resolution_of(alert, station, read_report(station)) == {"resolution": NOT_EXPECTED}

    def test_a_stall_resolution_excludes_the_resolve_hold_even_with_clock_offset(
        self, example: dict[str, Any]
    ) -> None:
        """Review Finding 5: continuous reporting during the 10-min hold does not inflate stall."""
        microphone = example["microphones"][0]
        # Station clock is two days behind the server clock; newest segment is 60 min after stall.
        last_report_at = datetime(2027, 1, 3, 7, 10, tzinfo=UTC)
        absent_since = last_report_at - timedelta(minutes=10)
        station = _station(example, last_report_at=last_report_at)
        newest = datetime.fromisoformat(microphone["recording"]["last_segment_at"])
        before = timestamp(newest - timedelta(minutes=60))
        alert = _alert(
            STALLED,
            {"last_segment_at": before},
            subject_id=microphone["id"],
            absent_since=absent_since,
        )

        resolution = resolution_of(alert, station, read_report(station), now=last_report_at)

        # In the fixture, sent_at (06:30:02) is 12 s after newest (06:29:50), so clamping to
        # sent_at - 10 min (06:20:02) gives 50 min 12 s regardless of the 2-day clock offset.
        assert resolution == {"resolution": RECORDING, "duration_s": 50 * 60 + 12}

    def test_cleared_and_never_recorded_alerts_measure_duration_to_absent_since(
        self, example: dict[str, Any]
    ) -> None:
        """Review Finding 5: hold time is excluded for CLEARED and never-recorded stall alerts."""
        microphone = example["microphones"][0]
        absent_since = datetime(2027, 1, 1, 7, 5, 2, tzinfo=UTC)  # 20 min after raised_at
        hold_end = absent_since + timedelta(minutes=10)  # 30 min after raised_at
        station = _station(example, last_report_at=hold_end)

        cleared_alert = _alert("storage.critical", {}, absent_since=absent_since)
        never_recorded_stall = _alert(
            STALLED, {}, subject_id=microphone["id"], absent_since=absent_since
        )

        assert resolution_of(cleared_alert, station, read_report(station), now=hold_end) == {
            "resolution": CLEARED,
            "duration_s": 20 * 60,
        }
        assert resolution_of(never_recorded_stall, station, read_report(station), now=hold_end) == {
            "resolution": RECORDING,
            "duration_s": 20 * 60,
        }

    def test_a_stall_that_writes_one_segment_then_pauses_during_hold_keeps_full_duration(
        self, example: dict[str, Any]
    ) -> None:
        """Round 3 Finding 3: pause after single recovery segment does not subtract hold time."""
        microphone = example["microphones"][0]
        # Stalled 06:10 -> 06:31 (21 min), wrote one segment at 06:31, no newer segment until 06:41.
        recovery_at = datetime(2027, 1, 1, 6, 31, tzinfo=UTC)
        hold_end = recovery_at + timedelta(minutes=10)
        example["sent_at"] = timestamp(hold_end)
        microphone["recording"]["last_segment_at"] = timestamp(recovery_at)
        station = _station(example, last_report_at=hold_end)
        alert = _alert(
            STALLED,
            {"last_segment_at": timestamp(recovery_at - timedelta(minutes=21))},
            subject_id=microphone["id"],
            absent_since=recovery_at,
        )

        resolution = resolution_of(alert, station, read_report(station), now=hold_end)

        assert resolution == {"resolution": RECORDING, "duration_s": 21 * 60}


@pytest.mark.unit
class TestChanges:
    def test_a_pass_that_did_nothing_is_falsy(self) -> None:
        assert not Changes()
        assert Changes(raised=1)
        assert Changes(resolved=1)


@pytest.mark.unit
class TestDampingSettings:
    def test_defaults_and_bounds(self) -> None:
        from pydantic import ValidationError
        from silvasonic.fleet.settings import FleetServerSettings

        defaults = FleetServerSettings()
        assert defaults.ALERT_RESOLVE_HOLD_S == 600
        assert defaults.alert_resolve_hold == timedelta(seconds=600)
        assert defaults.ALERT_CODE_BUDGET_PER_HOUR == 4

        immediate = FleetServerSettings(ALERT_RESOLVE_HOLD_S=0, ALERT_CODE_BUDGET_PER_HOUR=1)
        assert immediate.alert_resolve_hold == timedelta(0)
        assert immediate.ALERT_CODE_BUDGET_PER_HOUR == 1

        with pytest.raises(ValidationError):
            FleetServerSettings(ALERT_RESOLVE_HOLD_S=-1)
        with pytest.raises(ValidationError):
            FleetServerSettings(ALERT_CODE_BUDGET_PER_HOUR=0)


class _RecordingNotifier:
    """In-memory notifier recording every pushed alert message."""

    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def send(self, message: Any) -> None:
        self.sent.append(message)

    def take(self) -> list[Any]:
        items = list(self.sent)
        self.sent.clear()
        return items


class _SettableClock:
    """Deterministic server clock for unit tests."""

    def __init__(self, start: datetime) -> None:
        self.current = start

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current += timedelta(**kwargs)
        return self.current


@pytest.mark.unit
class TestBenchDuplicatePushGating:
    """R8: bench-only duplicates are raised and shown, never pushed on deliver/field report."""

    @staticmethod
    def _report_with_serial(
        example: dict[str, Any],
        *,
        station_id: str,
        name: str,
        sent_at: datetime,
        serial: str,
    ) -> dict[str, Any]:
        import copy

        doc = copy.deepcopy(example)
        doc["id"] = str(uuid.uuid4())
        doc["sent_at"] = timestamp(sent_at)
        doc["station"]["id"] = station_id
        doc["station"]["name"] = name
        doc["station"]["hardware"]["serial_number"] = serial
        for mic in doc.get("microphones") or []:
            if mic.get("recording", {}).get("last_segment_at") is not None:
                mic["recording"]["last_segment_at"] = timestamp(sent_at - timedelta(seconds=12))
        return doc

    async def _run_scenario(
        self,
        tmp_path: Any,
        example: dict[str, Any],
        *,
        judge_on_bench: bool,
        bench_serials: tuple[str, ...],
        field_serials: tuple[str, ...],
        verify_silent_resolve: bool = False,
    ) -> tuple[list[dict[str, Any]], list[Any], list[dict[str, Any]], list[Any]]:
        import httpx
        from silvasonic.fleet.app import FleetServer, admin_app
        from silvasonic.fleet.settings import FleetServerSettings

        tmp_path.mkdir(parents=True, exist_ok=True)
        clock = _SettableClock(datetime(2027, 1, 1, 6, 0, 0, tzinfo=UTC))
        notifier = _RecordingNotifier()
        settings = FleetServerSettings(
            DB_PATH=tmp_path / "fleet.db",
            ADMIN_HOSTNAMES="127.0.0.1,localhost",
        )
        server = FleetServer(settings, clock=clock, notifier=notifier)
        app = admin_app(server)
        csrf = {"X-Silvasonic-Csrf": "1"}
        station_id = str(uuid.uuid4())
        name = "Bench Dup"
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1"
            ) as client:
                reg = await client.put(
                    f"/api/v1/stations/{station_id}",
                    json={"name": name, "group": "bench"},
                    headers=csrf,
                )
                assert reg.status_code == 201, reg.text
                tok = await client.post(
                    "/api/v1/station-tokens",
                    json={"name": name, "station_id": station_id},
                    headers=csrf,
                )
                assert tok.status_code == 201, tok.text
                headers = {"Authorization": f"Bearer {tok.json()['token']}"}

                for serial in bench_serials:
                    clock.advance(minutes=1)
                    body = self._report_with_serial(
                        example,
                        station_id=station_id,
                        name=name,
                        sent_at=clock(),
                        serial=serial,
                    )
                    resp = await client.post("/api/v1/reports", json=body, headers=headers)
                    assert resp.status_code == 204, resp.text

                bench_alerts: list[dict[str, Any]] = []
                bench_pushes: list[Any] = []
                if judge_on_bench:
                    await server.watch.run_once()
                    bench_alerts = (await client.get("/api/v1/alerts")).json()["items"]
                    bench_pushes = notifier.take()

                # Switch off for 6 minutes (> 5-minute quiet guard) and deliver.
                clock.advance(minutes=6)
                delivered = await client.patch(
                    f"/api/v1/stations/{station_id}",
                    json={"lifecycle": "delivered"},
                    headers=csrf,
                )
                assert delivered.status_code == 200, delivered.text
                await server.watch.run_once()
                bench_pushes.extend(notifier.take())

                # First field report(s) arrive within 15 minutes of the bench flip.
                for serial in field_serials:
                    clock.advance(minutes=1)
                    body = self._report_with_serial(
                        example,
                        station_id=station_id,
                        name=name,
                        sent_at=clock(),
                        serial=serial,
                    )
                    resp = await client.post("/api/v1/reports", json=body, headers=headers)
                    assert resp.status_code == 204, resp.text
                    await server.watch.run_once()

                field_alerts = (await client.get("/api/v1/alerts")).json()["items"]
                field_pushes = notifier.take()
                if verify_silent_resolve:
                    # Keep the single field device reporting through the 15m flip window + 10m
                    # resolve hold; the duplicate alert resolves quietly with zero pushes.
                    for _ in range(2):
                        clock.advance(minutes=13)
                        keepalive = self._report_with_serial(
                            example,
                            station_id=station_id,
                            name=name,
                            sent_at=clock(),
                            serial=field_serials[-1],
                        )
                        resp = await client.post("/api/v1/reports", json=keepalive, headers=headers)
                        assert resp.status_code == 204, resp.text
                        await server.watch.run_once()
                    resolved_alerts = (await client.get("/api/v1/alerts")).json()["items"]
                    assert [(a["code"], a["state"]) for a in resolved_alerts] == [
                        (DUPLICATE, "resolved")
                    ]
                    assert notifier.take() == []
                return bench_alerts, bench_pushes, field_alerts, field_pushes
        finally:
            await server._engine.dispose()
            await server._reader.dispose()

    @pytest.mark.parametrize("judge_on_bench", [True, False], ids=["judged_on_bench", "unjudged"])
    async def test_bench_duplicate_is_shown_but_not_pushed_on_deliver_or_field_report(
        self, tmp_path: Any, example: dict[str, Any], judge_on_bench: bool
    ) -> None:
        """R8: bench duplicate never sends a push when delivered or on first field report."""
        bench_alerts, bench_pushes, field_alerts, field_pushes = await self._run_scenario(
            tmp_path,
            example,
            judge_on_bench=judge_on_bench,
            bench_serials=("SER-A", "SER-B", "SER-A"),
            field_serials=("SER-A",),
            verify_silent_resolve=True,
        )
        if judge_on_bench:
            assert [(a["code"], a["state"]) for a in bench_alerts] == [
                (DUPLICATE, "active"),
            ]
        assert bench_pushes == []
        assert [(a["code"], a["state"]) for a in field_alerts] == [(DUPLICATE, "active")]
        assert field_pushes == [], f"bench duplicate was pushed after field report: {field_pushes}"

    async def test_bench_flip_ending_on_other_board_does_not_push_on_single_field_device(
        self, tmp_path: Any, example: dict[str, Any]
    ) -> None:
        """R8: bench A->B->A->B then only A in field does not push; B joining in field pushes."""
        _ba, bench_pushes, alerts_one, pushes_one = await self._run_scenario(
            tmp_path / "one",
            example,
            judge_on_bench=True,
            bench_serials=("SER-A", "SER-B", "SER-A", "SER-B"),
            field_serials=("SER-A",),
        )
        assert bench_pushes == []
        assert [(a["code"], a["state"]) for a in alerts_one] == [(DUPLICATE, "active")]
        assert pushes_one == [], f"single field device pushed bench duplicate: {pushes_one}"

        _ba2, bench_pushes2, alerts_two, pushes_two = await self._run_scenario(
            tmp_path / "two",
            example,
            judge_on_bench=True,
            bench_serials=("SER-A", "SER-B", "SER-A", "SER-B"),
            field_serials=("SER-A", "SER-B"),
        )
        assert bench_pushes2 == []
        assert [(a["code"], a["state"]) for a in alerts_two] == [(DUPLICATE, "active")]
        assert len(pushes_two) == 1
        assert pushes_two[0].urgent is True

    async def test_duplicate_seen_again_after_first_field_report_is_pushed(
        self, tmp_path: Any, example: dict[str, Any]
    ) -> None:
        """R8: a duplicate seen after entering reporting still pushes immediately."""
        bench_alerts, bench_pushes, field_alerts, field_pushes = await self._run_scenario(
            tmp_path,
            example,
            judge_on_bench=True,
            bench_serials=("SER-A", "SER-B", "SER-A"),
            field_serials=("SER-A", "SER-B", "SER-A"),
        )
        assert [(a["code"], a["state"]) for a in bench_alerts] == [(DUPLICATE, "active")]
        assert bench_pushes == []
        assert [(a["code"], a["state"]) for a in field_alerts] == [(DUPLICATE, "active")]
        assert len(field_pushes) == 1
        assert field_pushes[0].urgent is True
