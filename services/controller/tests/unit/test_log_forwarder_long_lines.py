"""A line longer than conmon's buffer arrives whole, and notes cannot be posed (log_forwarder.py).

conmon cuts a line longer than its 8 KiB buffer into pieces; libpod sends
each as a frame of its own with its own timestamp, every one but the last
without the final newline (measured with k8s-file and journald,
2026-12-06).  The reader puts them together up to ``MAX_LINE_BYTES``; a
longer line goes out raw, cut, with ``fields.truncated_line``.  A logged key
named like one of the forwarder's notes arrives as ``logged_<name>``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from silvasonic.controller.log_forwarder import (
    MAX_LINE_BYTES,
    _CutLine,
    _LineJoiner,
    _split_timestamp,
    encode_cut_line,
    encode_line,
)
from silvasonic.core.schemas.logs import FORWARDER_NOTES, LogPayload

TS1 = "2026-12-06T03:49:54.834938600+01:00 "
TS2 = "2026-12-06T03:49:54.834953435+01:00 "
TS3 = "2026-12-06T03:49:54.834961155+01:00 "


def _pieces(line: str, size: int = 8192) -> list[bytes]:
    """``line`` as conmon and libpod deliver it: pieces with their own timestamps."""
    chunks = [line[i : i + size] for i in range(0, len(line), size)]
    stamps = [TS1, TS2, TS3, TS3, TS3, TS3]
    frames = [(stamps[i] + chunk).encode() for i, chunk in enumerate(chunks)]
    frames[-1] += b"\n"
    return frames


ROUTE = {"service": "bats", "instance_id": "bats", "container_name": "c"}


def _encode(text: str, line_bytes: int | None = None) -> dict[str, Any]:
    if line_bytes is None:
        return json.loads(encode_line(text, **ROUTE))
    return json.loads(encode_cut_line(text, line_bytes, **ROUTE))


@pytest.mark.unit
class TestLineJoiner:
    def test_a_20_kib_json_line_is_put_together_with_its_first_timestamp(self) -> None:
        line = json.dumps({"event": "big", "level": "error", "pad": "A" * 20 * 1024})
        joiner = _LineJoiner()
        done = [item for frame in _pieces(line) for item in joiner.feed(frame)]

        assert len(done) == 1
        assert isinstance(done[0], str)
        line_ns, text = _split_timestamp(done[0])
        assert line_ns is not None
        assert done[0].startswith(TS1)
        assert text == line
        payload = _encode(text)
        assert payload["level"] == "error"
        assert payload["message"] == "big"
        assert payload["fields"]["truncated_fields"] == ["pad"]

    def test_complete_frames_pass_as_before(self) -> None:
        joiner = _LineJoiner()
        assert joiner.feed(f"{TS1}one\n".encode()) == [f"{TS1}one"]
        assert joiner.feed(f"{TS1}two\n{TS1}three\n".encode()) == [f"{TS1}two", f"{TS1}three"]
        assert joiner.flush() == []

    def test_a_frame_that_ends_one_line_and_opens_the_next(self) -> None:
        joiner = _LineJoiner()
        assert joiner.feed(f"{TS1}a\n{TS1}b-start".encode()) == [f"{TS1}a"]
        assert joiner.feed(f"{TS2}-end\n".encode()) == [f"{TS1}b-start-end"]

    def test_an_open_line_is_flushed_at_the_end_of_the_stream(self) -> None:
        joiner = _LineJoiner()
        assert joiner.feed(f"{TS1}no newline".encode()) == []
        assert joiner.flush() == [f"{TS1}no newline"]
        assert joiner.flush() == []

    def test_lines_without_timestamps_are_joined_too(self) -> None:
        joiner = _LineJoiner()
        assert joiner.feed(b'{"event": "x", ') == []
        assert joiner.feed(b'"level": "info"}\n') == ['{"event": "x", "level": "info"}']

    def test_a_line_over_the_cap_is_cut_and_counted(self) -> None:
        joiner = _LineJoiner(max_bytes=100)
        frames = [
            f"{TS1}{'A' * 60}".encode(),
            f"{TS2}{'B' * 60}".encode(),
            f"{TS3}{'C' * 60}\n".encode(),
        ]
        done = [item for frame in frames for item in joiner.feed(frame)]

        assert len(done) == 1
        cut = done[0]
        assert isinstance(cut, _CutLine)
        assert len(cut.text.encode()) == 100
        assert cut.text.startswith(TS1 + "A" * 60)
        assert cut.line_bytes == len(TS1) + 180
        # The next line starts fresh
        assert joiner.feed(f"{TS1}next\n".encode()) == [f"{TS1}next"]

    def test_the_cap_never_splits_a_character(self) -> None:
        joiner = _LineJoiner(max_bytes=5)
        (cut,) = joiner.feed("ääää\n".encode())
        assert isinstance(cut, _CutLine)
        assert cut.text == "ää"
        assert cut.line_bytes == 8

    def test_the_default_cap(self) -> None:
        assert MAX_LINE_BYTES == 128 * 1024


@pytest.mark.unit
class TestCutLine:
    def test_a_cut_line_goes_out_raw_with_its_length(self) -> None:
        payload = _encode('{"event": "big", "pad": "AAAA', line_bytes=200_000)
        assert payload["level"] == "raw"
        assert payload["fields"]["truncated_line"] == 200_000
        LogPayload.model_validate(payload)

    def test_a_cut_line_is_bounded_like_any_other(self) -> None:
        text = "{" + "A" * (MAX_LINE_BYTES - 1)
        payload = _encode(text, line_bytes=MAX_LINE_BYTES * 3)
        assert payload["level"] == "raw"
        assert payload["fields"]["truncated_line"] == MAX_LINE_BYTES * 3
        assert payload["fields"]["truncated_fields"] == ["message"]
        assert len(json.dumps(payload)) <= 32 * 1024


@pytest.mark.unit
class TestReservedNotes:
    @pytest.mark.parametrize("note", FORWARDER_NOTES)
    def test_a_logged_key_named_like_a_note_is_renamed(self, note: str) -> None:
        payload = _encode(json.dumps({"event": "x", "level": "info", note: ["spoofed"]}))
        assert note not in payload["fields"]
        assert payload["fields"][f"logged_{note}"] == ["spoofed"]

    def test_on_the_slow_path_the_real_note_and_the_logged_key_both_stay(self) -> None:
        line = json.dumps(
            {"event": "x", "level": "info", "truncated_fields": ["spoofed"], "pad": "A" * 9000}
        )
        payload = _encode(line)
        assert payload["fields"]["truncated_fields"] == ["pad"]
        assert payload["fields"]["logged_truncated_fields"] == ["spoofed"]
