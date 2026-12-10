"""Unit tests for the Wikipedia enricher.

Tests cover:
- Wikimedia thumbnail URL construction and Commons file names, also from
  the URLs as the REST API names them today (tracking query, thumb host)
- Wikipedia and Commons API response parsing: plain text only
- What is skipped: no species row, sound classes, recent lookups, complete rows
- The row is found by the analyzer's species id, the article by the row's
  scientific name, whatever the label looks like
- What a lookup stores: plain-text descriptions with source and licence,
  a Commons picture with author and licence — nothing that cannot be attributed
- No database transaction is open while the network is used (ADR-0037)
- An unreachable Wikipedia is reported, not counted as a lookup
- ``settled``: whether anything is left to look up
- A picture is stored whole, as a raster image of bounded size, or not at all
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from silvasonic.core.enrichment import wiki_enricher
from silvasonic.core.enrichment.wiki_enricher import (
    TEXT_LICENSE,
    ImageAttribution,
    WikiEnrichmentResult,
    WikiUnreachableError,
    _commons_file_name,
    _make_thumb_url,
    enrich_if_needed,
    fetch_commons_attribution,
    fetch_wiki_summary,
    plain_text,
)
from silvasonic.core.schemas.species import species_id as slug

#: The lookups here are those of an analyzer whose labels read
#: ``"<scientific name>_<common name>"``, as BirdNET's do.
ANALYZER = "birdnet"
BLACKBIRD = "Turdus merula_Eurasian Blackbird"
COMMONS_IMAGE = "https://upload.wikimedia.org/wikipedia/commons/a/a9/Blackbird.jpg"
LOCAL_IMAGE = "https://upload.wikimedia.org/wikipedia/en/b/b1/Logo.png"
ATTRIBUTION = ImageAttribution(
    author="Andreas Trepte",
    license="CC BY-SA 2.5",
    license_url="https://creativecommons.org/licenses/by-sa/2.5",
    page_url="https://commons.wikimedia.org/wiki/File:Blackbird.jpg",
)

_WIKI_BLACKBIRD_RESPONSE = {
    "extract_html": "<p>The common <b>blackbird</b> is a species of true thrush.</p>",
    "extract": "The common blackbird is a species of true thrush.",
    "thumbnail": {
        "source": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a9/Blackbird.jpg/320px-Blackbird.jpg"
    },
    "originalimage": {"source": COMMONS_IMAGE},
    "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Common_blackbird"}},
    "description": "Species of true thrush",
}

_COMMONS_RESPONSE = {
    "query": {
        "pages": {
            "1": {
                "imageinfo": [
                    {
                        "descriptionurl": "https://commons.wikimedia.org/wiki/File:Blackbird.jpg",
                        "extmetadata": {
                            "Artist": {
                                "value": '<a href="//commons…/User:Merops">Andreas Trepte</a>'
                            },
                            "LicenseShortName": {"value": "CC BY-SA 2.5"},
                            "LicenseUrl": {
                                "value": "https://creativecommons.org/licenses/by-sa/2.5"
                            },
                        },
                    }
                ]
            }
        }
    }
}


def _summary(lang: str, image: str | None = COMMONS_IMAGE) -> dict[str, Any]:
    """What ``fetch_wiki_summary`` returns for the blackbird."""
    return {
        "extract": f"Blackbird ({lang}).",
        "thumbnail_url": None,
        "original_image_url": image,
        "wiki_page_url": f"https://{lang}.wikipedia.org/wiki/Blackbird",
        "short_description": "",
    }


def _fake_response(status_code: int, json_data: dict[str, Any] | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    if json_data is not None:
        resp.json.return_value = json_data
    return resp


def _fake_client(response: MagicMock) -> AsyncMock:
    client = AsyncMock()
    client.get = AsyncMock(return_value=response)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


def _species_id_of(label: str) -> str:
    """The species id of a label ``"<scientific name>_<common name>"``."""
    return slug(label.split("_")[0])


async def _lookup(label: str, workspace: Path, **kwargs: Any) -> WikiEnrichmentResult:
    """``enrich_if_needed`` for the analyzer above."""
    return await enrich_if_needed(
        label, workspace, analyzer=ANALYZER, species_id_of=_species_id_of, **kwargs
    )


def _species_row(
    species_id: str = "turdus-merula",
    *,
    scientific_name: str = "Turdus merula",
    category: str = "bird",
    descriptions: dict[str, str] | None = None,
    image_path: str | None = None,
) -> MagicMock:
    """A stand-in for a ``Species`` ORM row."""
    row = MagicMock()
    row.id = species_id
    row.scientific_name = scientific_name
    row.category = category
    row.descriptions = descriptions if descriptions is not None else {}
    row.description_sources = {}
    row.image_path = image_path
    row.image_source = None
    row.image_author = None
    row.image_license = None
    row.image_license_url = None
    return row


class FakeDatabase:
    """Patches ``get_session``: serves one species row and records the write.

    ``open`` is True while a session is open, so a fake network call can
    check that no transaction is held during it.
    """

    def __init__(self, row: MagicMock | None) -> None:
        """Serve ``row`` to every species lookup."""
        self.row = row
        self.open = False
        self.selects: list[Any] = []
        self.select_sqls: list[str] = []
        self.writes: list[Any] = []

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncMock]:
        self.open = True
        lookup = MagicMock()
        lookup.scalars.return_value.first.return_value = self.row
        session = AsyncMock()

        async def execute(stmt: Any) -> Any:
            if stmt.is_select:
                compiled = stmt.compile()
                self.selects.append(compiled.params)
                self.select_sqls.append(str(compiled))
                return lookup
            self.writes.append(stmt.compile().params)
            return MagicMock()

        session.execute = AsyncMock(side_effect=execute)
        try:
            yield session
        finally:
            self.open = False


@pytest.fixture(autouse=True)
def _fresh_lookup_state() -> Iterator[None]:
    """Each test starts without remembered lookups and without real sleeps."""
    wiki_enricher._next_attempt.clear()
    with patch("silvasonic.core.enrichment.wiki_enricher.asyncio.sleep", new=AsyncMock()):
        yield
    wiki_enricher._next_attempt.clear()


def _patched(
    db: FakeDatabase, *, summary: Any, attribution: Any = ATTRIBUTION, download: Any = True
) -> tuple[AsyncMock, tuple[Any, ...]]:
    """Patch database, Wikipedia, Commons and the download; each network fake checks the lock."""

    async def fetch(name: str, lang: str) -> Any:
        assert not db.open, "Wikipedia called inside a database transaction"
        return summary(lang) if callable(summary) else summary

    async def commons(url: str) -> Any:
        assert not db.open, "Commons called inside a database transaction"
        return attribution

    async def fake_download(url: str, dest: Path) -> bool:
        assert not db.open, "download inside a database transaction"
        if download:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"\xff\xd8fake-jpeg")
        return bool(download)

    fetch_mock = AsyncMock(side_effect=fetch)
    return (
        fetch_mock,
        (
            patch("silvasonic.core.enrichment.wiki_enricher.get_session", side_effect=db.session),
            patch("silvasonic.core.enrichment.wiki_enricher.fetch_wiki_summary", new=fetch_mock),
            patch(
                "silvasonic.core.enrichment.wiki_enricher.fetch_commons_attribution",
                side_effect=commons,
            ),
            patch(
                "silvasonic.core.enrichment.wiki_enricher._download_image",
                side_effect=fake_download,
            ),
        ),
    )


async def _run(db: FakeDatabase, tmp_path: Path, label: str = BLACKBIRD, **kwargs: Any) -> Any:
    fetch, patches = _patched(db, **kwargs)
    with patches[0], patches[1], patches[2], patches[3]:
        result = await _lookup(label, tmp_path)
    return result, fetch


# ---------------------------------------------------------------------------
# §1  URLs and text
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestUrlsAndText:
    """Thumbnail URLs, Commons file names, and HTML reduced to text."""

    def test_converts_original_to_960px_thumb(self) -> None:
        assert _make_thumb_url(COMMONS_IMAGE) == (
            "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a9/Blackbird.jpg/960px-Blackbird.jpg"
        )

    def test_resizes_existing_thumb_url(self) -> None:
        url = "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a9/Blackbird.jpg/320px-Blackbird.jpg"
        assert _make_thumb_url(url) == (
            "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a9/Blackbird.jpg/960px-Blackbird.jpg"
        )

    def test_non_wikimedia_url_returns_none(self) -> None:
        assert _make_thumb_url("https://example.com/bird.jpg") is None
        assert _make_thumb_url("") is None

    def test_commons_file_name_from_original_and_thumb(self) -> None:
        assert _commons_file_name(COMMONS_IMAGE) == "File:Blackbird.jpg"
        thumb = (
            "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a9/"
            "Turdus%20merula.jpg/320px-Turdus%20merula.jpg"
        )
        assert _commons_file_name(thumb) == "File:Turdus merula.jpg"

    def test_plain_text_drops_markup_and_scripts_become_harmless_text(self) -> None:
        assert plain_text("<p>A <b>bird</b> &amp; its song.</p>") == "A bird & its song."
        assert "<" not in plain_text('<img src=x onerror="alert(1)">Hi<script>x</script>')

    @pytest.mark.parametrize(
        "markup",
        [
            "&lt;script&gt;alert(1)&lt;/script&gt;",
            "&#60;script&#62;alert(1)&#60;/script&#62;",
            "&#x3C;img src=x onerror=alert(1)&#x3E;",
            # Encoded twice: decoding once would leave an entity that decodes to a tag
            "&amp;lt;script&amp;gt;alert(1)&amp;lt;/script&amp;gt;",
            "&amp;amp;lt;b&amp;amp;gt;bold&amp;amp;lt;/b&amp;amp;gt;",
            # A tag split by a real tag, and by an encoded one
            "<scr<b></b>ipt>alert(1)</scr<b></b>ipt>",
            "&lt;scr<i>x</i>ipt&gt;alert(1)&lt;/script&gt;",
            "<p>Text &lt;a href=&quot;javascript:alert(1)&quot;&gt;link&lt;/a&gt;</p>",
            # A tag that is never closed, raw and encoded
            "Bird <img src=x onerror=alert(1)//",
            "Bird &lt;img src=x onerror=alert(1)//",
            "&lt;/p&gt;&lt;svg/onload=alert(1)",
        ],
    )
    def test_plain_text_leaves_no_markup_however_it_is_encoded(self, markup: str) -> None:
        """Entities are decoded before tags are removed, until nothing changes."""
        text = plain_text(markup)

        assert not wiki_enricher._TAG.search(text), text
        assert not wiki_enricher._TAG_OPEN.search(text), text
        assert (
            "<script" not in text
            and "<img" not in text
            and "<a " not in text
            and "<svg" not in text
        )
        # Nothing left that a second decoding could turn into markup
        assert plain_text(text) == text

    def test_plain_text_keeps_the_words_of_encoded_markup(self) -> None:
        assert plain_text("&lt;b&gt;Amsel&lt;/b&gt; &amp; Drossel") == "Amsel & Drossel"
        assert plain_text("AT&amp;T, 3 &lt; 5") == "AT&T, 3 < 5"


# ---------------------------------------------------------------------------
# §2  API parsing
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
class TestFetchers:
    """Wikipedia summaries and Commons attribution are parsed into plain values."""

    async def test_summary_is_plain_text(self) -> None:
        client = _fake_client(_fake_response(200, _WIKI_BLACKBIRD_RESPONSE))
        with patch(
            "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
        ):
            result = await fetch_wiki_summary("Turdus merula", "en")

        assert result is not None
        assert result["extract"] == "The common blackbird is a species of true thrush."
        assert "extract_html" not in result
        assert result["wiki_page_url"] == "https://en.wikipedia.org/wiki/Common_blackbird"
        assert result["original_image_url"] == COMMONS_IMAGE

    async def test_unknown_species_returns_none(self) -> None:
        client = _fake_client(_fake_response(404))
        with patch(
            "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
        ):
            assert await fetch_wiki_summary("Nonexistent birdus", "en") is None

    async def test_no_connection_is_reported_and_not_retried_here(self) -> None:
        """Offline: the enrichment task decides when to ask again."""
        client = _fake_client(_fake_response(200, _WIKI_BLACKBIRD_RESPONSE))
        client.get = AsyncMock(side_effect=httpx.ConnectError("no route to host"))
        with (
            patch(
                "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
            ),
            pytest.raises(WikiUnreachableError, match="ConnectError"),
        ):
            await fetch_wiki_summary("Turdus merula", "en")

        assert client.get.await_count == 1

    async def test_timeout_is_reported_as_unreachable(self) -> None:
        client = _fake_client(_fake_response(200, _WIKI_BLACKBIRD_RESPONSE))
        client.get = AsyncMock(side_effect=httpx.ReadTimeout("timed out"))
        with (
            patch(
                "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
            ),
            pytest.raises(WikiUnreachableError),
        ):
            await fetch_wiki_summary("Turdus merula", "en")

    @pytest.mark.parametrize("status_code", [500, 502, 503, 504])
    async def test_server_error_is_reported_as_unreachable(self, status_code: int) -> None:
        """A server error says "not now", not "no article": it must not count as a lookup."""
        client = _fake_client(_fake_response(status_code))
        with (
            patch(
                "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
            ),
            pytest.raises(WikiUnreachableError, match=str(status_code)),
        ):
            await fetch_wiki_summary("Turdus merula", "en")

        assert client.get.await_count == 1

    async def test_rate_limit_that_lasts_is_reported_as_unreachable(self) -> None:
        client = _fake_client(_fake_response(429))
        with (
            patch(
                "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
            ),
            pytest.raises(WikiUnreachableError, match="429"),
        ):
            await fetch_wiki_summary("Turdus merula", "en")

        # The short retries here come first
        assert client.get.await_count == 3

    async def test_rate_limit_that_ends_gives_the_summary(self) -> None:
        client = _fake_client(_fake_response(429))
        client.get = AsyncMock(
            side_effect=[_fake_response(429), _fake_response(200, _WIKI_BLACKBIRD_RESPONSE)]
        )
        with patch(
            "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
        ):
            result = await fetch_wiki_summary("Turdus merula", "en")

        assert result is not None
        assert result["wiki_page_url"] == "https://en.wikipedia.org/wiki/Common_blackbird"

    @pytest.mark.parametrize("status_code", [429, 500, 503])
    async def test_commons_server_error_is_unreachable(self, status_code: int) -> None:
        client = _fake_client(_fake_response(status_code))
        with (
            patch(
                "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
            ),
            pytest.raises(WikiUnreachableError, match=str(status_code)),
        ):
            await fetch_commons_attribution(COMMONS_IMAGE)

    async def test_commons_without_connection_is_unreachable(self) -> None:
        client = _fake_client(_fake_response(200, _COMMONS_RESPONSE))
        client.get = AsyncMock(side_effect=httpx.ConnectError("no route to host"))
        with (
            patch(
                "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
            ),
            pytest.raises(WikiUnreachableError, match="ConnectError"),
        ):
            await fetch_commons_attribution(COMMONS_IMAGE)

    async def test_commons_file_that_is_gone_gives_nothing(self) -> None:
        """A missing file is an answer: no picture, and the lookup counts."""
        client = _fake_client(_fake_response(404))
        with patch(
            "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
        ):
            assert await fetch_commons_attribution(COMMONS_IMAGE) is None

    async def test_commons_author_falls_back_to_credit(self) -> None:
        response = {
            "query": {
                "pages": {
                    "1": {
                        "imageinfo": [
                            {
                                "descriptionurl": ATTRIBUTION.page_url,
                                "extmetadata": {
                                    "Credit": {"value": "<i>Naturalis</i> collection"},
                                    "LicenseShortName": {"value": "CC0"},
                                },
                            }
                        ]
                    }
                }
            }
        }
        client = _fake_client(_fake_response(200, response))
        with patch(
            "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
        ):
            attribution = await fetch_commons_attribution(COMMONS_IMAGE)

        assert attribution == ImageAttribution(
            author="Naturalis collection",
            license="CC0",
            license_url=None,
            page_url=ATTRIBUTION.page_url,
        )

    async def test_commons_attribution_parsed_to_text(self) -> None:
        client = _fake_client(_fake_response(200, _COMMONS_RESPONSE))
        with patch(
            "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
        ):
            attribution = await fetch_commons_attribution(COMMONS_IMAGE)

        assert attribution == ATTRIBUTION
        assert client.get.await_args.kwargs["params"]["titles"] == "File:Blackbird.jpg"

    async def test_commons_without_licence_gives_nothing(self) -> None:
        response = {
            "query": {"pages": {"1": {"imageinfo": [{"descriptionurl": "x", "extmetadata": {}}]}}}
        }
        client = _fake_client(_fake_response(200, response))
        with patch(
            "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
        ):
            assert await fetch_commons_attribution(COMMONS_IMAGE) is None

    async def test_local_wikipedia_upload_is_never_asked_about(self) -> None:
        with patch("silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient") as client_cls:
            assert await fetch_commons_attribution(LOCAL_IMAGE) is None
        client_cls.assert_not_called()


# What an API could name as a link and the interface must never show as one
NOT_A_WEB_ADDRESS = [
    "javascript:alert(1)",
    " JavaScript:alert(1)",
    "java\nscript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "vbscript:msgbox(1)",
    "file:///etc/passwd",
    "ftp://commons.wikimedia.org/wiki/File:Blackbird.jpg",
    "//commons.wikimedia.org/wiki/File:Blackbird.jpg",
    "/wiki/File:Blackbird.jpg",
    "commons.wikimedia.org/wiki/File:Blackbird.jpg",
    "https://",
    "https://commons.wikimedia.org/wiki/File:Black bird.jpg",
]


def _commons_answer(page_url: Any, license_url: Any) -> dict[str, Any]:
    """A Commons answer for a licensed file with the given two URLs."""
    image_info = {
        "descriptionurl": page_url,
        "extmetadata": {
            "Artist": {"value": "Andreas Trepte"},
            "LicenseShortName": {"value": "CC BY-SA 2.5"},
            "LicenseUrl": {"value": license_url},
        },
    }
    return {"query": {"pages": {"1": {"imageinfo": [image_info]}}}}


@pytest.mark.unit
@pytest.mark.asyncio
class TestOnlyWebAddressesAreKept:
    """A URL from the API is kept only as an absolute http(s) URL; anything else is missing."""

    @pytest.mark.parametrize("url", NOT_A_WEB_ADDRESS)
    async def test_file_page_that_is_no_web_address_means_no_picture(self, url: str) -> None:
        client = _fake_client(_fake_response(200, _commons_answer(url, ATTRIBUTION.license_url)))
        with patch(
            "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
        ):
            assert await fetch_commons_attribution(COMMONS_IMAGE) is None

    @pytest.mark.parametrize("url", NOT_A_WEB_ADDRESS)
    async def test_licence_url_that_is_no_web_address_is_left_empty(self, url: str) -> None:
        """Licence name and file page are enough to keep the picture."""
        client = _fake_client(_fake_response(200, _commons_answer(ATTRIBUTION.page_url, url)))
        with patch(
            "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
        ):
            attribution = await fetch_commons_attribution(COMMONS_IMAGE)

        assert attribution == ImageAttribution(
            author="Andreas Trepte",
            license="CC BY-SA 2.5",
            license_url=None,
            page_url=ATTRIBUTION.page_url,
        )

    async def test_http_and_https_urls_are_kept_as_they_are(self) -> None:
        answer = _commons_answer(
            "http://commons.wikimedia.org/wiki/File:Blackbird.jpg",
            "HTTPS://creativecommons.org/licenses/by-sa/2.5",
        )
        client = _fake_client(_fake_response(200, answer))
        with patch(
            "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
        ):
            attribution = await fetch_commons_attribution(COMMONS_IMAGE)

        assert attribution is not None
        assert attribution.page_url == "http://commons.wikimedia.org/wiki/File:Blackbird.jpg"
        assert attribution.license_url == "HTTPS://creativecommons.org/licenses/by-sa/2.5"

    @pytest.mark.parametrize("url", NOT_A_WEB_ADDRESS)
    async def test_summary_drops_an_article_url_that_is_no_web_address(self, url: str) -> None:
        answer = {**_WIKI_BLACKBIRD_RESPONSE, "content_urls": {"desktop": {"page": url}}}
        client = _fake_client(_fake_response(200, answer))
        with patch(
            "silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", return_value=client
        ):
            result = await fetch_wiki_summary("Turdus merula", "en")

        assert result is not None
        assert result["wiki_page_url"] is None

    @pytest.mark.parametrize("url", NOT_A_WEB_ADDRESS)
    async def test_text_without_a_linkable_article_is_not_stored(
        self, tmp_path: Path, url: str
    ) -> None:
        """A description is kept only with its source: no source URL, no description."""
        db = FakeDatabase(_species_row())

        def summary(lang: str) -> dict[str, Any]:
            good = _summary(lang)
            return {**good, "wiki_page_url": url} if lang == "en" else good

        result, _ = await _run(db, tmp_path, summary=summary)

        (write,) = db.writes
        assert write["descriptions"] == {"de": "Blackbird (de)."}
        assert list(write["description_sources"]) == ["de"]
        assert result.wiki_urls["en"] != url


# ---------------------------------------------------------------------------
# §3  enrich_if_needed() — what is skipped
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
class TestEnrichSkipsLookup:
    """No network call when the row is complete, absent, not a species, or recent."""

    async def test_complete_row_with_image_on_disk(self, tmp_path: Path) -> None:
        image = tmp_path / "wiki" / "img" / "turdus-merula.jpg"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"jpg")
        row = _species_row(
            descriptions={"en": "A thrush."}, image_path="wiki/img/turdus-merula.jpg"
        )
        db = FakeDatabase(row)

        result, fetch = await _run(db, tmp_path, summary=_summary)

        fetch.assert_not_awaited()
        assert result.image_path == "wiki/img/turdus-merula.jpg"
        assert db.writes == []

    async def test_no_species_row_means_no_lookup(self, tmp_path: Path) -> None:
        db = FakeDatabase(None)
        _, fetch = await _run(db, tmp_path, summary=_summary)
        fetch.assert_not_awaited()
        assert db.writes == []

    async def test_sound_class_is_not_looked_up(self, tmp_path: Path) -> None:
        db = FakeDatabase(_species_row("engine", category="other"))
        _, fetch = await _run(db, tmp_path, "Engine_Engine", summary=_summary)
        fetch.assert_not_awaited()

    async def test_row_by_the_analyzers_species_id_article_by_its_scientific_name(
        self, tmp_path: Path
    ) -> None:
        """A label of another format (a bat model's bare scientific name) finds both."""
        pipistrelle = "Pipistrellus pipistrellus"
        db = FakeDatabase(
            _species_row("pipistrellus-pipistrellus", scientific_name=pipistrelle, category="bat")
        )
        fetch, patches = _patched(db, summary=_summary)
        with patches[0], patches[1], patches[2], patches[3]:
            result = await enrich_if_needed(
                pipistrelle, tmp_path, analyzer="bats", species_id_of=slug
            )

        (select_params,) = db.selects
        assert sorted(select_params.values()) == ["bats", "pipistrellus-pipistrellus"]
        assert sorted(call.args for call in fetch.await_args_list) == [
            (pipistrelle, "de"),
            (pipistrelle, "en"),
        ]
        assert result.image_path == "wiki/img/pipistrellus-pipistrellus.jpg"
        assert result.settled is True

    async def test_failed_lookup_is_not_repeated_at_once(self, tmp_path: Path) -> None:
        db = FakeDatabase(_species_row())
        _, fetch = await _run(db, tmp_path, summary=None)
        _, again = await _run(db, tmp_path, summary=None)
        assert fetch.await_count == 2  # EN + DE once
        again.assert_not_awaited()

    async def test_lookup_is_repeated_after_the_retry_interval(self, tmp_path: Path) -> None:
        db = FakeDatabase(_species_row())
        await _run(db, tmp_path, summary=None)
        wiki_enricher._next_attempt["turdus-merula"] = 0.0
        _, again = await _run(db, tmp_path, summary=None)
        assert again.await_count == 2


# ---------------------------------------------------------------------------
# §4  enrich_if_needed() — what a lookup stores
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
class TestEnrichStores:
    """Plain text with its source, a picture with its attribution, nothing unattributable."""

    async def test_lookup_stores_text_sources_and_attributed_picture(self, tmp_path: Path) -> None:
        db = FakeDatabase(_species_row())

        result, fetch = await _run(db, tmp_path, summary=_summary)

        assert fetch.await_count == 2
        (write,) = db.writes
        assert write["descriptions"] == {"en": "Blackbird (en).", "de": "Blackbird (de)."}
        assert write["description_sources"]["de"] == {
            "url": "https://de.wikipedia.org/wiki/Blackbird",
            "license": TEXT_LICENSE,
            "license_url": "https://creativecommons.org/licenses/by-sa/4.0/",
        }
        assert write["image_path"] == "wiki/img/turdus-merula.jpg"
        assert write["image_source"] == ATTRIBUTION.page_url
        assert write["image_author"] == "Andreas Trepte"
        assert write["image_license"] == "CC BY-SA 2.5"
        assert result.image_license == "CC BY-SA 2.5"
        assert (tmp_path / "wiki" / "img" / "turdus-merula.jpg").exists()

    async def test_picture_without_attribution_is_not_kept(self, tmp_path: Path) -> None:
        db = FakeDatabase(_species_row())

        result, _ = await _run(db, tmp_path, summary=_summary, attribution=None)

        (write,) = db.writes
        assert "image_path" not in write
        assert result.image_path is None
        assert not (tmp_path / "wiki").exists()
        assert write["descriptions"]["en"] == "Blackbird (en)."

    async def test_local_wikipedia_picture_is_never_downloaded(self, tmp_path: Path) -> None:
        db = FakeDatabase(_species_row())

        def local(lang: str) -> dict[str, Any]:
            return _summary(lang, image=LOCAL_IMAGE)

        result, _ = await _run(db, tmp_path, summary=local)

        (write,) = db.writes
        assert "image_path" not in write
        assert result.image_path is None

    async def test_failed_download_leaves_no_image(self, tmp_path: Path) -> None:
        db = FakeDatabase(_species_row())
        result, _ = await _run(db, tmp_path, summary=_summary, download=False)
        (write,) = db.writes
        assert "image_path" not in write
        assert result.image_path is None

    async def test_language_that_fails_now_keeps_its_earlier_description(
        self, tmp_path: Path
    ) -> None:
        """A refetch replaces a language only by a new successful answer."""

        def source(url: str) -> dict[str, str]:
            return {
                "url": url,
                "license": TEXT_LICENSE,
                "license_url": wiki_enricher.TEXT_LICENSE_URL,
            }

        row = _species_row(descriptions={"en": "Old text.", "de": "Alter Text."})
        row.description_sources = {
            "en": source("https://en.wikipedia.org/wiki/Old"),
            "de": source("https://de.wikipedia.org/wiki/Alt"),
        }
        db = FakeDatabase(row)

        def german_fails(lang: str) -> dict[str, Any] | None:
            # No article in one language (404) ends as None
            return _summary(lang) if lang == "en" else None

        result, _ = await _run(db, tmp_path, summary=german_fails)

        (write,) = db.writes
        assert write["descriptions"] == {"en": "Blackbird (en).", "de": "Alter Text."}
        assert write["description_sources"] == {
            "en": source("https://en.wikipedia.org/wiki/Blackbird"),
            "de": source("https://de.wikipedia.org/wiki/Alt"),
        }
        assert result.descriptions == write["descriptions"]
        assert result.description_sources == write["description_sources"]
        # The row that was read is not changed behind the caller's back
        assert row.descriptions == {"en": "Old text.", "de": "Alter Text."}

    async def test_nothing_found_writes_nothing(self, tmp_path: Path) -> None:
        db = FakeDatabase(_species_row())
        await _run(db, tmp_path, summary=None)
        assert db.writes == []

    async def test_db_error_propagates_to_caller(self, tmp_path: Path) -> None:
        """BirdNET catches and logs; the enricher does not hide a database failure."""

        @asynccontextmanager
        async def broken() -> AsyncGenerator[Any]:
            raise ConnectionError("DB unavailable")
            yield  # pragma: no cover

        with (
            patch("silvasonic.core.enrichment.wiki_enricher.get_session", side_effect=broken),
            pytest.raises(ConnectionError),
        ):
            await _lookup(BLACKBIRD, tmp_path)


# ---------------------------------------------------------------------------
# §5  enrich_if_needed() — offline, and what is left to do
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
class TestUnreachable:
    """No answer from Wikipedia is not a lookup: nothing written, nothing remembered."""

    async def test_unreachable_writes_nothing_and_is_asked_again_at_once(
        self, tmp_path: Path
    ) -> None:
        db = FakeDatabase(_species_row())

        def offline(lang: str) -> Any:
            raise WikiUnreachableError("ConnectError: no route to host")

        with pytest.raises(WikiUnreachableError):
            await _run(db, tmp_path, summary=offline)

        assert db.writes == []
        assert "turdus-merula" not in wiki_enricher._next_attempt

        # Back online: no six-hour wait
        result, fetch = await _run(db, tmp_path, summary=_summary)
        assert fetch.await_count == 2
        assert result.descriptions["en"] == "Blackbird (en)."

    @pytest.mark.parametrize("failing", ["commons", "download"])
    async def test_picture_not_reachable_keeps_the_texts_and_asks_again(
        self, tmp_path: Path, failing: str
    ) -> None:
        """Commons or the picture server is down: keep the summaries, do not count the lookup."""
        db = FakeDatabase(_species_row())
        fetch, patches = _patched(db, summary=_summary)

        async def unreachable(*_args: Any) -> Any:
            raise WikiUnreachableError("HTTP 503 from Commons")

        target = (
            "silvasonic.core.enrichment.wiki_enricher.fetch_commons_attribution"
            if failing == "commons"
            else "silvasonic.core.enrichment.wiki_enricher._download_image"
        )
        swap = 2 if failing == "commons" else 3
        patches = (*patches[:swap], patch(target, side_effect=unreachable), *patches[swap + 1 :])

        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            pytest.raises(WikiUnreachableError),
        ):
            await _lookup(BLACKBIRD, tmp_path)

        (write,) = db.writes
        assert write["descriptions"] == {"en": "Blackbird (en).", "de": "Blackbird (de)."}
        assert "image_path" not in write
        assert "turdus-merula" not in wiki_enricher._next_attempt
        assert not (tmp_path / "wiki" / "img" / "turdus-merula.jpg").exists()

        # Back again: asked at once, no six-hour wait, and now with the picture
        result, fetch = await _run(db, tmp_path, summary=_summary)
        assert fetch.await_count == 2
        assert result.image_path is not None
        assert result.settled

    async def test_one_language_unreachable_keeps_nothing(self, tmp_path: Path) -> None:
        db = FakeDatabase(_species_row())

        def half(lang: str) -> Any:
            if lang == "de":
                raise WikiUnreachableError("ReadTimeout: timed out")
            return _summary(lang)

        with pytest.raises(WikiUnreachableError):
            await _run(db, tmp_path, summary=half)

        assert db.writes == []
        assert not (tmp_path / "wiki").exists()


