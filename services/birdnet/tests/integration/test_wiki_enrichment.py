"""Wikipedia enrichment compatibility of BirdNET-registered species rows.

Species portrait fetching runs solely in ``silvasonic-processor.service``
(ADR-0042 §2.10, S6-2).  These integration tests verify that ``species`` rows
inserted by BirdNET's ``ensure_species`` are picked up cleanly by core's
``labels_to_enrich`` / ``EnrichmentTask`` (which Processor runs), with only the
HTTP client replaced.  No test uses the network.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Generator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from silvasonic.birdnet.species import (
    ANALYZER,
    ModelLabel,
    ensure_species,
    label_species_id,
    split_label,
)
from silvasonic.core.database.check import check_database_connection
from silvasonic.core.database.models.species import Species
from silvasonic.core.database.session import get_session
from silvasonic.core.enrichment import wiki_enricher
from silvasonic.core.enrichment.enrichment_task import EnrichmentTask
from silvasonic.core.enrichment.wiki_enricher import (
    TEXT_LICENSE,
    ImageAttribution,
    WikiEnrichmentResult,
    enrich_if_needed,
    labels_to_enrich,
)
from silvasonic.core.schemas.species import SpeciesCategory
from sqlalchemy import update

BLACKBIRD = "Turdus merula_Common Blackbird"
LABEL_SET = "birdnet-plus-3-0-global-12k"


def _label(raw: str, category: SpeciesCategory = "bird") -> ModelLabel:
    scientific, common = split_label(raw)
    return ModelLabel(
        label=raw,
        scientific_name=scientific,
        category=category,
        common_names={"en": common} if common else {},
    )


IMAGE_URL = "https://upload.wikimedia.org/wikipedia/commons/a/a9/Blackbird.jpg"
ATTRIBUTION = ImageAttribution(
    author="Andreas Trepte",
    license="CC BY-SA 2.5",
    license_url="https://creativecommons.org/licenses/by-sa/2.5",
    page_url="https://commons.wikimedia.org/wiki/File:Blackbird.jpg",
)


async def _fake_fetch(_name: str, lang: str) -> dict[str, Any]:
    return {
        "extract": f"Blackbird ({lang}).",
        "thumbnail_url": None,
        "original_image_url": IMAGE_URL,
        "wiki_page_url": f"https://{lang}.wikipedia.org/wiki/Blackbird",
        "short_description": "",
    }


async def _enrich(label: str, workspace: Path) -> WikiEnrichmentResult:
    """BirdNET's lookup of one label."""
    return await enrich_if_needed(
        label, workspace, analyzer=ANALYZER, species_id_of=label_species_id
    )


async def _fake_download(_url: str, dest: Path) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"\xff\xd8fake-jpeg")
    return True


@pytest.mark.integration
async def test_enrichment_is_stored_and_then_served_from_the_row(
    station_db: Path, tmp_path: Path
) -> None:
    """The first lookup fills the registered species row; the second needs no network."""
    await check_database_connection()
    wiki_enricher._next_attempt.clear()

    async with get_session() as session:
        await ensure_species(session, [_label(BLACKBIRD)], LABEL_SET)
        await session.commit()

    fetch = AsyncMock(side_effect=_fake_fetch)
    with (
        patch("silvasonic.core.enrichment.wiki_enricher.fetch_wiki_summary", new=fetch),
        patch(
            "silvasonic.core.enrichment.wiki_enricher.fetch_commons_attribution",
            new=AsyncMock(return_value=ATTRIBUTION),
        ),
        patch("silvasonic.core.enrichment.wiki_enricher._download_image", new=_fake_download),
        patch("silvasonic.core.enrichment.wiki_enricher.asyncio.sleep", new=AsyncMock()),
    ):
        first = await _enrich(BLACKBIRD, tmp_path)
        second = await _enrich(BLACKBIRD, tmp_path)

    assert fetch.await_count == 2  # EN + DE, once
    assert first.image_path == second.image_path == "wiki/img/turdus-merula.jpg"
    assert (tmp_path / "wiki" / "img" / "turdus-merula.jpg").exists()

    async with get_session() as session:
        row = await session.get(Species, "turdus-merula")

    assert row is not None
    assert row.descriptions == {"en": "Blackbird (en).", "de": "Blackbird (de)."}
    assert row.description_sources["en"]["url"] == "https://en.wikipedia.org/wiki/Blackbird"
    assert row.description_sources["en"]["license"] == TEXT_LICENSE
    assert row.image_path == "wiki/img/turdus-merula.jpg"
    assert row.image_source == ATTRIBUTION.page_url
    assert row.image_author == "Andreas Trepte"
    assert row.image_license == "CC BY-SA 2.5"
    assert row.image_license_url == "https://creativecommons.org/licenses/by-sa/2.5"
    # What BirdNET registered is untouched
    assert row.common_names == {"en": "Common Blackbird"}
    assert row.category == "bird"


