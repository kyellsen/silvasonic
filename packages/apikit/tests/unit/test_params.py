"""Unit tests for the request parameters shared by both servers."""

import uuid
from datetime import UTC, datetime

import pytest
from silvasonic.apikit.params import (
    check_range,
    parse_choices,
    parse_timezone,
    parse_uuids,
    split_list,
)
from silvasonic.apikit.problems import ApiError


@pytest.mark.unit
class TestParams:
    """Array parameters, ranges and time zones."""

    def test_split_list_takes_commas_and_repeats(self) -> None:
        """``a,b`` (explode: false) and repeated parameters both work."""
        assert split_list(["a,b", " c ", ",", "d,"]) == ["a", "b", "c", "d"]
        assert split_list(None) == []

    def test_parse_uuids(self) -> None:
        """Identifiers are parsed; a bad one names the parameter."""
        value = uuid.UUID(int=7)
        assert parse_uuids("microphone_id", [str(value)]) == [value]
        with pytest.raises(ApiError) as raised:
            parse_uuids("microphone_id", ["not-a-uuid"])
        assert raised.value.errors[0].pointer == "microphone_id"
        assert raised.value.errors[0].code == "invalid_format"

    def test_parse_choices(self) -> None:
        """A closed enum refuses a value outside it."""
        assert parse_choices("review_state", ["confirmed,rejected"], ("confirmed", "rejected")) == [
            "confirmed",
            "rejected",
        ]
        with pytest.raises(ApiError) as raised:
            parse_choices("review_state", ["maybe"], ("confirmed",))
        assert raised.value.errors[0].code == "not_allowed"

    def test_check_range(self) -> None:
        """``to`` must come after ``from``; either may be absent."""
        early, late = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)
        check_range(early, late)
        check_range(None, late)
        check_range(early, None)
        with pytest.raises(ApiError) as raised:
            check_range(late, early)
        assert raised.value.errors[0].code == "invalid_range"
        with pytest.raises(ApiError):
            check_range(early, early)

    def test_parse_timezone(self) -> None:
        """An IANA name is taken; the default stands in for none; a bad one is refused."""
        assert parse_timezone("Europe/Berlin", "UTC").key == "Europe/Berlin"
        assert parse_timezone(None, "UTC").key == "UTC"
        for bad in ("Mars/Olympus", "../etc/passwd"):
            with pytest.raises(ApiError) as raised:
                parse_timezone(bad, "UTC")
            assert raised.value.errors[0].code == "unknown_timezone"
