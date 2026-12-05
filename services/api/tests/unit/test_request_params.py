"""Unit tests for parameter parsing, request IDs and language choice."""

import uuid
from datetime import UTC, datetime

import pytest
from silvasonic.api.localization import (
    STATION_LANGUAGE,
    language_candidates,
    localized_texts,
    parse_accept_language,
    pick,
)
from silvasonic.api.params import (
    check_range,
    parse_choices,
    parse_timezone,
    parse_uuids,
    split_list,
)
from silvasonic.api.problems import ApiError
from silvasonic.api.request_id import HEADER, request_id_from
from starlette.datastructures import Headers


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


@pytest.mark.unit
class TestRequestId:
    """``X-Request-Id`` is the client's when safe, else a new one."""

    def test_keeps_a_safe_client_id(self) -> None:
        """A short token of safe characters is passed through."""
        assert request_id_from(Headers({HEADER: "abc-123.x:y_z"})) == "abc-123.x:y_z"

    @pytest.mark.parametrize("supplied", ["", "a b", "x" * 129, "evil\r\nSet-Cookie: 1", "ä"])
    def test_replaces_an_unsafe_id(self, supplied: str) -> None:
        """Anything else is replaced by a UUIDv7."""
        generated = request_id_from(Headers({HEADER: supplied}))
        assert uuid.UUID(generated).version == 7

    def test_generates_one_when_absent(self) -> None:
        """Without a header the API makes one."""
        assert uuid.UUID(request_id_from(Headers({}))).version == 7


@pytest.mark.unit
class TestLocalization:
    """Choosing the language of ``common_name`` and ``description``."""

    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            (None, []),
            ("", []),
            ("de", ["de"]),
            ("de-AT,de;q=0.9,en;q=0.8", ["de-at", "de", "en"]),
            ("en;q=0.5, de-AT, fr;q=0", ["de-at", "de", "en"]),
            ("*, en", ["en"]),
            ("de;q=abc, en", ["en"]),
            ('x"y, en', ["en"]),
        ],
    )
    def test_parse_accept_language(self, header: str | None, expected: list[str]) -> None:
        """Best first; regional tags bring their language; junk is dropped."""
        assert parse_accept_language(header) == expected

    def test_candidates_end_with_the_station_language(self) -> None:
        """The station's language is the last resort before any language."""
        assert language_candidates(["de"]) == ["de", STATION_LANGUAGE]
        assert language_candidates([STATION_LANGUAGE]) == [STATION_LANGUAGE]

    def test_pick(self) -> None:
        """Client language, then station language, then the first available."""
        names = {"en": "Blackbird", "de": "Amsel", "fr": "Merle noir"}
        assert pick(names, ["de"]) == ("de", "Amsel")
        assert pick(names, ["es"]) == ("en", "Blackbird")
        assert pick({"fr": "Merle noir", "da": "Solsort"}, ["es"]) is None  # no English
        assert pick({"DE": "Amsel"}, ["de"]) == ("DE", "Amsel")
        assert pick({"de": "", "en": 3}, ["de"]) is None
        assert pick({}, ["de"]) is None

    def test_localized_texts_keeps_text_only(self) -> None:
        """A stored dictionary may hold other JSON; only text reaches ``common_names``."""
        assert localized_texts({"de": "Amsel", "x": 1}) == {"de": "Amsel"}
