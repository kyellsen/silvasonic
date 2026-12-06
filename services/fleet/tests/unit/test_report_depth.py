"""The depth of a report, counted on its bytes before anything parses them."""

import json

import pytest
from silvasonic.core.schemas.fleet import MAX_REPORT_DEPTH
from silvasonic.fleet.routes.reports import nested_deeper_than


def _nested(levels: int) -> bytes:
    return ("[" * levels + "]" * levels).encode()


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
