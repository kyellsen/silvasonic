"""The forwarder passes a structlog line's other keys on as ``fields``, within limits.

Every value of ``fields`` is at most ``MAX_FIELD_BYTES`` as JSON, the payload
at most ``MAX_PAYLOAD_BYTES``, and no line, however it is made, stops the
forwarder.
"""

from __future__ import annotations

import json
import math
from typing import Any

import pytest
from silvasonic.controller.log_forwarder import (
    MAX_FIELD_BYTES,
    MAX_PAYLOAD_BYTES,
    _parse_log_line,
    encode_line,
    encode_payload,
)
from silvasonic.core.schemas.logs import LogPayload

ROUTING = {
    "service": "recorder",
    "instance_id": "mic-1",
    "container_name": "silvasonic-recorder-mic-1",
}


def _published(line: str | dict[str, Any]) -> dict[str, Any]:
    raw = line if isinstance(line, str) else json.dumps(line)
    text = encode_line(raw, **ROUTING)
    assert len(text) <= MAX_PAYLOAD_BYTES
    published = json.loads(text)
    LogPayload.model_validate(published)  # what every reader relies on
    return published


def _structlog(**extra: Any) -> dict[str, Any]:
    return {
        "event": "segment.written",
        "level": "info",
        "timestamp": "2026-12-06T10:00:00Z",
        "logger": "silvasonic.recorder.writer",
        "service": "recorder",
        **extra,
    }


@pytest.mark.unit
class TestFields:
    def test_the_other_keys_become_fields(self) -> None:
        """Everything beside event, level, timestamp, service and logger."""
        published = _published(_structlog(path="raw/a.wav", duration_s=10.0, nested={"a": [1, 2]}))
        assert published["message"] == "segment.written"
        assert published["level"] == "info"
        assert published["logger"] == "silvasonic.recorder.writer"
        assert published["service"] == "recorder"  # the label's, not the line's
        assert published["fields"] == {
            "path": "raw/a.wav",
            "duration_s": 10.0,
            "nested": {"a": [1, 2]},
        }

    def test_the_exception_is_a_field(self) -> None:
        """The JSON traceback of structlog (``exception``) travels as structure."""
        exception = [{"exc_type": "ValueError", "exc_value": "bad", "frames": [{"lineno": 3}]}]
        published = _published(_structlog(event="failed", level="error", exception=exception))
        assert published["fields"]["exception"] == exception

    def test_a_line_without_extra_keys_has_no_fields(self) -> None:
        assert "fields" not in _published(_structlog())

    def test_message_without_event_is_the_message_not_a_field(self) -> None:
        published = _published({"message": "hello", "level": "info", "code": 7})
        assert published["message"] == "hello"
        assert published["fields"] == {"code": 7}

    def test_a_small_line_is_serialised_once_as_before(self) -> None:
        """Below the limits the published text is the plain JSON of the payload."""
        raw = json.dumps(_structlog(path="raw/a.wav"))
        payload = _parse_log_line(raw, **ROUTING)
        assert encode_line(raw, **ROUTING) == json.dumps(payload)


@pytest.mark.unit
class TestLimits:
    def test_a_value_above_eight_kib_is_cut_to_text_and_named(self) -> None:
        published = _published(_structlog(big="x" * 20_000, small="ok"))
        big = published["fields"]["big"]
        assert isinstance(big, str)
        assert big.endswith("…")
        assert len(json.dumps(big)) <= MAX_FIELD_BYTES
        assert published["fields"]["small"] == "ok"
        assert published["fields"]["truncated_fields"] == ["big"]

    def test_a_structured_value_above_eight_kib_becomes_its_cut_json(self) -> None:
        published = _published(_structlog(rows=[{"i": i} for i in range(3000)]))
        rows = published["fields"]["rows"]
        assert isinstance(rows, str) and rows.startswith('[{"i": 0}')
        assert len(json.dumps(rows)) <= MAX_FIELD_BYTES

    def test_escapes_do_not_push_a_cut_value_over_the_limit(self) -> None:
        """A text of quotes and controls doubles or sextuples when encoded."""
        published = _published(_structlog(quotes='"' * 20_000, controls="\x01" * 20_000))
        for key in ("quotes", "controls"):
            assert len(json.dumps(published["fields"][key])) <= MAX_FIELD_BYTES

    def test_a_payload_above_32_kib_drops_its_largest_fields(self) -> None:
        values = {f"f{i}": "y" * 7000 for i in range(8)}
        published = _published(_structlog(tiny=1, **values))
        fields = published["fields"]
        assert fields["tiny"] == 1
        assert fields["dropped_fields"]
        assert all(name not in fields for name in fields["dropped_fields"])
        kept = [key for key in values if key in fields]
        assert len(kept) + len(fields["dropped_fields"]) == 8

    def test_a_huge_message_is_cut(self) -> None:
        published = _published(_structlog(event="e" * 100_000))
        assert published["message"].endswith("…")
        assert "message" in published["fields"]["truncated_fields"]


@pytest.mark.unit
class TestNeverFails:
    def test_a_value_without_json_becomes_text(self) -> None:
        """NaN parses, but strict JSON has no NaN: the value goes out as text."""
        published = _published('{"event": "x", "level": "info", "ratio": NaN, "inf": Infinity}')
        assert published["fields"]["ratio"] == "NaN"
        assert published["fields"]["inf"] == "Infinity"

    def test_a_line_nested_too_deep_goes_out_raw(self) -> None:
        published = _published("[" * 100_000 + "]" * 100_000)
        assert published["level"] == "raw"
        assert len(published["message"]) < 100_000

    @pytest.mark.parametrize(
        "line",
        [
            "",
            "not json at all",
            "{",
            "[1, 2, 3]",
            '"just a string"',
            '{"level": {"nested": NaN}, "event": [NaN], "timestamp": Infinity}',
            '{"event": "x", "fields": "not an object"}',
            '{"event": "x", "deep": ' + "[" * 5000 + "]" * 5000 + "}",
            "\x00\x1b[31mred\x1b[0m",
            json.dumps({"event": "x", **{f"k{i}": i for i in range(5000)}}),
        ],
    )
    def test_no_line_raises(self, line: str) -> None:
        _published(line)

    def test_a_payload_that_cannot_be_encoded_still_goes_out(self) -> None:
        """Even an object the JSON encoder refuses: routing and a text."""
        payload = {**ROUTING, "level": "info", "message": object(), "fields": {"x": math.nan}}
        published = json.loads(encode_payload(payload))
        assert published["service"] == "recorder"
        assert isinstance(published["message"], str)
