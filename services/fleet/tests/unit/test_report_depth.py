"""The depth of a report, counted on its bytes before anything parses them."""

import json
import time

import pytest
from silvasonic.core.schemas.fleet import MAX_REPORT_BYTES, MAX_REPORT_DEPTH
from silvasonic.fleet.routes.reports import nested_deeper_than


def _nested(levels: int) -> bytes:
    return ("[" * levels + "]" * levels).encode()


def _full(start: bytes, repeat: bytes) -> bytes:
    """``start``, then ``repeat`` until the body is ``MAX_REPORT_BYTES`` long."""
    body = start + repeat * ((MAX_REPORT_BYTES - len(start)) // len(repeat) + 1)
    return body[:MAX_REPORT_BYTES]


#: Linear counting takes a few milliseconds for these; the quadratic string
#: pattern before 2026-12-06 took about 0.4 s for 16 KiB and some 90 s for
#: the full size, so one second fails it for certain and spares a slow runner.
BUDGET_S = 1.0

#: Bodies a client chooses to cost the server most, each of the largest size.
HOSTILE = {
    "an unterminated string of escaped quotes": _full(b'"', b'\\"'),
    "an unterminated string of backslashes": _full(b'"', b"\\"),
    "quotes and backslashes in turn": _full(b"", b'"\\'),
    "brackets only, opened and closed": _full(b"", b"[]"),
    "brackets only, opened": _full(b"", b"["),
    "one valid string": b'"' + b"x" * (MAX_REPORT_BYTES - 2) + b'"',
}


@pytest.mark.unit
class TestNestedDeeperThan:
    def test_the_limit_itself_is_allowed(self) -> None:
        assert not nested_deeper_than(_nested(MAX_REPORT_DEPTH), MAX_REPORT_DEPTH)
        assert nested_deeper_than(_nested(MAX_REPORT_DEPTH + 1), MAX_REPORT_DEPTH)

    def test_arrays_and_objects_count_alike(self) -> None:
        body = json.dumps({"a": [{"b": [{}]}]}).encode()
        assert not nested_deeper_than(body, 5)
        assert nested_deeper_than(body, 4)

    def test_siblings_do_not_add_up(self) -> None:
        body = b"[" + b",".join([b"[[]]"] * 1000) + b"]"
        assert not nested_deeper_than(body, 3)

    @pytest.mark.parametrize(
        "text",
        ["[[[{{{", 'a "quote" inside', "a backslash at the end \\", '\\"[[[', "\\\\[[[ and ]]]"],
    )
    def test_brackets_in_a_string_are_text(self, text: str) -> None:
        body = json.dumps({"name": text * 50}).encode()
        assert not nested_deeper_than(body, 1)

    def test_a_hundred_thousand_levels_are_found_without_recursion(self) -> None:
        assert nested_deeper_than(_nested(100_000), MAX_REPORT_DEPTH)

    def test_a_body_of_the_largest_size_is_counted_in_one_pass(self) -> None:
        """At most MAX_REPORT_BYTES; a quarter MiB of brackets ends early, of text at once."""
        assert not nested_deeper_than(b"[" + b"[]," * 87_000 + b"[]]", MAX_REPORT_DEPTH)
        assert not nested_deeper_than(json.dumps("[" * 262_000).encode(), MAX_REPORT_DEPTH)

    @pytest.mark.parametrize("body", HOSTILE.values(), ids=HOSTILE.keys())
    def test_a_hostile_body_of_the_largest_size_is_counted_in_linear_time(
        self, body: bytes
    ) -> None:
        """Counting runs on the event loop: no body may hold the server (2026-12-06)."""
        assert len(body) == MAX_REPORT_BYTES
        started = time.perf_counter()
        nested_deeper_than(body, MAX_REPORT_DEPTH)
        assert time.perf_counter() - started < BUDGET_S

    @pytest.mark.parametrize("tail", [b'"[[[', b'"\\"[[[', b'"[[[\\'])
    def test_a_string_that_does_not_end_runs_to_the_end_of_the_body(self, tail: bytes) -> None:
        """Not JSON, and refused by the parser next; nothing in it counts as nesting."""
        assert not nested_deeper_than(b"[" + tail, 1)
