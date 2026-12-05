"""What the read routes make of stored rows, without a server."""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from silvasonic.fleet import models
from silvasonic.fleet.routes.alerts import alert_of
from silvasonic.fleet.routes.stations import timezone_of
from silvasonic.fleet.routes.tokens import token_of

T0 = datetime(2027, 1, 1, 6, 30, tzinfo=UTC)


def _alert(**fields: Any) -> models.Alert:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "station_id": uuid.uuid4(),
        "code": "station.silent",
        "severity": "critical",
        "params": {},
        "raised_at": T0,
    }
    return models.Alert(**values | fields)


@pytest.mark.unit
class TestAlertOf:
    def test_an_alert_without_an_end_is_active(self) -> None:
        alert = alert_of(_alert())
        assert (alert.state, alert.resolved_at, alert.subject) == ("active", None, None)

    def test_an_alert_with_an_end_is_resolved(self) -> None:
        alert = alert_of(_alert(resolved_at=T0))
        assert (alert.state, alert.resolved_at) == ("resolved", T0)

    def test_the_subject_is_what_the_alert_is_about(self) -> None:
        alert = alert_of(_alert(subject_type="microphone", subject_id="0193-a1"))
        assert alert.subject is not None
        assert (alert.subject.type, alert.subject.id) == ("microphone", "0193-a1")

    def test_nothing_is_acknowledged_in_stage_one(self) -> None:
        alert = alert_of(_alert(resolved_at=T0))
        assert (alert.acknowledged_at, alert.acknowledged_by) == (None, None)


@pytest.mark.unit
class TestTimezoneOf:
    def test_the_timeline_names_the_zone_of_its_days(self) -> None:
        report = {
            "detection_timeline": {"timezone": "Europe/Berlin"},
            "station": {"timezone": "UTC"},
        }
        assert timezone_of(report) == "Europe/Berlin"

    def test_without_the_timeline_the_stations_zone_counts(self) -> None:
        report = {"detection_timeline": None, "station": {"timezone": "Europe/Berlin"}}
        assert timezone_of(report) == "Europe/Berlin"

    def test_a_report_that_names_no_zone_is_read_as_utc(self) -> None:
        assert timezone_of({"station": {}}) == "UTC"
        assert timezone_of({}) == "UTC"


@pytest.mark.unit
class TestTokenOf:
    def test_the_stored_hash_never_leaves(self) -> None:
        stored = models.Token(
            id=uuid.uuid4(),
            name="Garten Nord",
            token_hash="0" * 64,
            token_prefix="sft_9c1e",
            station_id=None,
            created_at=T0,
            last_used_at=None,
        )
        document = token_of(stored).model_dump(mode="json")
        assert set(document) == {
            "id",
            "name",
            "token_prefix",
            "station_id",
            "created_at",
            "last_used_at",
        }
        assert "0" * 64 not in document.values()
