"""What the read routes make of stored rows, without a server."""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from silvasonic.fleet import models
from silvasonic.fleet.reports import timezone_of
from silvasonic.fleet.routes.alerts import alert_of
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


@pytest.mark.unit
class TestReportProtocolVersion:
    """Fleet server report intake checks ``protocol_version`` (accepts N and N - 1)."""

    @staticmethod
    def _minimal_report_doc(protocol_version: int | None = None) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "sent_at": "2027-01-01T06:30:00Z",
            "station": {
                "id": str(uuid.uuid4()),
                "name": "Test Station",
                "location": None,
                "timezone": "UTC",
                "language": "en",
                "software": {"version": "0.9.6", "api_version": "1.0.0-draft.1"},
                "hardware": {"model": None, "architecture": "aarch64", "serial_number": None},
                "created_at": "2026-12-01T00:00:00Z",
            },
            "status": None,
            "microphones": None,
            "storage": None,
            "detection_timeline": None,
            "dropped_count": 0,
        }
        if protocol_version is not None:
            doc["protocol_version"] = protocol_version
        return doc

    def test_refuses_higher_protocol_version_with_422(self) -> None:
        import json

        from silvasonic.apikit.problems import ApiError
        from silvasonic.fleet.routes.reports import parse_report

        body = json.dumps(self._minimal_report_doc(protocol_version=2)).encode("utf-8")
        with pytest.raises(ApiError) as exc_info:
            parse_report(body)

        err = exc_info.value
        assert err.status == 422
        assert err.detail is not None and "protocol_version" in err.detail
        assert any(
            fe.pointer == "/protocol_version" and fe.code == "not_supported" for fe in err.errors
        )

    def test_refuses_higher_protocol_version_even_with_future_shape(self) -> None:
        import json

        from silvasonic.apikit.problems import ApiError
        from silvasonic.fleet.routes.reports import parse_report

        body = json.dumps({"protocol_version": 2, "future_envelope": True}).encode("utf-8")
        with pytest.raises(ApiError) as exc_info:
            parse_report(body)

        err = exc_info.value
        assert err.status == 422
        assert any(
            fe.pointer == "/protocol_version" and fe.code == "not_supported" for fe in err.errors
        )

    def test_accepts_current_and_previous_protocol_versions(self) -> None:
        import json

        from silvasonic.apikit.problems import ApiError
        from silvasonic.fleet.routes.reports import parse_report

        # At N = 2, the server accepts 2 (N) and 1 (N - 1), and refuses 3 (> N).
        for accepted_version in (None, 1, 2):
            body = json.dumps(self._minimal_report_doc(protocol_version=accepted_version)).encode()
            report, _ = parse_report(body, current_protocol_version=2)
            assert report.protocol_version == (accepted_version or 1)

        with pytest.raises(ApiError) as too_new:
            parse_report(
                json.dumps(self._minimal_report_doc(protocol_version=3)).encode(),
                current_protocol_version=2,
            )
        assert too_new.value.status == 422

        # At N = 3, the server accepts 3 and 2, and refuses 1 (< N - 1) and 4 (> N).
        for accepted_version in (2, 3):
            body = json.dumps(self._minimal_report_doc(protocol_version=accepted_version)).encode()
            report, _ = parse_report(body, current_protocol_version=3)
            assert report.protocol_version == accepted_version

        for refused_version in (1, 4):
            with pytest.raises(ApiError) as exc_info:
                parse_report(
                    json.dumps(self._minimal_report_doc(protocol_version=refused_version)).encode(),
                    current_protocol_version=3,
                )
            assert exc_info.value.status == 422
            assert any(
                fe.pointer == "/protocol_version" and fe.code == "not_supported"
                for fe in exc_info.value.errors
            )

    @pytest.mark.parametrize(
        "bad_version", ["\u00b2", "9" * 5000], ids=["superscript", "5000-digits"]
    )
    def test_a_digit_string_that_is_no_integer_is_refused_and_does_not_crash(
        self, bad_version: str
    ) -> None:
        import json

        from silvasonic.apikit.problems import ApiError
        from silvasonic.fleet.routes.reports import parse_report

        doc = self._minimal_report_doc()
        doc["protocol_version"] = bad_version
        with pytest.raises(ApiError) as exc_info:
            parse_report(json.dumps(doc).encode("utf-8"))

        assert exc_info.value.status == 422
        assert any(fe.pointer == "/protocol_version" for fe in exc_info.value.errors)

    @pytest.mark.parametrize("bad_version", [2.0, "2", 7.0, "2.0", "+2"])
    def test_refuses_coercible_spellings_of_unsupported_protocol_version(
        self, bad_version: Any
    ) -> None:
        import json

        from silvasonic.apikit.problems import ApiError
        from silvasonic.fleet.routes.reports import parse_report

        doc = self._minimal_report_doc()
        doc["protocol_version"] = bad_version
        body = json.dumps(doc).encode("utf-8")

        with pytest.raises(ApiError) as exc_info:
            parse_report(body)

        err = exc_info.value
        assert err.status == 422
        assert any(
            fe.pointer == "/protocol_version" and fe.code == "not_supported" for fe in err.errors
        )