@pytest.mark.unit
@pytest.mark.asyncio
class TestSettled:
    """``settled`` tells the enrichment task whether to queue the species again."""

    async def test_text_and_picture_settle_the_species(self, tmp_path: Path) -> None:
        result, _ = await _run(FakeDatabase(_species_row()), tmp_path, summary=_summary)
        assert result.settled

    async def test_species_without_picture_stays_open(self, tmp_path: Path) -> None:
        result, _ = await _run(
            FakeDatabase(_species_row()), tmp_path, summary=_summary, attribution=None
        )
        assert not result.settled

    async def test_species_without_article_stays_open(self, tmp_path: Path) -> None:
        result, _ = await _run(FakeDatabase(_species_row()), tmp_path, summary=None)
        assert not result.settled

    async def test_sound_class_is_settled_without_a_lookup(self, tmp_path: Path) -> None:
        db = FakeDatabase(_species_row("engine", category="other"))
        result, fetch = await _run(db, tmp_path, "Engine_Engine", summary=_summary)
        assert result.settled
        fetch.assert_not_awaited()

    async def test_complete_row_is_settled(self, tmp_path: Path) -> None:
        image = tmp_path / "wiki" / "img" / "turdus-merula.jpg"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"jpg")
        row = _species_row(
            descriptions={"de": "Eine Drossel."}, image_path="wiki/img/turdus-merula.jpg"
        )
        result, _ = await _run(FakeDatabase(row), tmp_path, summary=_summary)
        assert result.settled

    async def test_missing_species_row_is_not_settled(self, tmp_path: Path) -> None:
        result, _ = await _run(FakeDatabase(None), tmp_path, summary=_summary)
        assert not result.settled


