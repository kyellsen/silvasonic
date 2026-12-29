"""Container-free SQLite integration tests for multi-analyzer DB-polling enrichment (R5, L2)."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from silvasonic.core.database.models.species import Species
from silvasonic.core.database.session import (
    create_station_engine,
    get_session,
    override_engine,
    reset_engine,
)
from silvasonic.core.enrichment import enrichment_task, wiki_enricher
from silvasonic.core.enrichment.enrichment_task import EnrichmentTask
from silvasonic.core.enrichment.wiki_enricher import (
    ImageAttribution,
    enrich_if_needed,
    labels_to_enrich,
)
from sqlalchemy import select

_ATTRIBUTION = ImageAttribution(
    author="Field Photographer",
    license="CC BY-SA 4.0",
    license_url="https://creativecommons.org/licenses/by-sa/4.0/",
    page_url="https://commons.wikimedia.org/wiki/File:Species.jpg",
)


def _fake_summary(scientific_name: str, lang: str) -> dict[str, Any]:
    slug = scientific_name.replace(" ", "_")
    return {
        "extract": f"{scientific_name} ({lang}) description.",
        "thumbnail_url": f"https://upload.wikimedia.org/wikipedia/commons/thumb/a/a9/{slug}.jpg/330px-{slug}.jpg",
        "original_image_url": f"https://upload.wikimedia.org/wikipedia/commons/a/a9/{slug}.jpg",
        "original_image_width": 1600,
        "wiki_page_url": f"https://{lang}.wikipedia.org/wiki/{slug}",
        "short_description": scientific_name,
    }


async def _fake_download(_url: str, dest: Path) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"\xff\xd8\xff\xe0jpeg")
    return True


@pytest.mark.integration
class TestMultiAnalyzerEnrichmentOnRealSqlite:
    """Verify label lookup and multi-analyzer polling directly against real SQLite rows."""

    async def test_enrich_if_needed_looks_up_by_label_when_label_differs_from_scientific_name(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "station.db"
        birdnet_dir = tmp_path / "birdnet"
        engine = create_station_engine(db_path)
        override_engine(engine)
        wiki_enricher._next_attempt.clear()
        try:
            async with get_session() as session:
                session.add(
                    Species(
                        id="turdus-merula",
                        analyzer="birdnet",
                        label_set="birdnet-plus-3-0-global-12k",
                        label="Turdus merula_Eurasian Blackbird",
                        scientific_name="Turdus merula",
                        common_names={"en": "Eurasian Blackbird", "de": "Amsel"},
                        descriptions={},
                        category="bird",
                    )
                )
                await session.commit()

            with (
                patch.object(
                    wiki_enricher,
                    "fetch_wiki_summary",
                    new=AsyncMock(side_effect=_fake_summary),
                ),
                patch.object(
                    wiki_enricher,
                    "fetch_commons_attribution",
                    new=AsyncMock(return_value=_ATTRIBUTION),
                ),
                patch.object(
                    wiki_enricher,
                    "_download_image",
                    new=AsyncMock(side_effect=_fake_download),
                ),
                patch.object(wiki_enricher, "asyncio") as mock_asyncio,
            ):
                mock_asyncio.gather = asyncio.gather
                mock_asyncio.sleep = AsyncMock()
                result = await enrich_if_needed(
                    "Turdus merula_Eurasian Blackbird",
                    birdnet_dir,
                    analyzer="birdnet",
                )

            assert result.settled is True
            assert result.image_path == "wiki/img/turdus-merula.jpg"
            assert (birdnet_dir / "wiki/img/turdus-merula.jpg").is_file()

            async with get_session() as session:
                row = (
                    await session.execute(select(Species).where(Species.id == "turdus-merula"))
                ).scalar_one()
                assert row.descriptions == {
                    "en": "Turdus merula (en) description.",
                    "de": "Turdus merula (de) description.",
                }
                assert row.image_path == "wiki/img/turdus-merula.jpg"
                assert row.image_author == "Field Photographer"
        finally:
            wiki_enricher._next_attempt.clear()
            reset_engine()
            await engine.dispose()

    async def test_multi_analyzer_polling_enriches_birdnet_and_bats_on_real_sqlite(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "station.db"
        birdnet_dir = tmp_path / "birdnet"
        bats_dir = tmp_path / "bats"
        engine = create_station_engine(db_path)
        override_engine(engine)
        wiki_enricher._next_attempt.clear()
        try:
            async with get_session() as session:
                session.add_all(
                    [
                        Species(
                            id="turdus-merula",
                            analyzer="birdnet",
                            label_set="birdnet-plus-3-0-global-12k",
                            label="Turdus merula_Eurasian Blackbird",
                            scientific_name="Turdus merula",
                            common_names={"en": "Eurasian Blackbird"},
                            descriptions={},
                            category="bird",
                        ),
                        Species(
                            id="erithacus-rubecula",
                            analyzer="birdnet",
                            label_set="birdnet-plus-3-0-global-12k",
                            label="Erithacus rubecula_European Robin",
                            scientific_name="Erithacus rubecula",
                            common_names={"en": "European Robin"},
                            descriptions={"en": "Already cached"},
                            image_path="wiki/img/erithacus-rubecula.jpg",
                            category="bird",
                        ),
                        Species(
                            id="pipistrellus-pipistrellus",
                            analyzer="bats",
                            label_set="batdetect2",
                            label="Pipistrellus pipistrellus",
                            scientific_name="Pipistrellus pipistrellus",
                            common_names={"en": "Common Pipistrelle"},
                            descriptions={},
                            category="bat",
                        ),
                    ]
                )
                await session.commit()

            assert await labels_to_enrich("birdnet") == ["Turdus merula_Eurasian Blackbird"]
            assert await labels_to_enrich("bats") == ["Pipistrellus pipistrellus"]

            with (
                patch.object(enrichment_task, "LOOKUP_PAUSE_S", 0.0),
                patch.object(
                    wiki_enricher,
                    "fetch_wiki_summary",
                    new=AsyncMock(side_effect=_fake_summary),
                ),
                patch.object(
                    wiki_enricher,
                    "fetch_commons_attribution",
                    new=AsyncMock(return_value=_ATTRIBUTION),
                ),
                patch.object(
                    wiki_enricher,
                    "_download_image",
                    new=AsyncMock(side_effect=_fake_download),
                ),
                patch("silvasonic.core.enrichment.wiki_enricher.asyncio.sleep", new=AsyncMock()),
            ):
                task = EnrichmentTask.for_analyzers(
                    [("birdnet", birdnet_dir), ("bats", bats_dir)],
                    poll_interval_s=0.05,
                )
                task.start()
                try:
                    deadline = asyncio.get_running_loop().time() + 60.0
                    while asyncio.get_running_loop().time() < deadline:
                        if not (await labels_to_enrich("birdnet")) and not (
                            await labels_to_enrich("bats")
                        ):
                            break
                        await asyncio.sleep(0.02)
                finally:
                    await task.stop()

            assert await labels_to_enrich("birdnet") == []
            assert await labels_to_enrich("bats") == []
            assert (birdnet_dir / "wiki/img/turdus-merula.jpg").is_file()
            assert (bats_dir / "wiki/img/pipistrellus-pipistrellus.jpg").is_file()
        finally:
            wiki_enricher._next_attempt.clear()
            reset_engine()
            await engine.dispose()

    async def test_labels_to_enrich_reads_snapshot_without_taking_write_lock(
        self, tmp_path: Path
    ) -> None:
        """Polling labels_to_enrich() must not wait on or take SQLite's write lock (Finding 4)."""
        db_path = tmp_path / "station.db"
        engine = create_station_engine(db_path)
        override_engine(engine)
        try:
            async with get_session() as session:
                session.add(
                    Species(
                        id="turdus-merula",
                        analyzer="birdnet",
                        label_set="birdnet-plus-3-0-global-12k",
                        label="Turdus merula_Eurasian Blackbird",
                        scientific_name="Turdus merula",
                        common_names={"en": "Eurasian Blackbird"},
                        descriptions={},
                        category="bird",
                    )
                )
                await session.commit()

            # Hold the database write lock from another connection (e.g. a migration or writer).
            holder = sqlite3.connect(db_path, isolation_level=None, timeout=0)
            try:
                holder.execute("BEGIN IMMEDIATE")
                labels = await asyncio.wait_for(labels_to_enrich("birdnet"), timeout=1.0)
                assert labels == ["Turdus merula_Eurasian Blackbird"]
            finally:
                holder.execute("ROLLBACK")
                holder.close()
        finally:
            reset_engine()
            await engine.dispose()