@pytest.mark.integration
async def test_another_spelling_of_the_species_finds_its_row(
    station_db: Path, tmp_path: Path
) -> None:
    """The row is found by the species, not by the label text.

    A station that changes its model keeps its species rows; the new label
    set may give the same species another common name.
    """
    await check_database_connection()
    wiki_enricher._next_attempt.clear()
    async with get_session() as session:
        await ensure_species(session, [_label(BLACKBIRD)], LABEL_SET)
        await session.commit()

    with (
        patch(
            "silvasonic.core.enrichment.wiki_enricher.fetch_wiki_summary",
            new=AsyncMock(side_effect=_fake_fetch),
        ),
        patch(
            "silvasonic.core.enrichment.wiki_enricher.fetch_commons_attribution",
            new=AsyncMock(return_value=ATTRIBUTION),
        ),
        patch("silvasonic.core.enrichment.wiki_enricher._download_image", new=_fake_download),
        patch("silvasonic.core.enrichment.wiki_enricher.asyncio.sleep", new=AsyncMock()),
    ):
        result = await _enrich("Turdus merula_Eurasian Blackbird", tmp_path)

    assert result.settled is True
    async with get_session() as session:
        row = await session.get(Species, "turdus-merula")
    assert row is not None
    assert row.descriptions == {"en": "Blackbird (en).", "de": "Blackbird (de)."}
    # The label the row was registered under stays
    assert row.label == BLACKBIRD


@pytest.mark.integration
async def test_label_without_a_species_row_is_left_alone(station_db: Path, tmp_path: Path) -> None:
    """Enrichment never creates a species row and asks nothing without one."""
    await check_database_connection()
    wiki_enricher._next_attempt.clear()

    fetch = AsyncMock(side_effect=_fake_fetch)
    with patch("silvasonic.core.enrichment.wiki_enricher.fetch_wiki_summary", new=fetch):
        await _enrich(BLACKBIRD, tmp_path)

    fetch.assert_not_awaited()
    async with get_session() as session:
        assert await session.get(Species, "turdus-merula") is None


# ---------------------------------------------------------------------------
# The background task, with only the HTTP client replaced
# ---------------------------------------------------------------------------

ROBIN = "Erithacus rubecula_European Robin"
COMMONS_FILE_PAGE = "https://commons.wikimedia.org/wiki/File:Blackbird.jpg"


class FakePicture:
    """A streamed HTTP response carrying a small JPEG in two chunks."""

    def __init__(self, status_code: int) -> None:
        """Answer with ``status_code``."""
        self.status_code = status_code
        self.headers = httpx.Headers({"Content-Type": "image/jpeg", "Content-Length": "11"})

    async def __aenter__(self) -> FakePicture:
        """Open nothing."""
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """Close nothing."""
        return None

    async def aiter_bytes(self) -> AsyncGenerator[bytes]:
        yield b"\xff\xd8"
        yield b"fake-jpeg"