# ---------------------------------------------------------------------------
# §6  _download_image() — a whole picture or none
# ---------------------------------------------------------------------------


class FakeImageServer:
    """Stands in for ``httpx.AsyncClient``: answers one picture request.

    ``stream`` hands the body out in chunks; ``get`` answers the same bytes
    at once.  Before each chunk ``seen`` records which files the image
    directory holds, so a half-written picture would show.  A chunk that is
    an exception is raised in its place.
    """

    def __init__(
        self,
        dest: Path,
        chunks: list[bytes | BaseException],
        *,
        status_code: int = 200,
        content_type: str | None = "image/jpeg",
        content_length: int | None = None,
    ) -> None:
        """Serve ``chunks`` for the picture that belongs at ``dest``."""
        self.dest = dest
        self.chunks = chunks
        self.status_code = status_code
        headers: dict[str, str] = {}
        if content_type is not None:
            headers["Content-Type"] = content_type
        if content_length is not None:
            headers["Content-Length"] = str(content_length)
        self.headers = httpx.Headers(headers)
        self.seen: list[list[str]] = []
        self.chunks_served = 0

    def __call__(self, **_client_options: Any) -> FakeImageServer:
        """``httpx.AsyncClient(...)``: every client is this one."""
        return self

    async def __aenter__(self) -> FakeImageServer:
        """Open nothing."""
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """Close nothing; an exception passes through."""
        return None

    def stream(self, method: str, _url: str) -> FakeImageServer:
        assert method == "GET"
        return self

    async def get(self, _url: str) -> FakeImageServer:
        return self

    @property
    def content(self) -> bytes:
        return b"".join(chunk for chunk in self.chunks if isinstance(chunk, bytes))

    async def aiter_bytes(self) -> AsyncGenerator[bytes]:
        for chunk in self.chunks:
            self.seen.append(sorted(path.name for path in self.dest.parent.iterdir()))
            if isinstance(chunk, BaseException):
                raise chunk
            self.chunks_served += 1
            yield chunk


