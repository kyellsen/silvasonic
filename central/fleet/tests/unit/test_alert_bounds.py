"""Unit tests for station alert intake bounds and drop tracking (F4 / A-4)."""

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from silvasonic.core.schemas import api as v1
from silvasonic.fleet.alert_bounds import (
    DROP_LOG_INTERVAL_S,
    MAX_ALERT_CODE_CHARS,
    MAX_ALERT_PARAM_KEY_CHARS,
    MAX_ALERT_PARAM_KEYS,
    MAX_ALERT_PARAM_STR_CHARS,
    MAX_ALERT_PARAMS_BYTES,
    AlertDropTracker,
    alert_bound_violation,
)
from structlog.testing import capture_logs


def _alert(
    *,
    code: str = "storage.critical",
    params: dict[str, Any] | None = None,
    subject: v1.ResourceRef | None = None,
) -> v1.Alert:
    return v1.Alert(
        id=uuid.uuid4(),
        code=code,
        severity="critical",
        state="active",
        subject=subject,
        params={} if params is None else params,
        raised_at=datetime(2027, 1, 1, 6, 30, tzinfo=UTC),
        acknowledged_at=None,
        acknowledged_by=None,
        resolved_at=None,
    )


def _params_of_exact_bytes(target_bytes: int) -> dict[str, Any]:
    params: dict[str, Any] = {f"k{i}": "a" * 220 for i in range(8)}
    base = len(json.dumps(params, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    pad = target_bytes - base - 8
    assert 0 <= pad <= MAX_ALERT_PARAM_STR_CHARS
    params["k8"] = "a" * pad
    assert (
        len(json.dumps(params, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        == target_bytes
    )
    return params


@pytest.mark.unit
class TestAlertBoundViolation:
    @pytest.mark.parametrize(
        ("length", "expected"),
        [
            (MAX_ALERT_CODE_CHARS - 1, None),
            (MAX_ALERT_CODE_CHARS, None),
            (MAX_ALERT_CODE_CHARS + 1, "code_length"),
        ],
    )
    def test_code_length(self, length: int, expected: str | None) -> None:
        code = "a." + "b" * (length - 2)
        assert len(code) == length
        assert alert_bound_violation(_alert(code=code)) == expected

    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            ("storage.critical", None),
            ("a.b", None),
            ("a1_b.c2_d.e3", None),
            ("", "code_pattern"),
            ("nodot", "code_pattern"),
            ("Storage.critical", "code_pattern"),
            ("a.b\n", "code_pattern"),
            ("a..b", "code_pattern"),
            ("a.b-c", "code_pattern"),
        ],
    )
    def test_code_pattern(self, code: str, expected: str | None) -> None:
        assert alert_bound_violation(_alert(code=code)) == expected

    @pytest.mark.parametrize(
        ("count", "expected"),
        [
            (MAX_ALERT_PARAM_KEYS - 1, None),
            (MAX_ALERT_PARAM_KEYS, None),
            (MAX_ALERT_PARAM_KEYS + 1, "params_key_count"),
        ],
    )
    def test_params_key_count(self, count: int, expected: str | None) -> None:
        params = {f"k{i}": i for i in range(count)}
        assert alert_bound_violation(_alert(params=params)) == expected

    @pytest.mark.parametrize(
        ("length", "expected"),
        [
            (MAX_ALERT_PARAM_KEY_CHARS - 1, None),
            (MAX_ALERT_PARAM_KEY_CHARS, None),
            (MAX_ALERT_PARAM_KEY_CHARS + 1, "params_key_length"),
        ],
    )
    def test_params_key_length(self, length: int, expected: str | None) -> None:
        assert alert_bound_violation(_alert(params={"k" * length: 1})) == expected

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("x" * (MAX_ALERT_PARAM_STR_CHARS - 1), None),
            ("x" * MAX_ALERT_PARAM_STR_CHARS, None),
            ("x" * (MAX_ALERT_PARAM_STR_CHARS + 1), "params_value_length"),
            (1, None),
            (1.5, None),
            (True, None),
            (False, None),
            (None, None),
            ([], "params_value_type"),
            ({}, "params_value_type"),
            (float("nan"), "params_value_type"),
            (float("inf"), "params_value_type"),
        ],
    )
    def test_params_values(self, value: Any, expected: str | None) -> None:
        assert alert_bound_violation(_alert(params={"v": value})) == expected

    @pytest.mark.parametrize(
        ("size", "expected"),
        [
            (MAX_ALERT_PARAMS_BYTES - 1, None),
            (MAX_ALERT_PARAMS_BYTES, None),
            (MAX_ALERT_PARAMS_BYTES + 1, "params_size"),
        ],
    )
    def test_params_serialised_size(self, size: int, expected: str | None) -> None:
        assert alert_bound_violation(_alert(params=_params_of_exact_bytes(size))) == expected

    @pytest.mark.parametrize(
        ("subject", "expected"),
        [
            (v1.ResourceRef(type="m" * 63, id="i" * 127), None),
            (v1.ResourceRef(type="m" * 64, id="i" * 128), None),
            (v1.ResourceRef(type="m" * 65, id="ok"), "subject_length"),
            (v1.ResourceRef(type="ok", id="i" * 129), "subject_length"),
        ],
    )
    def test_subject_length(self, subject: v1.ResourceRef, expected: str | None) -> None:
        assert alert_bound_violation(_alert(subject=subject)) == expected

    def test_multibyte_utf8_params_are_measured_as_ascii_escaped_json(self) -> None:
        """Review Finding 4: non-ASCII UTF-8 params are bounded by their SQLite ASCII JSON size."""
        at_limit = {"k0": "\U0001f426" * 169 + "a" * 11}
        over_limit = {"k0": "\U0001f426" * 169 + "a" * 12}
        assert (
            len(json.dumps(at_limit, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))
            == MAX_ALERT_PARAMS_BYTES
        )
        assert (
            len(json.dumps(over_limit, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))
            == MAX_ALERT_PARAMS_BYTES + 1
        )
        assert (
            len(json.dumps(over_limit, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            < MAX_ALERT_PARAMS_BYTES
        )

        assert alert_bound_violation(_alert(params=at_limit)) is None
        assert alert_bound_violation(_alert(params=over_limit)) == "params_size"

    @pytest.mark.parametrize(
        ("alert", "expected"),
        [
            (_alert(params={"msg": "\ud800"}), "params_encoding"),
            (_alert(params={"\ud800": "ok"}), "params_encoding"),
            (_alert(subject=v1.ResourceRef(type="m\ud800", id="ok")), "subject_encoding"),
            (_alert(subject=v1.ResourceRef(type="microphone", id="id\udfff")), "subject_encoding"),
        ],
        ids=["param_value", "param_key", "subject_type", "subject_id"],
    )
    def test_lone_utf16_surrogates_are_rejected_without_raising(
        self, alert: v1.Alert, expected: str
    ) -> None:
        """Review Finding 2: lone UTF-16 surrogates return a violation instead of raising."""
        assert alert_bound_violation(alert) == expected


@pytest.mark.unit
class TestAlertDropTracker:
    def test_counts_and_logs_at_most_once_per_hour_per_station(self) -> None:
        tracker = AlertDropTracker()
        s1 = uuid.uuid4()
        s2 = uuid.uuid4()

        with capture_logs() as logs:
            assert tracker.record(s1, ["code_length"], monotonic_now=100.0) is True
            assert tracker.record(s1, ["params_size", "code_pattern"], monotonic_now=160.0) is False
            assert tracker.record(s2, ["code_pattern"], monotonic_now=160.0) is True
            assert (
                tracker.record(s1, ["code_length"], monotonic_now=100.0 + DROP_LOG_INTERVAL_S - 1)
                is False
            )
            assert (
                tracker.record(s1, ["code_length"], monotonic_now=100.0 + DROP_LOG_INTERVAL_S)
                is True
            )

        assert tracker.count(s1) == 5
        assert tracker.count(s2) == 1
        assert (
            len([entry for entry in logs if entry["event"] == "fleet.station_alerts_dropped"]) == 3
        )

        tracker.forget(s1)
        assert tracker.count(s1) == 0