class FakeWikimedia:
    """Stands in for ``httpx.AsyncClient``: answers by URL and records every request."""

    def __init__(self, *, licensed: bool = True, online: bool = True) -> None:
        """Serve the blackbird; ``licensed`` and ``online`` shape the answers."""
        self.licensed = licensed
        self.online = online
        self.requests: list[str] = []

    def __call__(self, **_client_options: Any) -> FakeWikimedia:
        """``httpx.AsyncClient(...)``: every client is this one."""
        return self

    async def __aenter__(self) -> FakeWikimedia:
        """Open nothing."""
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """Close nothing; an exception from ``get`` passes through."""
        return None

    async def get(self, url: str, params: dict[str, str] | None = None) -> SimpleNamespace:
        self.requests.append(url)
        if not self.online:
            raise httpx.ConnectError("Network is unreachable")
        if "/api/rest_v1/page/summary/" in url:
            lang = url.split("//", 1)[1].split(".", 1)[0]
            return self._response(
                {
                    "extract": f"<b>Blackbird</b> ({lang}).",
                    "description": "Species of true thrush",
                    "originalimage": {"source": IMAGE_URL},
                    "content_urls": {
                        "desktop": {"page": f"https://{lang}.wikipedia.org/wiki/Blackbird"}
                    },
                }
            )
        if url == "https://commons.wikimedia.org/w/api.php":
            assert params is not None and params["titles"] == "File:Blackbird.jpg"
            metadata = {"Artist": {"value": '<a href="//commons…/User:Merops">Andreas Trepte</a>'}}
            if self.licensed:
                metadata["LicenseShortName"] = {"value": "CC BY-SA 2.5"}
                metadata["LicenseUrl"] = {"value": "https://creativecommons.org/licenses/by-sa/2.5"}
            image_info = {"descriptionurl": COMMONS_FILE_PAGE, "extmetadata": metadata}
            return self._response({"query": {"pages": {"1": {"imageinfo": [image_info]}}}})
        return SimpleNamespace(status_code=404)

    def stream(self, method: str, url: str) -> FakePicture:
        """The picture download: a streamed JPEG for a Commons thumbnail, else 404."""
        assert method == "GET"
        self.requests.append(url)
        found = url.startswith("https://upload.wikimedia.org/wikipedia/commons/thumb/")
        return FakePicture(200 if found else 404)

    @staticmethod
    def _response(data: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(status_code=200, json=lambda: data)


@contextmanager
def _real_lookup(wikimedia: FakeWikimedia) -> Generator[None]:
    """Run core enrichment against ``FakeWikimedia`` without live network I/O."""
    with patch("silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", new=wikimedia):
        yield


async def _register(*labels: str | ModelLabel) -> None:
    await check_database_connection()
    wiki_enricher._next_attempt.clear()
    model_labels = [_label(item) if isinstance(item, str) else item for item in labels]
    async with get_session() as session:
        await ensure_species(session, model_labels, LABEL_SET)
        await session.commit()


async def _until(condition: Any, timeout_s: float = 10.0) -> None:
    async def poll() -> None:
        while not condition():
            await asyncio.sleep(0.02)

    await asyncio.wait_for(poll(), timeout=timeout_s)


@pytest.mark.integration
async def test_task_stores_text_and_picture_with_author_and_licence(
    station_db: Path, tmp_path: Path
) -> None:
    """A species left without description is found at start and filled from the APIs."""
    await _register(BLACKBIRD)
    wikimedia = FakeWikimedia()
    task = EnrichmentTask(tmp_path, ANALYZER, label_species_id)

    with _real_lookup(wikimedia):
        task.start()  # nothing is handed over: the seed finds the blackbird
        try:
            await _until(lambda: any("upload.wikimedia.org" in url for url in wikimedia.requests))
            await _until(lambda: not task.pending)
        finally:
            await task.stop()

    async with get_session() as session:
        row = await session.get(Species, "turdus-merula")

    assert row is not None
    assert row.descriptions == {"en": "Blackbird (en).", "de": "Blackbird (de)."}  # plain text
    assert row.description_sources["de"] == {
        "url": "https://de.wikipedia.org/wiki/Blackbird",
        "license": TEXT_LICENSE,
        "license_url": "https://creativecommons.org/licenses/by-sa/4.0/",
    }
    assert row.image_path == "wiki/img/turdus-merula.jpg"
    assert row.image_source == COMMONS_FILE_PAGE
    assert row.image_author == "Andreas Trepte"
    assert row.image_license == "CC BY-SA 2.5"
    assert row.image_license_url == "https://creativecommons.org/licenses/by-sa/2.5"
    assert (tmp_path / "wiki" / "img" / "turdus-merula.jpg").read_bytes() == b"\xff\xd8fake-jpeg"
    assert await labels_to_enrich(ANALYZER) == []


@pytest.mark.integration
async def test_task_keeps_no_picture_whose_licence_commons_does_not_name(
    station_db: Path, tmp_path: Path
) -> None:
    """Text is stored; the picture is neither downloaded nor referenced."""
    await _register(BLACKBIRD)
    wikimedia = FakeWikimedia(licensed=False)
    task = EnrichmentTask(tmp_path, ANALYZER, label_species_id)

    with _real_lookup(wikimedia):
        task.start()
        try:
            await _until(lambda: "https://commons.wikimedia.org/w/api.php" in wikimedia.requests)
            await _until(lambda: not task.pending)
        finally:
            await task.stop()

    async with get_session() as session:
        row = await session.get(Species, "turdus-merula")

    assert row is not None
    assert row.descriptions["en"] == "Blackbird (en)."
    assert row.image_path is None
    assert row.image_source is None
    assert row.image_author is None
    assert row.image_license is None
    assert row.image_license_url is None
    assert not any("upload.wikimedia.org" in url for url in wikimedia.requests)
    assert not (tmp_path / "wiki").exists()
    # Still open: a later lookup may find a licensed picture
    assert await labels_to_enrich(ANALYZER) == [BLACKBIRD]


@pytest.mark.integration
async def test_offline_station_keeps_the_species_queued_and_the_row_untouched(
    station_db: Path, tmp_path: Path
) -> None:
    """Without internet the task waits; nothing is written and nothing is lost."""
    await _register(BLACKBIRD)
    wikimedia = FakeWikimedia(online=False)
    task = EnrichmentTask(tmp_path, ANALYZER, label_species_id)

    with _real_lookup(wikimedia):
        task.start()
        try:
            await _until(lambda: len(wikimedia.requests) >= 2)  # EN and DE, both refused
            await asyncio.sleep(0.05)
            assert task.running  # backing off, not dead
            assert task.pending == (BLACKBIRD,)
        finally:
            await task.stop()

    async with get_session() as session:
        row = await session.get(Species, "turdus-merula")
    assert row is not None
    assert row.descriptions == {}
    assert row.image_path is None
    assert len(wikimedia.requests) == 2  # no retry storm during the pause
    assert "turdus-merula" not in wiki_enricher._next_attempt


@pytest.mark.integration
async def test_seed_lists_species_lacking_description_or_picture(station_db: Path) -> None:
    """Sound classes and complete rows are left out; a missing picture alone is enough."""
    great_tit = "Parus major_Great Tit"
    await _register(
        BLACKBIRD,
        ROBIN,
        great_tit,
        _label("Engine_Engine", "environment"),
        _label("Human vocal_Human vocal", "environment"),
    )
    async with get_session() as session:
        await session.execute(
            update(Species)
            .where(Species.id == "erithacus-rubecula")
            .values(descriptions={"en": "A robin."}, image_path="wiki/img/erithacus-rubecula.jpg")
        )
        await session.execute(
            update(Species).where(Species.id == "parus-major").values(descriptions={"de": "Meise."})
        )
        await session.commit()

    assert await labels_to_enrich(ANALYZER) == [great_tit, BLACKBIRD]