@pytest.mark.unit
@pytest.mark.asyncio
class TestDownload:
    """A picture is stored whole, as a raster image of bounded size, or not at all."""

    @staticmethod
    def _dest(tmp_path: Path) -> Path:
        return tmp_path / "wiki" / "img" / "turdus-merula.jpg"

    @staticmethod
    async def _download(server: FakeImageServer) -> bool:
        with patch("silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", new=server):
            return await wiki_enricher._download_image(COMMONS_IMAGE, server.dest)

    async def test_picture_is_streamed_aside_and_then_put_in_place(self, tmp_path: Path) -> None:
        dest = self._dest(tmp_path)
        server = FakeImageServer(dest, [b"\xff\xd8first", b"second"])

        assert await self._download(server)

        assert dest.read_bytes() == b"\xff\xd8firstsecond"
        # While the body arrived, the picture itself was never there half-written
        assert len(server.seen) == 2
        assert all(dest.name not in names for names in server.seen)
        assert [path.name for path in dest.parent.iterdir()] == [dest.name]

    @pytest.mark.parametrize(
        "content_type",
        ["text/html; charset=utf-8", "application/json", "image/svg+xml", None],
    )
    async def test_answer_that_is_no_raster_image_is_refused_unread(
        self, tmp_path: Path, content_type: str | None
    ) -> None:
        dest = self._dest(tmp_path)
        server = FakeImageServer(dest, [b"<html>Wikimedia Error</html>"], content_type=content_type)

        assert not await self._download(server)

        assert server.chunks_served == 0
        assert list(dest.parent.iterdir()) == []

    async def test_picture_announced_above_the_limit_is_refused_unread(
        self, tmp_path: Path
    ) -> None:
        dest = self._dest(tmp_path)
        server = FakeImageServer(dest, [b"\xff\xd8"], content_length=11)

        with patch.object(wiki_enricher, "_MAX_IMAGE_BYTES", 10, create=True):
            assert not await self._download(server)

        assert server.chunks_served == 0
        assert list(dest.parent.iterdir()) == []

    async def test_picture_growing_past_the_limit_is_dropped_and_the_old_one_stays(
        self, tmp_path: Path
    ) -> None:
        """No Content-Length: the limit holds while reading, and a refetch destroys nothing."""
        dest = self._dest(tmp_path)
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"old-whole-picture")
        server = FakeImageServer(dest, [b"12345678", b"9012", b"never read"])

        with patch.object(wiki_enricher, "_MAX_IMAGE_BYTES", 10, create=True):
            assert not await self._download(server)

        assert server.chunks_served == 2
        assert dest.read_bytes() == b"old-whole-picture"
        assert [path.name for path in dest.parent.iterdir()] == [dest.name]

    async def test_picture_exactly_at_the_limit_is_kept(self, tmp_path: Path) -> None:
        dest = self._dest(tmp_path)
        server = FakeImageServer(dest, [b"12345", b"67890"], content_length=10)

        with patch.object(wiki_enricher, "_MAX_IMAGE_BYTES", 10, create=True):
            assert await self._download(server)

        assert dest.read_bytes() == b"1234567890"

    async def test_interrupted_transfer_leaves_no_file(self, tmp_path: Path) -> None:
        """A truncated file would count as the picture for ever.

        A lost connection is no verdict on the picture: the caller backs off
        and asks again instead of counting the lookup.
        """
        dest = self._dest(tmp_path)
        server = FakeImageServer(
            dest, [b"\xff\xd8half", httpx.ReadError("connection reset by peer")]
        )

        with pytest.raises(WikiUnreachableError, match="ReadError"):
            await self._download(server)

        assert list(dest.parent.iterdir()) == []

    @pytest.mark.parametrize("status_code", [429, 500, 503])
    async def test_server_error_for_the_picture_is_unreachable(
        self, tmp_path: Path, status_code: int
    ) -> None:
        """A rate limit or a server error says "not now", not "no picture"."""
        dest = self._dest(tmp_path)
        server = FakeImageServer(dest, [b"busy"], status_code=status_code, content_type="text/html")

        with pytest.raises(WikiUnreachableError, match=str(status_code)):
            await self._download(server)

        assert list(dest.parent.iterdir()) == []

    async def test_cancelled_download_leaves_no_file(self, tmp_path: Path) -> None:
        """BirdNET stops mid-download: the cancellation passes on, the partial file goes."""
        dest = self._dest(tmp_path)
        server = FakeImageServer(dest, [b"\xff\xd8half", asyncio.CancelledError()])

        with pytest.raises(asyncio.CancelledError):
            await self._download(server)

        assert list(dest.parent.iterdir()) == []

    async def test_empty_answer_is_no_picture(self, tmp_path: Path) -> None:
        dest = self._dest(tmp_path)
        server = FakeImageServer(dest, [])

        assert not await self._download(server)

        assert list(dest.parent.iterdir()) == []

    async def test_failed_status_leaves_no_file(self, tmp_path: Path) -> None:
        dest = self._dest(tmp_path)
        server = FakeImageServer(dest, [b"Not found"], status_code=404, content_type="text/html")

        assert not await self._download(server)

        assert list(dest.parent.iterdir()) == []

    async def test_leftover_of_a_crashed_download_is_not_the_picture(self, tmp_path: Path) -> None:
        """What a crash left of a download neither counts as the picture nor stays."""
        dest = self._dest(tmp_path)
        leftover = dest.with_name(dest.name + ".part")
        leftover.parent.mkdir(parents=True)
        leftover.write_bytes(b"\xff\xd8truncated")
        db = FakeDatabase(_species_row())
        server = FakeImageServer(dest, [b"\xff\xd8whole-picture"])

        with (
            patch("silvasonic.core.enrichment.wiki_enricher.get_session", side_effect=db.session),
            patch(
                "silvasonic.core.enrichment.wiki_enricher.fetch_wiki_summary",
                new=AsyncMock(side_effect=lambda _name, lang: _summary(lang)),
            ),
            patch(
                "silvasonic.core.enrichment.wiki_enricher.fetch_commons_attribution",
                new=AsyncMock(return_value=ATTRIBUTION),
            ),
            patch("silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", new=server),
        ):
            result = await _lookup(BLACKBIRD, tmp_path)

        assert server.chunks_served == 1  # the leftover did not pass for the picture
        assert result.image_path == "wiki/img/turdus-merula.jpg"
        assert dest.read_bytes() == b"\xff\xd8whole-picture"
        assert [path.name for path in dest.parent.iterdir()] == [dest.name]


