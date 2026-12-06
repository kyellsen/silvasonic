"""The keys a service logged reach ``LogLine.fields``, cleaned at every level."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from silvasonic.api.logs import (
    MAX_EXCEPTION_CHARS,
    MAX_FIELD_CHARS,
    MAX_FIELD_DEPTH,
    MAX_FIELD_ENTRIES,
    LogHub,
    parse_payload,
)
from silvasonic.core.schemas import api as v1

NOW = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)


def _line(fields: Any, **extra: Any) -> v1.LogLine:
    data = json.dumps(
        {
            "service": "recorder",
            "instance_id": "mic-1",
            "container_name": "silvasonic-recorder-mic-1",
            "level": "info",
            "message": "segment.written",
            "timestamp": "2026-12-06T09:59:58Z",
            "fields": fields,
            **extra,
        }
    )
    line = parse_payload(data, NOW)
    assert line is not None
    return line


@pytest.mark.unit
class TestLoggedFields:
    def test_logged_keys_reach_the_line(self) -> None:
        line = _line({"path": "raw/a.wav", "duration_s": 10.0, "ok": True, "n": None})
        assert line.fields["path"] == "raw/a.wav"
        assert line.fields["duration_s"] == 10.0
        assert line.fields["ok"] is True
        assert line.fields["n"] is None
        assert line.fields["service"] == "recorder"

    def test_a_url_with_a_password_in_a_field_is_masked(self) -> None:
        """At any depth, in a value and in a list."""
        url = "redis://user:s3cret@redis:6379/0"
        line = _line({"url": url, "nested": {"targets": [url, {"dsn": url}]}})
        assert line.fields["url"] == "redis://***@redis:6379/0"
        assert line.fields["nested"]["targets"][0] == "redis://***@redis:6379/0"
        assert line.fields["nested"]["targets"][1]["dsn"] == "redis://***@redis:6379/0"
        assert "s3cret" not in line.model_dump_json()

    def test_a_key_that_names_a_secret_masks_its_value(self) -> None:
        line = _line(
            {
                "password": "hunter2",
                "remote": {"db_password": 1234, "auth-token": ["a", "b"], "api_key": {"k": "v"}},
                "token_count": 5,
                "tokenizer": "bpe",
                "missing_secret": None,
                "Authorization": "Basic dXNlcjpwYXNz",
                "session_cookie": "abc",
            }
        )
        assert line.fields["password"] == "***"
        assert line.fields["remote"] == {
            "db_password": "***",
            "auth-token": "***",
            "api_key": "***",
        }
        assert line.fields["token_count"] == "***"  # a word of the key: masked, to be safe
        assert line.fields["tokenizer"] == "bpe"
        assert line.fields["missing_secret"] is None
        assert line.fields["Authorization"] == "***"
        assert line.fields["session_cookie"] == "***"
        dumped = line.model_dump_json()
        assert "hunter2" not in dumped and "1234" not in dumped

    def test_texts_and_keys_lose_control_characters_and_are_cut(self) -> None:
        line = _line({"\x1b[31mnote": "a\x00b‮" + "x" * 5000})
        value = line.fields["note"]
        assert value.startswith("ab")
        assert len(value) == MAX_FIELD_CHARS
        assert value.endswith("…")

    def test_the_exception_keeps_more_text_but_not_without_end(self) -> None:
        frame = "File x.py, line 1\n" * 600  # 10,800 characters, within the 64 KiB payload
        line = _line({"exception": [{"exc_type": "ValueError", "frames": frame}], "other": frame})
        kept = line.fields["exception"][0]["frames"]
        assert MAX_FIELD_CHARS < len(kept) <= MAX_EXCEPTION_CHARS
        assert len(line.fields["other"]) <= MAX_FIELD_CHARS

    def test_depth_and_entries_are_bounded(self) -> None:
        deep: Any = "bottom"
        for _ in range(MAX_FIELD_DEPTH + 3):
            deep = {"d": deep}
        line = _line(
            {"deep": deep, "many": list(range(200)), "wide": {f"k{i}": i for i in range(200)}}
        )
        node = line.fields["deep"]
        for _ in range(MAX_FIELD_DEPTH - 1):
            node = node["d"]
        assert isinstance(node, str), "below the depth limit a value becomes its text"
        assert len(line.fields["many"]) == MAX_FIELD_ENTRIES + 1
        assert line.fields["many"][-1] == f"… {200 - MAX_FIELD_ENTRIES} more"
        assert len(line.fields["wide"]) == MAX_FIELD_ENTRIES + 1

    def test_the_apis_own_keys_win(self) -> None:
        line = _line({"service": "spoofed", "raw": False, "truncated": False, "kept": 1})
        assert line.fields["service"] == "recorder"
        assert "raw" not in line.fields
        assert "truncated" not in line.fields
        assert line.fields["kept"] == 1

    def test_fields_that_are_no_object_cost_only_themselves(self) -> None:
        line = _line("not an object")
        assert line.message == "segment.written"
        assert set(line.fields) == {"service", "instance_id", "container_name"}

    def test_a_line_without_fields_is_unchanged(self) -> None:
        data = json.dumps({"service": "birdnet", "instance_id": "birdnet", "message": "m"})
        line = parse_payload(data, NOW)
        assert line is not None
        assert line.fields == {"service": "birdnet", "instance_id": "birdnet"}


def _message(index: int, fields: dict[str, Any]) -> str:
    return json.dumps(
        {"service": "birdnet", "instance_id": "birdnet", "message": f"m{index}", "fields": fields}
    )


@pytest.mark.unit
class TestKeptBytes:
    """Lines with large fields cannot fill the API's memory: the ring has a byte limit too."""

    def test_the_oldest_lines_go_when_the_bytes_run_out(self) -> None:
        hub = LogHub("redis://fake", capacity=1000, max_bytes=50_000)
        for index in range(20):
            assert (
                hub.accept(_message(index, {"blob": "x" * 900, "more": ["y" * 900] * 8}))
                is not None
            )
        kept = list(hub._lines)  # recent() needs a live subscription
        assert sum(entry.size for entry in kept) <= 50_000
        assert hub._bytes == sum(entry.size for entry in kept)
        assert kept[-1].line.message == "m19"
        assert len(kept) < 20

    def test_the_line_limit_still_holds_and_the_count_stays_right(self) -> None:
        hub = LogHub("redis://fake", capacity=3, max_bytes=10**9)
        for index in range(10):
            hub.accept(_message(index, {"n": index}))
        kept = list(hub._lines)
        assert [entry.line.message for entry in kept] == ["m7", "m8", "m9"]
        assert hub._bytes == sum(entry.size for entry in kept)

    def test_the_newest_line_is_kept_however_large(self) -> None:
        hub = LogHub("redis://fake", capacity=10, max_bytes=100)
        hub.accept(_message(0, {"blob": "x" * 5000}))
        assert [entry.line.message for entry in hub._lines] == ["m0"]


@pytest.mark.unit
class TestForwarderNotes:
    def test_the_cap_never_cuts_the_forwarders_notes(self) -> None:
        """The forwarder appends its notes last; the API lifts them ahead of the cap."""
        logged = {f"k{i:03d}": i for i in range(MAX_FIELD_ENTRIES + 10)}
        notes = {
            "truncated_fields": ["pad"],
            "dropped_fields": ["blob"],
            "truncated_line": 200_000,
        }
        line = _line({**logged, **notes})
        assert line.fields["truncated_fields"] == ["pad"]
        assert line.fields["dropped_fields"] == ["blob"]
        assert line.fields["truncated_line"] == 200_000
        assert line.fields["…"] == "13 more"

    def test_without_notes_the_order_is_kept(self) -> None:
        line = _line({"b": 1, "a": 2})
        assert [key for key in line.fields if key in ("a", "b")] == ["b", "a"]
