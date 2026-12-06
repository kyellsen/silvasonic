"""Pictures and descriptions of bat species, against a real station database.

The enrichment task runs as the bat worker runs it, with only the HTTP client
replaced (``FakeWikimedia``): what Wikipedia and Commons answer is parsed by
the real code and ends up in the real ``species`` row, the picture in the bat
workspace, where the Station API reads it by the row's analyzer.  No test
uses the network.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Generator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from silvasonic.bats.service import BatsService
from silvasonic.bats.species import ANALYZER, ensure_species, label_species_id
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.database.models.species import Species
from silvasonic.core.database.session import get_session
from silvasonic.core.enrichment import wiki_enricher
from silvasonic.core.enrichment.enrichment_task import EnrichmentTask
from silvasonic.core.enrichment.wiki_enricher import (
    TEXT_LICENSE,
    TEXT_LICENSE_URL,
    enrich_if_needed,
    labels_to_enrich,
)
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

PIPISTRELLE = "Pipistrellus pipistrellus"
NOCTULE = "Nyctalus noctula"
BLACKBIRD = "Turdus merula_Eurasian Blackbird"
FILE_NAME = "Pipistrellus_pipistrellus_01.jpg"
IMAGE_URL = f"https://upload.wikimedia.org/wikipedia/commons/a/a1/{FILE_NAME}"
COMMONS_FILE_PAGE = f"https://commons.wikimedia.org/wiki/File:{FILE_NAME}"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"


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
    """Stands in for ``httpx.AsyncClient``: answers by URL and records every request.

    Every article is the common pipistrelle's, with a Commons picture whose
    author and licence the Commons API names.
    """

    def __init__(self, *, online: bool = True) -> None:
        """Serve the pipistrelle; offline, every request fails as without a route."""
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
            title = url.rsplit("/", 1)[1]
            return self._response(
                {
                    "extract": f"<b>{title}</b> ({lang}).",
                    "originalimage": {"source": IMAGE_URL},
                    "content_urls": {
                        "desktop": {"page": f"https://{lang}.wikipedia.org/wiki/{title}"}
                    },
                }
            )
        if url == COMMONS_API:
            assert params is not None and params["titles"] == f"File:{FILE_NAME}"
            metadata = {
                "Artist": {"value": '<a href="//commons…/User:Mnolf">Mnolf</a>'},
                "LicenseShortName": {"value": "CC BY-SA 3.0"},
                "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/3.0"},
            }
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
    """Give the task its real seed and lookup back (conftest fakes both) on a fake client."""
    with (
        patch("silvasonic.core.enrichment.enrichment_task.labels_to_enrich", new=labels_to_enrich),
        patch("silvasonic.core.enrichment.enrichment_task.enrich_if_needed", new=enrich_if_needed),
        patch("silvasonic.core.enrichment.wiki_enricher.httpx.AsyncClient", new=wikimedia),
    ):
        yield


async def _register(*labels: str) -> None:
    wiki_enricher._next_attempt.clear()
    async with get_session() as session:
        await ensure_species(session, labels)
        await session.commit()


async def _until(condition: Any, timeout_s: float = 10.0) -> None:
    async def poll() -> None:
        while not condition():
            await asyncio.sleep(0.02)

    await asyncio.wait_for(poll(), timeout=timeout_s)


async def _row(species_id: str) -> Species:
    async with get_session() as session:
        row = await session.get(Species, species_id)
    assert row is not None
    return row


@pytest.mark.integration
async def test_bat_species_gets_text_and_picture_with_author_and_licence(tmp_path: Path) -> None:
    """A bat species left without description is found at start and filled from the APIs."""
    await _register(PIPISTRELLE)
    workspace = tmp_path / "bats"
    wikimedia = FakeWikimedia()
    task = EnrichmentTask(workspace, ANALYZER, label_species_id)

    with _real_lookup(wikimedia):
        task.start()  # nothing is handed over: the seed finds the pipistrelle
        try:
            await _until(lambda: any("upload.wikimedia.org" in url for url in wikimedia.requests))
            await _until(lambda: not task.pending)
        finally:
            await task.stop()

    # The article is looked up by the scientific name the bat model reports
    assert "https://en.wikipedia.org/api/rest_v1/page/summary/Pipistrellus_pipistrellus" in (
        wikimedia.requests
    )
    assert "https://de.wikipedia.org/api/rest_v1/page/summary/Pipistrellus_pipistrellus" in (
        wikimedia.requests
    )
    row = await _row("pipistrellus-pipistrellus")
    assert row.descriptions == {
        "en": "Pipistrellus_pipistrellus (en).",
        "de": "Pipistrellus_pipistrellus (de).",
    }
    assert row.description_sources["de"] == {
        "url": "https://de.wikipedia.org/wiki/Pipistrellus_pipistrellus",
        "license": TEXT_LICENSE,
        "license_url": TEXT_LICENSE_URL,
    }
    # Stored exactly as for birds: path in the analyzer's workspace, author, licence, file page
    assert row.image_path == "wiki/img/pipistrellus-pipistrellus.jpg"
    assert row.image_source == COMMONS_FILE_PAGE
    assert row.image_author == "Mnolf"
    assert row.image_license == "CC BY-SA 3.0"
    assert row.image_license_url == "https://creativecommons.org/licenses/by-sa/3.0"
    picture = workspace / "wiki" / "img" / "pipistrellus-pipistrellus.jpg"
    assert picture.read_bytes() == b"\xff\xd8fake-jpeg"
    # What the bat worker registered is untouched
    assert row.analyzer == "bats"
    assert row.category == "bat"
    assert row.common_names == {"en": "Common pipistrelle", "de": "Zwergfledermaus"}
    assert await labels_to_enrich(ANALYZER) == []


@pytest.mark.integration
async def test_background_is_never_looked_up(tmp_path: Path) -> None:
    """``Background`` has no species row, so not a single request names it."""
    await _register(PIPISTRELLE)
    wikimedia = FakeWikimedia()
    task = EnrichmentTask(tmp_path / "bats", ANALYZER, label_species_id)

    with _real_lookup(wikimedia):
        task.enqueue(["Background", PIPISTRELLE])
        task.start()
        try:
            await _until(lambda: not task.pending)
        finally:
            await task.stop()

    assert wikimedia.requests  # the pipistrelle was looked up
    assert not any("Background" in url or "background" in url for url in wikimedia.requests)
    async with get_session() as session:
        assert await session.get(Species, "background") is None


@pytest.mark.integration
async def test_each_analyzer_looks_up_only_its_own_species(tmp_path: Path) -> None:
    """A bats-only station enriches its bats; the birds' rows are BirdNET's to fill."""
    await _register(PIPISTRELLE)
    async with get_session() as session:
        await session.execute(
            insert(Species).values(
                id="turdus-merula",
                analyzer="birdnet",
                label_set="birdnet-2-4",
                label=BLACKBIRD,
                scientific_name="Turdus merula",
                common_names={"en": "Eurasian Blackbird"},
                descriptions={},
                category="bird",
                record_type="species",
            )
        )
        await session.commit()

    assert await labels_to_enrich(ANALYZER) == [PIPISTRELLE]
    assert await labels_to_enrich("birdnet") == [BLACKBIRD]

    wikimedia = FakeWikimedia()
    task = EnrichmentTask(tmp_path / "bats", ANALYZER, label_species_id)
    with _real_lookup(wikimedia):
        task.enqueue([BLACKBIRD])  # not a bat label: no row of this analyzer
        task.start()
        try:
            await _until(
                lambda: (tmp_path / "bats/wiki/img/pipistrellus-pipistrellus.jpg").exists()
            )
            await _until(lambda: not task.pending)
        finally:
            await task.stop()

    assert not any("Turdus" in url for url in wikimedia.requests)
    assert (await _row("turdus-merula")).descriptions == {}
    assert (await _row("pipistrellus-pipistrellus")).image_path is not None


@pytest.mark.integration
async def test_worker_analyses_on_while_wikipedia_is_unreachable(
    tmp_path: Path, station: Any, synth: Any, fake_classifier: Any
) -> None:
    """Offline: every recording is analysed and stored, the species waits for a lookup."""
    ultra = await station.microphone("ultra")
    recordings = []
    for name in ("a", "b"):
        recordings.append(await station.recording(ultra, raw_path=f"ultra/data/raw/{name}.wav"))
        synth.write_wav(
            tmp_path / f"recorder/ultra/data/raw/{name}.wav",
            synth.with_calls(4.0, [1.0, 1.1, 1.2]),
        )
    wiki_enricher._next_attempt.clear()
    wikimedia = FakeWikimedia(online=False)
    with patch.dict(
        "os.environ",
        {
            "SILVASONIC_INSTANCE_ID": "bats",
            "SILVASONIC_WORKSPACE_DIR": str(tmp_path / "bats"),
            "SILVASONIC_RECORDINGS_DIR": str(tmp_path / "recorder"),
            "SILVASONIC_POLLING_INTERVAL_S": "0.02",
            "SILVASONIC_DB_RETRY_INTERVAL_S": "0.02",
        },
    ):
        service = BatsService(model=fake_classifier({NOCTULE: 0.9}))

    async def analysed() -> int:
        async with get_session() as session:
            return len((await session.execute(select(Detection))).scalars().all())

    with _real_lookup(wikimedia):
        worker = asyncio.create_task(service.run())
        try:
            deadline = time.monotonic() + 20.0
            while await analysed() < 2 or len(wikimedia.requests) < 2:
                assert time.monotonic() < deadline, "the worker did not finish in time"
                assert not worker.done(), "the worker ended"
                await asyncio.sleep(0.05)
        finally:
            service._shutdown_event.set()
            await asyncio.wait_for(worker, timeout=10)
            await service.enrichment.stop()

    # Both recordings analysed and stored while every lookup failed
    for recording_id in recordings:
        assert (await station.state(recording_id))["bats"]["state"] == "done"
    row = await _row("nyctalus-noctula")
    assert row.descriptions == {}
    assert row.image_path is None
    # Kept for the next lookup, which is not counted against the retry interval
    assert service.enrichment.pending == (NOCTULE,)
    assert "nyctalus-noctula" not in wiki_enricher._next_attempt
    assert len(wikimedia.requests) == 2  # EN and DE once, then the task backs off