# ---------------------------------------------------------------------------
# §  Picture URLs as Wikipedia's REST API names them
# ---------------------------------------------------------------------------

#: Query the REST API appends to every picture URL it names (since 2026)
UTM = "?utm_source=en.wikipedia.org&utm_campaign=api&utm_content="
GREENFINCH = "Chloris chloris_European Greenfinch"
GREENFINCH_NAME = "Chloris_chloris_%28profile%29.jpg"
GREENFINCH_ORIGINAL = (
    f"https://upload.wikimedia.org/wikipedia/commons/2/29/{GREENFINCH_NAME}{UTM}thumbnail_unscaled"
)
GREENFINCH_THUMB = (
    f"https://thumb.wikimedia.org/wikipedia/commons/thumb/2/29/{GREENFINCH_NAME}/"
    f"330px-{GREENFINCH_NAME}{UTM}thumbnail"
)
GREENFINCH_960 = (
    "https://upload.wikimedia.org/wikipedia/commons/thumb/2/29/"
    f"{GREENFINCH_NAME}/960px-{GREENFINCH_NAME}"
)
#: An SVG original: the REST API names a PNG rendering on the thumb host
SVG_ORIGINAL = (
    "https://thumb.wikimedia.org/wikipedia/commons/thumb/b/b4/Bird_icon.svg/"
    f"1280px-Bird_icon.svg.png{UTM}thumbnail_unscaled"
)


