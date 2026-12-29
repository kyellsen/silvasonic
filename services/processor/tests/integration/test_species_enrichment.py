"""Integration tests for sole species portrait enrichment in ProcessorService (R3, S5-3).

Boots ``ProcessorService`` against real SQLite with ``SILVASONIC_DATA_ROOT`` and
an ``httpx.MockTransport`` standing in for Wikipedia/Wikimedia Commons (zero
live network calls, zero cross-service imports of ``birdnet`` or ``bats``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.species import Species
from silvasonic.core.database.session import (
    _get_engine,
    _get_session_factory,
    dispose_default_engine,
    get_session,
)
from silvasonic.core.enrichment import enrichment_task, wiki_enricher
from silvasonic.processor.__main__ import ProcessorService
from sqlalchemy import select, text

_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"

_WIKI_FIXTURES: dict[str, dict[str, str]] = {
    "Turdus_merula": {
        "en": "The common blackbird is a species of true thrush.",
        "de": "Die Amsel ist eine Vogelart aus der Familie der Drosseln.",
        "file": "Common_Blackbird.jpg",
    },
    "Pipistrellus_pipistrellus": {
        "en": "The common pipistrelle is a small vesper bat.",
        "de": "Die Zwergfledermaus ist eine Art aus der Familie der Glattnasen.",
        "file": "Common_Pipistrelle.jpg",
    },
}


def _build_wikimedia_transport(*, fail_all: bool = False) -> httpx.MockTransport:
    """Return an ``httpx.MockTransport`` serving recorded Wikimedia responses."""

    def handler(request: httpx.Request) -> httpx.Response:
        if fail_all:
            return httpx.Response(503, text="Service Unavailable")

        host = request.url.host
        path = request.url.path

        if host in ("en.wikipedia.org", "de.wikipedia.org"):
            lang = host.split(".", 1)[0]
            title = path.rsplit("/", 1)[-1]
            info = _WIKI_FIXTURES.get(title)
            if info is None:
                return httpx.Response(404)
            filename = info["file"]
            return httpx.Response(
                200,
                json={
                    "extract": info[lang],
                    "description": f"{title} summary",
                    "thumbnail": {
                        "source": (
                            f"https://upload.wikimedia.org/wikipedia/commons/thumb/a/a9/"
                            f"{filename}/330px-{filename}"
                        )
                    },
                    "originalimage": {
                        "source": f"https://upload.wikimedia.org/wikipedia/commons/a/a9/{filename}",
                        "width": 1600,
                    },
                    "content_urls": {
                        "desktop": {"page": f"https://{lang}.wikipedia.org/wiki/{title}"}
                    },
                },
            )

        if host == "commons.wikimedia.org":
            titles = request.url.params.get("titles", "File:Species.jpg")
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": {
                            "1": {
                                "imageinfo": [
                                    {
                                        "descriptionurl": (
                                            f"https://commons.wikimedia.org/wiki/{titles}"
                                        ),
                                        "extmetadata": {
                                            "Artist": {"value": "Field Photographer"},
                                            "LicenseShortName": {"value": "CC BY-SA 4.0"},
                                            "LicenseUrl": {
                                                "value": "https://creativecommons.org/licenses/by-sa/4.0/"
                                            },
                                        },
                                    }
                                ]
                            }
                        }
                    }
                },
            )

        if host == "upload.wikimedia.org":
            return httpx.Response(
                200,
                headers={
                    "Content-Type": "image/jpeg",
                    "Content-Length": str(len(_JPEG_BYTES)),
                },
                content=_JPEG_BYTES,
            )

        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.mark.integration
class TestProcessorSpeciesEnrichment:
    """R3 / S5-3: Processor is the sole service fetching species portraits."""

    @pytest.fixture(autouse=True)
    async def setup_env(self, monkeypatch: pytest.MonkeyPatch, station_db: Path) -> Any:
        await dispose_default_engine()
        _get_engine.cache_clear()
        _get_session_factory.cache_clear()
        wiki_enricher._next_attempt.clear()
        monkeypatch.setenv("SILVASONIC_DB_PATH", str(station_db))
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("SILVASONIC_REDIS_URL", "")
        monkeypatch.delenv("SILVASONIC_RECORDINGS_DIR", raising=False)
        monkeypatch.delenv("SILVASONIC_PROCESSOR_DIR", raising=False)
        monkeypatch.delenv("SILVASONIC_BIRDNET_DIR", raising=False)
        monkeypatch.delenv("SILVASONIC_BATS_DIR", raising=False)
        yield
        wiki_enricher._next_attempt.clear()
        await dispose_default_engine()
        _get_engine.cache_clear()
        _get_session_factory.cache_clear()

    async def test_processor_enriches_birdnet_and_bats_portraits_under_data_root(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Seeded birdnet and bats species get portraits under <data_root>/*/wiki/img/."""
        data_root = tmp_path / "data"
        (data_root / "recorder").mkdir(parents=True)
        (data_root / "processor").mkdir(parents=True)
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(data_root))
        monkeypatch.setenv("SILVASONIC_ENRICHMENT_POLL_INTERVAL_S", "0.05")

        async with get_session() as session:
            session.add_all(
                [
                    Species(
                        id="turdus-merula",
                        analyzer="birdnet",
                        label_set="birdnet-plus-3-0-global-12k",
                        label="Turdus merula_Eurasian Blackbird",
                        scientific_name="Turdus merula",
                        common_names={"en": "Eurasian Blackbird", "de": "Amsel"},
                        descriptions={},
                        category="bird",
                    ),
                    Species(
                        id="pipistrellus-pipistrellus",
                        analyzer="bats",
                        label_set="batdetect2",
                        label="Pipistrellus pipistrellus",
                        scientific_name="Pipistrellus pipistrellus",
                        common_names={"en": "Common Pipistrelle", "de": "Zwergfledermaus"},
                        descriptions={},
                        category="bat",
                    ),
                ]
            )
            await session.commit()

        real_async_client = httpx.AsyncClient
        transport = _build_wikimedia_transport()

        def _mock_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = transport
            return real_async_client(*args, **kwargs)

        svc = ProcessorService()
        assert svc._birdnet_dir == data_root / "birdnet"
        assert svc._bats_dir == data_root / "bats"

        with (
            patch.object(wiki_enricher.httpx, "AsyncClient", side_effect=_mock_client),
            patch.object(wiki_enricher, "_MIN_REQUEST_INTERVAL_S", 0.0),
            patch.object(enrichment_task, "LOOKUP_PAUSE_S", 0.0),
            patch("silvasonic.processor.upload_worker.UploadWorker") as mock_upload,
        ):
            mock_upload.return_value.run = AsyncMock()
            mock_upload.return_value.stop = AsyncMock()
            run_task = asyncio.create_task(svc.run())
            try:
                deadline = asyncio.get_running_loop().time() + 60.0
                birdnet_img = data_root / "birdnet" / "wiki" / "img" / "turdus-merula.jpg"
                bats_img = data_root / "bats" / "wiki" / "img" / "pipistrellus-pipistrellus.jpg"
                while asyncio.get_running_loop().time() < deadline:
                    if birdnet_img.is_file() and bats_img.is_file():
                        async with get_session() as session:
                            rows = (await session.execute(select(Species))).scalars().all()
                        if all(r.image_path and r.descriptions.get("en") for r in rows):
                            break
                    await asyncio.sleep(0.05)
            finally:
                svc._shutdown_event.set()
                run_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await run_task

        # Portraits landed in each analyzer's workspace under SILVASONIC_DATA_ROOT
        birdnet_img = data_root / "birdnet" / "wiki" / "img" / "turdus-merula.jpg"
        bats_img = data_root / "bats" / "wiki" / "img" / "pipistrellus-pipistrellus.jpg"
        assert birdnet_img.read_bytes() == _JPEG_BYTES
        assert bats_img.read_bytes() == _JPEG_BYTES

        # Both species rows updated with EN/DE descriptions and Commons attribution
        async with get_session() as session:
            by_id = {r.id: r for r in (await session.execute(select(Species))).scalars().all()}

        assert by_id["turdus-merula"].image_path == "wiki/img/turdus-merula.jpg"
        assert by_id["turdus-merula"].image_author == "Field Photographer"
        assert by_id["turdus-merula"].image_license == "CC BY-SA 4.0"
        assert "blackbird" in by_id["turdus-merula"].descriptions["en"].lower()
        assert "amsel" in by_id["turdus-merula"].descriptions["de"].lower()

        assert by_id["pipistrellus-pipistrellus"].image_path == (
            "wiki/img/pipistrellus-pipistrellus.jpg"
        )
        assert by_id["pipistrellus-pipistrellus"].image_author == "Field Photographer"
        assert "pipistrelle" in by_id["pipistrellus-pipistrellus"].descriptions["en"].lower()
        assert "zwergfledermaus" in by_id["pipistrellus-pipistrellus"].descriptions["de"].lower()

        # Zero cross-service imports of birdnet or bats (AST check works regardless of PYTHONPATH)
        import ast

        import silvasonic.processor as processor_pkg

        pkg_root = Path(processor_pkg.__file__).resolve().parent
        py_files = sorted(pkg_root.rglob("*.py"))
        assert py_files
        forbidden_prefixes = ("silvasonic.birdnet", "silvasonic.bats")
        forbidden_imports: list[str] = []
        for py_file in py_files:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if any(
                            alias.name == p or alias.name.startswith(f"{p}.")
                            for p in forbidden_prefixes
                        ):
                            forbidden_imports.append(f"{py_file.name}:{alias.name}")
                elif (
                    isinstance(node, ast.ImportFrom)
                    and node.module
                    and (
                        any(
                            node.module == p or node.module.startswith(f"{p}.")
                            for p in forbidden_prefixes
                        )
                        or (
                            node.module == "silvasonic"
                            and any(a.name in ("birdnet", "bats") for a in node.names)
                        )
                    )
                ):
                    forbidden_imports.append(f"{py_file.name}:{node.module}")
        assert forbidden_imports == []
        # Runtime check in a fresh subprocess so earlier tests in a shared pytest worker
        # cannot pollute sys.modules (even when birdnet/bats are on PYTHONPATH).
        probe = (
            "import json, sys, silvasonic.processor.__main__; "
            "bad = sorted(m for m in sys.modules "
            "if m == 'silvasonic.birdnet' or m.startswith('silvasonic.birdnet.') "
            "or m == 'silvasonic.bats' or m.startswith('silvasonic.bats.')); "
            "print(json.dumps(bad))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            check=True,
            timeout=90,
        )
        assert json.loads(proc.stdout) == []
        # Enrichment task stopped cleanly on shutdown
        assert svc._enrichment_task is not None
        assert not svc._enrichment_task.running

    async def test_offline_wikimedia_never_blocks_indexing_and_shuts_down_cleanly(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """HTTP 503 from Wikimedia backs off in background without blocking indexing."""
        data_root = tmp_path / "data"
        ws = data_root / "recorder" / "mic-01"
        raw_dir = ws / "data" / "raw"
        jdir = ws / "journal"
        raw_dir.mkdir(parents=True)
        jdir.mkdir(parents=True)
        (data_root / "processor").mkdir(parents=True)

        stem = "2027-01-01T06-30-00Z_10s_1a2b3c4d_00000000"
        (raw_dir / f"{stem}.flac").write_bytes(b"journaled-raw")
        (jdir / "segments-2027-01-01.jsonl").write_text(
            json.dumps(
                {
                    "v": 1,
                    "segment": stem,
                    "run_id": "1a2b3c4d",
                    "sequence": 0,
                    "started_at": "2027-01-01T06:30:00Z",
                    "clock_synced": True,
                    "frames_lost_before": 0,
                    "files": {
                        "raw": {
                            "name": f"{stem}.flac",
                            "sample_rate_hz": 48000,
                            "channels": 1,
                            "frames": 480000,
                            "size_bytes": 100000,
                            "sha256": "0123456789abcdef" * 4,
                        }
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(data_root))
        monkeypatch.setenv("SILVASONIC_ENRICHMENT_POLL_INTERVAL_S", "0.05")

        async with get_session() as session:
            await session.execute(
                text(
                    "INSERT INTO microphones (hardware_id, name, serial_number, model, hardware, "
                    "workspace_name) VALUES ('mic-01', 'Test', 'SN1', 'Test', '{}', 'mic-01')"
                )
            )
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

        real_async_client = httpx.AsyncClient
        transport = _build_wikimedia_transport(fail_all=True)

        def _mock_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = transport
            return real_async_client(*args, **kwargs)

        svc = ProcessorService()
        svc._settings = svc._settings.model_copy(update={"index_interval_s": 0.05})

        with (
            patch.object(wiki_enricher.httpx, "AsyncClient", side_effect=_mock_client),
            patch.object(enrichment_task, "BACKOFF_START_S", 10.0),
            patch("silvasonic.processor.upload_worker.UploadWorker") as mock_upload,
        ):
            mock_upload.return_value.run = AsyncMock()
            mock_upload.return_value.stop = AsyncMock()
            run_task = asyncio.create_task(svc.run())
            try:
                deadline = asyncio.get_running_loop().time() + 60.0
                while asyncio.get_running_loop().time() < deadline:
                    async with get_session() as session:
                        rows = (await session.execute(select(Recording))).scalars().all()
                    if len(rows) == 1:
                        break
                    await asyncio.sleep(0.05)
                assert svc._enrichment_task is not None
                assert svc._enrichment_task.running
            finally:
                svc._shutdown_event.set()
                run_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await run_task

        async with get_session() as session:
            rows = (await session.execute(select(Recording))).scalars().all()
        assert len(rows) == 1
        assert svc._enrichment_task is not None
        assert not svc._enrichment_task.running
