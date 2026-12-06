"""Unit tests for the language choice: Accept-Language, the station language, localized texts."""

import pytest
from silvasonic.api.localization import (
    STATION_LANGUAGE,
    language_candidates,
    localized_texts,
    parse_accept_language,
    pick,
)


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