@pytest.mark.unit
class TestRestApiPictureUrls:
    """Query and fragment never reach a file name, a Commons title or a download.

    Regression: the REST API began to append ``?utm_source=…`` to picture
    URLs; the query ended up in the Commons title, Commons knew no such file,
    and no species got a picture (station on v0.9.1, 2026-12-07).
    """

    @pytest.mark.parametrize(
        ("url", "title"),
        [
            (GREENFINCH_ORIGINAL, "File:Chloris_chloris_(profile).jpg"),
            (GREENFINCH_THUMB, "File:Chloris_chloris_(profile).jpg"),
            (f"{COMMONS_IMAGE}{UTM}thumbnail_unscaled#top", "File:Blackbird.jpg"),
            (SVG_ORIGINAL, "File:Bird_icon.svg"),
            (
                "https://upload.wikimedia.org/wikipedia/commons/c/c4/Pica_pica.PNG?x=1",
                "File:Pica_pica.PNG",
            ),
        ],
    )
    def test_commons_title_has_no_query(self, url: str, title: str) -> None:
        assert _commons_file_name(url) == title

    @pytest.mark.parametrize(
        ("url", "thumb"),
        [
            (GREENFINCH_ORIGINAL, GREENFINCH_960),
            (
                GREENFINCH_THUMB,
                GREENFINCH_960.replace("https://upload.", "https://thumb."),
            ),
            (
                f"https://upload.wikimedia.org/wikipedia/commons/c/c4/Pica_pica.png{UTM}x",
                "https://upload.wikimedia.org/wikipedia/commons/thumb/c/c4/Pica_pica.png/"
                "960px-Pica_pica.png",
            ),
            (
                SVG_ORIGINAL,
                "https://thumb.wikimedia.org/wikipedia/commons/thumb/b/b4/Bird_icon.svg/"
                "960px-Bird_icon.svg.png",
            ),
        ],
    )
    def test_thumbnail_url_has_no_query_and_a_served_width(self, url: str, thumb: str) -> None:
        assert _make_thumb_url(url) == thumb

    def test_file_type_with_another_thumbnail_name_gives_no_thumbnail(self) -> None:
        """A TIFF's thumbnail is ``lossy-page1-…tif.jpg``: the article's own is taken."""
        tif = f"https://upload.wikimedia.org/wikipedia/commons/1/12/Owl.tif{UTM}x"
        assert _make_thumb_url(tif) is None

    @pytest.mark.parametrize(
        "url",
        [
            # A language Wikipedia's own upload, with or without query
            f"{LOCAL_IMAGE}{UTM}thumbnail_unscaled",
            "https://thumb.wikimedia.org/wikipedia/en/thumb/b/ba/Flag.svg/1280px-Flag.svg.png",
            # The Commons path in another host's path, query or fragment
            "https://example.com/upload.wikimedia.org/wikipedia/commons/a/a9/X.jpg",
            "https://example.com/x.jpg?u=upload.wikimedia.org/wikipedia/commons/a/a9/X.jpg",
            "javascript://upload.wikimedia.org/wikipedia/commons/a/a9/X.jpg",
            "https://upload.wikimedia.org/wikipedia/commons/",
            "https://upload.wikimedia.org/wikipedia/commons/a/X.jpg",
            "",
            None,
        ],
    )
    def test_only_commons_files_count(self, url: str | None) -> None:
        assert not wiki_enricher._is_commons(url)
        assert _commons_file_name(str(url or "")) is None
        assert _make_thumb_url(str(url or "")) is None

    @pytest.mark.parametrize(
        ("url", "suffix"),
        [
            (GREENFINCH_960, ".jpg"),
            ("https://upload.wikimedia.org/x/960px-Bird.JPEG", ".jpg"),
            ("https://thumb.wikimedia.org/x/960px-Bird_icon.svg.png", ".png"),
            ("https://upload.wikimedia.org/x/960px-Bird.webp", ".webp"),
            ("https://upload.wikimedia.org/x/Bird.svg", None),
            ("https://upload.wikimedia.org/x/Bird.tif", None),
        ],
    )
    def test_picture_is_stored_under_a_suffix_the_api_serves(
        self, url: str, suffix: str | None
    ) -> None:
        assert wiki_enricher._stored_suffix(url) == suffix


