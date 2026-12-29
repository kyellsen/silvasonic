"""Integration tests: historical BirdNET V2.4 rows stay readable after V2.4 leaves (D6, R4).

No V2.4 weights, labels or taxonomy files are needed to read, review, export,
or aggregate detections made with V2.4 before its retirement. Ranges that mix
V2.4 and V3.0 keep today's 422 refusal until multi-model statistics land.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from silvasonic.core.database.analysis_models import register_analysis_model
from silvasonic.core.schemas.analysis_models import AnalysisModelInfo, ModelFile
from sqlalchemy.ext.asyncio import AsyncSession

from ._factories import T0, StaticStatus, Station, detection, microphone, recording, species
from .test_contract import CONTRACT_FILE, assert_conforms
from .test_module_writes import _app

MERGE_PATCH = {"Content-Type": "application/merge-patch+json"}

V24_MODEL = AnalysisModelInfo(
    analyzer="birdnet",
    name="BirdNET",
    version="2.4",
    weights_sha256="55" * 32,
    license="CC-BY-NC-SA-4.0",
    label_set="birdnet-2-4",
    source_url="https://github.com/birdnet-team/BirdNET-Analyzer",
    files=[
        ModelFile(
            role="weights",
            name="historical_v24_weights.bin",
            sha256="55" * 32,
            size_bytes=51_726_412,
        )
    ],
)

V30_MODEL = AnalysisModelInfo(
    analyzer="birdnet",
    name="BirdNET+ Global 12K",
    version="3.0",
    weights_sha256="14" * 32,
    license="Apache-2.0",
    label_set="birdnet-plus-3-0-global-12k",
    source_url="https://doi.org/10.5281/zenodo.24362980",
    files=[
        ModelFile(
            role="weights",
            name="BirdNET+_V3.0_Global_12K_FP32.onnx",
            sha256="14" * 32,
            size_bytes=345_363_389,
        )
    ],
)


@pytest.fixture(scope="module")
def contract() -> dict[str, Any]:
    """The Station API OpenAPI contract."""
    loaded: dict[str, Any] = yaml.safe_load(CONTRACT_FILE.read_text(encoding="utf-8"))
    return loaded


@pytest.fixture
async def writable(
    station: Station, status: StaticStatus, workspace: Path, tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    """The API with writes switched on for detection review."""
    app, engines = _app(status, workspace, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
        yield http
    for engine in engines:
        await engine.dispose()


async def _seed_v24_and_v30(station: Station) -> dict[str, Any]:
    """Seed day 1 with V2.4 detections only and day 2 with V3.0 detections."""
    async with AsyncSession(station.engine, expire_on_commit=False) as session:
        await register_analysis_model(session, V24_MODEL)
        await register_analysis_model(session, V30_MODEL)
        await session.commit()

    mic = microphone()
    blackbird = species(
        "Turdus merula",
        {"en": "Common Blackbird", "de": "Amsel"},
        label_set=V24_MODEL.label_set,
    )
    robin = species(
        "Erithacus rubecula",
        {"en": "European Robin", "de": "Rotkehlchen"},
        label_set=V24_MODEL.label_set,
    )
    rec_day1 = recording(mic, T0)
    rec_day2 = recording(mic, T0 + timedelta(days=1))
    await station.add(mic, blackbird, robin)
    await station.add(rec_day1, rec_day2)

    det_v24_a = detection(rec_day1, blackbird, offset_s=1.0, confidence=0.88, model_id=V24_MODEL.id)
    det_v24_b = detection(rec_day1, robin, offset_s=4.0, confidence=0.72, model_id=V24_MODEL.id)
    det_v30 = detection(rec_day2, blackbird, offset_s=2.0, confidence=0.91, model_id=V30_MODEL.id)
    await station.detect(det_v24_a, det_v24_b, det_v30)

    return {
        "det_v24_a": det_v24_a,
        "det_v24_b": det_v24_b,
        "det_v30": det_v30,
        "v24_from": T0.isoformat().replace("+00:00", "Z"),
        "v24_to": (T0 + timedelta(hours=12)).isoformat().replace("+00:00", "Z"),
    }


@pytest.mark.integration
class TestV24HistoricalReads:
    """Historical V2.4 data stays readable across lists, details, species, stats, export, review."""

    async def test_lists_details_species_stats_export_and_review(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
    ) -> None:
        seeded = await _seed_v24_and_v30(station)
        det_a = seeded["det_v24_a"]
        v24_range = {"from": seeded["v24_from"], "to": seeded["v24_to"]}

        # 1. Detection list & detail
        listed = await writable.get("/api/v1/detections", params=v24_range)
        assert listed.status_code == 200, listed.text
        assert_conforms(contract, listed)
        items = listed.json()["items"]
        assert len(items) == 2
        assert {item["model_version"] for item in items} == {"2.4"}

        detail = await writable.get(
            f"/api/v1/detections/{det_a.id}", headers={"Accept-Language": "de"}
        )
        assert detail.status_code == 200, detail.text
        assert_conforms(contract, detail)
        assert detail.json()["model_version"] == "2.4"
        assert detail.json()["common_name"] == "Amsel"

        # 2. Species list & species detail page
        sp_list = await writable.get("/api/v1/species")
        assert sp_list.status_code == 200, sp_list.text
        assert_conforms(contract, sp_list)
        assert {item["id"] for item in sp_list.json()["items"]} == {
            "turdus-merula",
            "erithacus-rubecula",
        }
        sp_page = await writable.get("/api/v1/species/turdus-merula")
        assert sp_page.status_code == 200, sp_page.text
        assert_conforms(contract, sp_page)
        assert sp_page.json()["scientific_name"] == "Turdus merula"

        # 3. /stats/* over the V2.4-only range
        summary = await writable.get("/api/v1/stats/summary", params=v24_range)
        assert summary.status_code == 200, summary.text
        assert_conforms(contract, summary)
        assert summary.json()["detection_count"] == 2
        assert summary.json()["species_count"] == 2

        categories = await writable.get("/api/v1/stats/categories", params=v24_range)
        assert categories.status_code == 200, categories.text
        assert_conforms(contract, categories)
        assert categories.json()["items"][0]["detection_count"] == 2

        timeline = await writable.get(
            "/api/v1/stats/detections/timeline", params={**v24_range, "bucket": "hour"}
        )
        assert timeline.status_code == 200, timeline.text
        assert_conforms(contract, timeline)
        assert sum(b["detection_count"] for b in timeline.json()["items"]) == 2

        heatmap = await writable.get("/api/v1/stats/detections/heatmap", params=v24_range)
        assert heatmap.status_code == 200, heatmap.text
        assert_conforms(contract, heatmap)
        assert sum(c["detection_count"] for c in heatmap.json()["items"]) == 2

        confidence = await writable.get("/api/v1/stats/detections/confidence", params=v24_range)
        assert confidence.status_code == 200, confidence.text
        assert_conforms(contract, confidence)
        assert sum(b["detection_count"] for b in confidence.json()["items"]) == 2

        # 4. Export (CSV and NDJSON)
        csv_resp = await writable.get(
            "/api/v1/detections/export", params={**v24_range, "format": "csv"}
        )
        assert csv_resp.status_code == 200, csv_resp.text
        csv_rows = list(csv.DictReader(io.StringIO(csv_resp.content.decode(), newline="")))
        assert len(csv_rows) == 2
        assert {row["model_version"] for row in csv_rows} == {"2.4"}

        ndjson_resp = await writable.get(
            "/api/v1/detections/export", params={**v24_range, "format": "ndjson"}
        )
        assert ndjson_resp.status_code == 200, ndjson_resp.text
        ndjson_rows = [json.loads(line) for line in ndjson_resp.text.splitlines() if line.strip()]
        assert len(ndjson_rows) == 2
        assert {row["model_version"] for row in ndjson_rows} == {"2.4"}

        # 5. Review on a historical V2.4 detection
        review = await writable.patch(
            f"/api/v1/detections/{det_a.id}",
            json={"review": {"state": "confirmed", "note": "clear blackbird song"}},
            headers=MERGE_PATCH,
        )
        assert review.status_code == 200, review.text
        assert_conforms(contract, review)
        assert review.json()["review"]["state"] == "confirmed"
        assert review.json()["model_version"] == "2.4"

    async def test_mixed_v24_and_v30_range_keeps_422_until_model_selected(
        self,
        writable: httpx.AsyncClient,
        station: Station,
    ) -> None:
        """Ranges spanning both V2.4 and V3.0 keep today's 422; model_id resolves it."""
        await _seed_v24_and_v30(station)
        for path in (
            "/api/v1/stats/summary",
            "/api/v1/stats/categories",
            "/api/v1/stats/detections/timeline",
            "/api/v1/stats/detections/heatmap",
            "/api/v1/stats/detections/confidence",
        ):
            mixed = await writable.get(path, params={"bucket": "day"})
            assert mixed.status_code == 422, path
            body = mixed.json()
            assert body["analyzer"] == "birdnet"
            assert body["model_ids"] == sorted([V24_MODEL.id, V30_MODEL.id])

            v24_only = await writable.get(path, params={"bucket": "day", "model_id": V24_MODEL.id})
            assert v24_only.status_code == 200, path