class PlayedWikimedia:
    """Wikipedia, Commons and the picture servers, answering as they do today.

    Summaries name their pictures with the REST API's tracking query.
    Commons knows a file only by its exact title, as the real API does: a
    title with a query in it is a missing page without ``imageinfo``.
    Pictures are served only in Wikimedia's standard widths, others get 400.
    """

    PICTURE = b"\xff\xd8greenfinch-960"
    SMALL_PICTURE = b"\xff\xd8greenfinch-330"

    def __init__(
        self,
        *,
        original_width: int = 3508,
        report_width: bool = True,
        status: dict[int, int] | None = None,
    ) -> None:
        """Serve the greenfinch; thumbnails wider than ``original_width`` get 400.

        ``report_width`` puts the original's width into the summary;
        ``status`` answers a thumbnail width with that HTTP status instead.
        """
        self.original_width = original_width
        self.report_width = report_width
        self.status = status or {}
        self.requests: list[httpx.URL] = []
        self.real_client = httpx.AsyncClient

    @property
    def picture_requests(self) -> list[str]:
        """Requests to the picture hosts, in order."""
        return [
            str(url)
            for url in self.requests
            if url.host.endswith("wikimedia.org") and url.host != "commons.wikimedia.org"
        ]

    def client(self, **kwargs: Any) -> httpx.AsyncClient:
        return self.real_client(transport=httpx.MockTransport(self.answer), **kwargs)

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.url)
        url = request.url
        if url.host.endswith("wikipedia.org"):
            return httpx.Response(
                200,
                json={
                    "extract": "The European greenfinch is a small passerine bird.",
                    "description": "Species of bird",
                    "thumbnail": {"source": GREENFINCH_THUMB, "width": 330},
                    "originalimage": {
                        "source": GREENFINCH_ORIGINAL,
                        **({"width": self.original_width} if self.report_width else {}),
                    },
                    "content_urls": {
                        "desktop": {"page": f"https://{url.host}/wiki/European_greenfinch"}
                    },
                },
            )
        if url.host == "commons.wikimedia.org":
            title = url.params["titles"]
            if title != "File:Chloris_chloris_(profile).jpg":
                return httpx.Response(
                    200, json={"query": {"pages": {"-1": {"title": title, "missing": ""}}}}
                )
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": {
                            "7": {
                                "imageinfo": [
                                    {
                                        "descriptionurl": "https://commons.wikimedia.org/wiki/"
                                        "File:Chloris_chloris_(profile).jpg",
                                        "extmetadata": {
                                            "Artist": {"value": "<a href='x'>A. Photographer</a>"},
                                            "LicenseShortName": {"value": "CC BY 4.0"},
                                            "LicenseUrl": {
                                                "value": "https://creativecommons.org/licenses/by/4.0"
                                            },
                                        },
                                    }
                                ]
                            }
                        }
                    }
                },
            )
        if url.host in ("upload.wikimedia.org", "thumb.wikimedia.org"):
            width = int(url.path.rsplit("/", 1)[-1].split("px-", 1)[0])
            if width in self.status:
                return httpx.Response(self.status[width], text="<html>Busy</html>")
            if width not in (330, 500, 960, 1280) or width > self.original_width:
                return httpx.Response(400, text="<html>Bad request</html>")
            picture = self.PICTURE if width == 960 else self.SMALL_PICTURE
            return httpx.Response(200, content=picture, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)


@pytest.mark.unit
class TestPictureFromRestApiAnswers:
    """A lookup over played HTTP answers stores picture and attribution."""

    async def _enrich(self, tmp_path: Path, wikimedia: PlayedWikimedia) -> FakeDatabase:
        db = FakeDatabase(
            _species_row("chloris-chloris", scientific_name="Chloris chloris"),
        )
        with (
            patch("silvasonic.core.enrichment.wiki_enricher.get_session", side_effect=db.session),
            patch.object(wiki_enricher.httpx, "AsyncClient", new=wikimedia.client),
        ):
            result = await _lookup(GREENFINCH, tmp_path)
        assert result.settled
        return db

    async def test_picture_and_attribution_are_stored(self, tmp_path: Path) -> None:
        wikimedia = PlayedWikimedia()

        db = await self._enrich(tmp_path, wikimedia)

        (write,) = db.writes
        assert write["image_path"] == "wiki/img/chloris-chloris.jpg"
        assert write["image_license"] == "CC BY 4.0"
        assert write["image_author"] == "A. Photographer"
        assert write["image_source"] == (
            "https://commons.wikimedia.org/wiki/File:Chloris_chloris_(profile).jpg"
        )
        assert (tmp_path / "wiki/img/chloris-chloris.jpg").read_bytes() == wikimedia.PICTURE
        downloads = [url for url in wikimedia.requests if url.host.endswith("wikimedia.org")]
        assert [str(url) for url in downloads if "commons." not in url.host] == [GREENFINCH_960]

    async def test_original_narrower_than_960_px_takes_the_articles_thumbnail(
        self, tmp_path: Path
    ) -> None:
        """The summary says the original is 600 px wide: no 960 px rendering is asked for."""
        wikimedia = PlayedWikimedia(original_width=600)

        db = await self._enrich(tmp_path, wikimedia)

        (write,) = db.writes
        assert write["image_path"] == "wiki/img/chloris-chloris.jpg"
        assert (tmp_path / "wiki/img/chloris-chloris.jpg").read_bytes() == wikimedia.SMALL_PICTURE
        assert wikimedia.picture_requests == [GREENFINCH_THUMB.split("?", 1)[0]]

    async def test_refused_960_px_rendering_takes_the_articles_thumbnail(
        self, tmp_path: Path
    ) -> None:
        """No width in the summary: Wikimedia's 400 for the upscale, then the article's own."""
        wikimedia = PlayedWikimedia(original_width=600, report_width=False)

        await self._enrich(tmp_path, wikimedia)

        assert (tmp_path / "wiki/img/chloris-chloris.jpg").read_bytes() == wikimedia.SMALL_PICTURE
        assert wikimedia.picture_requests == [GREENFINCH_960, GREENFINCH_THUMB.split("?", 1)[0]]

    @pytest.mark.parametrize("status_code", [429, 503])
    async def test_960_px_rendering_not_now_takes_the_articles_thumbnail(
        self, tmp_path: Path, status_code: int
    ) -> None:
        """A rate limit or server error on one rendering does not hold up the picture."""
        wikimedia = PlayedWikimedia(status={960: status_code})

        db = await self._enrich(tmp_path, wikimedia)

        (write,) = db.writes
        assert write["image_license"] == "CC BY 4.0"
        assert (tmp_path / "wiki/img/chloris-chloris.jpg").read_bytes() == wikimedia.SMALL_PICTURE
        assert wikimedia.picture_requests == [GREENFINCH_960, GREENFINCH_THUMB.split("?", 1)[0]]

    async def test_every_rendering_not_now_is_unreachable_and_keeps_the_text(
        self, tmp_path: Path
    ) -> None:
        """Nothing came through for now: the texts are written, the lookup does not count."""
        wikimedia = PlayedWikimedia(status={960: 503, 330: 429})
        db = FakeDatabase(_species_row("chloris-chloris", scientific_name="Chloris chloris"))

        with (
            patch("silvasonic.core.enrichment.wiki_enricher.get_session", side_effect=db.session),
            patch.object(wiki_enricher.httpx, "AsyncClient", new=wikimedia.client),
            pytest.raises(WikiUnreachableError, match="429"),
        ):
            await _lookup(GREENFINCH, tmp_path)

        (write,) = db.writes
        assert "image_path" not in write
        assert write["descriptions"]["en"].startswith("The European greenfinch")
        assert not (tmp_path / "wiki/img").exists() or not any((tmp_path / "wiki/img").iterdir())
        assert "chloris-chloris" not in wiki_enricher._next_attempt


@pytest.mark.unit
class TestCandidatesAndHosts:
    """Which URLs count as Commons files, and which renderings are tried."""

    @pytest.mark.parametrize(
        "url",
        [
            # Userinfo naming the Commons host, the real host elsewhere
            "https://upload.wikimedia.org@evil.example/wikipedia/commons/a/a9/X.jpg",
            # Look-alike hosts
            "https://upload.wikimedia.org.evil.example/wikipedia/commons/a/a9/X.jpg",
            "https://upload.wikimedia.org./wikipedia/commons/a/a9/X.jpg",
            "https://commons.wikimedia.org/wikipedia/commons/a/a9/X.jpg",
            # Dot segments and hash directories that are none
            "https://upload.wikimedia.org/wikipedia/commons/../a/a9/X.jpg",
            "https://upload.wikimedia.org/wikipedia/commons/thumb/../../en/X.jpg/960px-X.jpg",
            "https://upload.wikimedia.org/wikipedia/commons/thumb/a/X.jpg",
            "https://upload.wikimedia.org/wikipedia/commons/g/gg/X.jpg",
        ],
    )
    def test_no_commons_file(self, url: str) -> None:
        assert not wiki_enricher._is_commons(url)
        assert _commons_file_name(url) is None

    def test_userinfo_and_port_are_dropped_from_what_is_requested(self) -> None:
        url = "http://someone@UPLOAD.wikimedia.org:8443/wikipedia/commons/a/a9/X.jpg?x=1"
        assert _commons_file_name(url) == "File:X.jpg"
        assert _make_thumb_url(url) == (
            "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a9/X.jpg/960px-X.jpg"
        )

    def test_thumbnail_of_another_file_is_never_a_candidate(self) -> None:
        """The attribution read is that of the original; another file's picture would wear it."""
        source = {
            "original_image_url": f"{COMMONS_IMAGE}{UTM}thumbnail_unscaled",
            "original_image_width": 400,
            "thumbnail_url": "https://thumb.wikimedia.org/wikipedia/commons/thumb/b/b1/"
            f"Other.jpg/330px-Other.jpg{UTM}thumbnail",
        }
        assert wiki_enricher._download_candidates(source) == []

    def test_wide_original_tries_960_px_then_the_articles_thumbnail(self) -> None:
        source = {
            "original_image_url": GREENFINCH_ORIGINAL,
            "original_image_width": 3508,
            "thumbnail_url": GREENFINCH_THUMB,
        }
        assert wiki_enricher._download_candidates(source) == [
            GREENFINCH_960,
            GREENFINCH_THUMB.split("?", 1)[0],
        ]


@pytest.mark.unit
@pytest.mark.asyncio
class TestDirectDbLookupWithoutSpeciesIdOf:
    """Processor enriches species across analyzers without cross-service species_id_of imports."""

    async def test_lookup_by_analyzer_and_label_without_species_id_of(self, tmp_path: Path) -> None:
        db = FakeDatabase(_species_row("turdus-merula", scientific_name="Turdus merula"))
        fetch, patches = _patched(db, summary=_summary)
        with patches[0], patches[1], patches[2], patches[3]:
            result = await enrich_if_needed(BLACKBIRD, tmp_path, analyzer="birdnet")

        (select_params,) = db.selects
        (select_sql,) = db.select_sqls
        where_clause = select_sql.split("WHERE", 1)[1]
        assert "species.analyzer =" in where_clause
        assert "species.label =" in where_clause
        assert "species.scientific_name" not in where_clause
        assert sorted(select_params.values()) == [BLACKBIRD, "birdnet"]
        assert fetch.await_count == 2
        assert result.image_path == "wiki/img/turdus-merula.jpg"
        assert result.settled is True

    async def test_lookup_by_explicit_species_id_without_species_id_of(
        self, tmp_path: Path
    ) -> None:
        pipistrelle = "Pipistrellus pipistrellus"
        db = FakeDatabase(
            _species_row("pipistrellus-pipistrellus", scientific_name=pipistrelle, category="bat")
        )
        fetch, patches = _patched(db, summary=_summary)
        with patches[0], patches[1], patches[2], patches[3]:
            result = await enrich_if_needed(
                pipistrelle,
                tmp_path,
                analyzer="bats",
                species_id="pipistrellus-pipistrellus",
            )

        (select_params,) = db.selects
        (select_sql,) = db.select_sqls
        where_clause = select_sql.split("WHERE", 1)[1]
        assert "species.analyzer =" in where_clause
        assert "species.id =" in where_clause
        assert sorted(select_params.values()) == ["bats", "pipistrellus-pipistrellus"]
        assert fetch.await_count == 2
        assert result.image_path == "wiki/img/pipistrellus-pipistrellus.jpg"
        assert result.settled is True
