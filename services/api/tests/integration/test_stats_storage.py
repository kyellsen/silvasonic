"""Integration tests: GET /stats/* (from detection_rollups) and GET /storage."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from silvasonic.api.app import create_app
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database.models import Detection, Microphone, SettingsSection
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas.analysis_models import AnalysisModelInfo
from silvasonic.test_utils.analysis_models import TEST_MODEL_ID, add_test_model, other_test_model
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from ._factories import T0, Station, detection, microphone, recording, species

DAY_S = 24 * 3600

TIMELINE = "/api/v1/stats/detections/timeline"
HEATMAP = "/api/v1/stats/detections/heatmap"
CONFIDENCE = "/api/v1/stats/detections/confidence"
SUMMARY = "/api/v1/stats/summary"
CATEGORIES = "/api/v1/stats/categories"


@dataclass
class Rollups:
    """Microphones of the rolled-up detections."""

    mic_a: Microphone
    mic_b: Microphone


async def _rollups(station: Station) -> Rollups:
    """Blackbird: 2 detections at 06 h and 1 at 07 h on 9 Nov (mic A, one rejected later).

    Robin: 1 detection at 06 h on 10 Nov (mic B).  The rollups count all four.
    """
    mic_a, mic_b = microphone(), microphone()
    blackbird = species("Turdus merula", {"en": "Common Blackbird"})
    robin = species("Erithacus rubecula", {"en": "European Robin"})
    first, second = recording(mic_a, T0), recording(mic_a, T0 + timedelta(hours=1))
    third = recording(mic_b, T0 + timedelta(days=1))
    await station.add(mic_a, mic_b, blackbird, robin)
    await station.add(first, second, third)
    await station.detect(
        detection(first, blackbird, 1.0),
        detection(first, blackbird, 6.0, review_state="rejected"),
        detection(second, blackbird, 5.0),
        detection(third, robin, 2.0),
    )
    return Rollups(mic_a, mic_b)


async def _get(client: httpx.AsyncClient, path: str, **params: Any) -> Any:
    response = await client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.integration
class TestSummary:
    """Headline numbers."""

    async def test_empty(self, client: httpx.AsyncClient) -> None:
        """A fresh station has zeros everywhere."""
        assert await _get(client, SUMMARY) == {
            "from": None,
            "to": None,
            "recording_count": 0,
            "recorded_duration_s": 0.0,
            "detection_count": 0,
            "species_count": 0,
            "new_species_count": 0,
        }

    async def test_whole_history_and_windows(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Counts over everything, before and after midnight of 10 Nov."""
        await _rollups(station)
        everything = await _get(client, SUMMARY)
        assert everything["recording_count"] == 3
        assert everything["recorded_duration_s"] == 30.0
        assert everything["detection_count"] == 4
        assert everything["species_count"] == 2
        assert everything["new_species_count"] == 2

        later = await _get(client, SUMMARY, **{"from": "2026-11-10T00:00:00Z"})
        assert later["from"] == "2026-11-10T00:00:00Z"
        assert (later["recording_count"], later["detection_count"]) == (1, 1)
        assert (later["species_count"], later["new_species_count"]) == (1, 1)

        earlier = await _get(client, SUMMARY, to="2026-11-10T00:00:00Z")
        assert (earlier["detection_count"], earlier["species_count"]) == (3, 1)

    async def test_category(self, client: httpx.AsyncClient, station: Station) -> None:
        """Detection and species figures of the given categories; recordings stay."""
        await _rollups(station)
        engine = species("Engine", {"en": "Engine"}, category="environment")
        bat = species("Pipistrellus pipistrellus", {"en": "Common Pipistrelle"}, category="bat")
        await station.add(engine, bat)
        mic = microphone()
        await station.add(mic)
        late = recording(mic, T0 + timedelta(days=2))
        await station.add(late)
        await station.detect(detection(late, engine, 1.0), detection(late, engine, 3.0))
        await station.detect(detection(late, bat, 2.0))

        everything = await _get(client, SUMMARY)
        assert (everything["detection_count"], everything["species_count"]) == (7, 4)
        animals = await _get(client, SUMMARY, category="bird,bat,mammal,amphibian,insect")
        assert animals["recording_count"] == everything["recording_count"]
        assert (animals["detection_count"], animals["species_count"]) == (5, 3)
        assert animals["new_species_count"] == 3
        noise = await _get(client, SUMMARY, category="environment")
        assert (noise["detection_count"], noise["species_count"]) == (2, 1)
        unknown = await _get(client, SUMMARY, category="dragon")
        assert (unknown["detection_count"], unknown["species_count"]) == (0, 0)

    @staticmethod
    async def _seed_two_analyzers(station: Station) -> str:
        """Seed two recordings across two days with detections from ``birdnet`` and ``bats``."""
        (bats_model,) = await _register(
            station, other_test_model("bats-1").model_copy(update={"analyzer": "bats"})
        )
        mic = microphone()
        blackbird = species("Turdus merula", {"en": "Common Blackbird"}, category="bird")
        robin = species("Erithacus rubecula", {"en": "European Robin"}, category="bird")
        pipistrelle = species(
            "Pipistrellus pipistrellus",
            {"en": "Common Pipistrelle"},
            analyzer="bats",
            category="bat",
        )
        noctule = species(
            "Nyctalus noctula", {"en": "Common Noctule"}, analyzer="bats", category="bat"
        )
        day1 = recording(mic, T0, duration_s=10.0)
        day2 = recording(mic, T0 + timedelta(days=1), duration_s=15.0)
        await station.add(mic, blackbird, robin, pipistrelle, noctule)
        await station.add(day1, day2)
        await station.detect(
            detection(day1, blackbird, 1.0),
            detection(day1, blackbird, 4.0),
            detection(day1, robin, 7.0),
            detection(day2, blackbird, 2.0),
            detection(day1, pipistrelle, 3.0, analyzer="bats", model_id=bats_model),
            detection(day2, noctule, 5.0, analyzer="bats", model_id=bats_model),
        )
        return bats_model

    async def test_analyzer_narrows_detection_count(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """``analyzer`` narrows ``detection_count`` while recording figures stay unchanged."""
        await self._seed_two_analyzers(station)
        everything = await _get(client, SUMMARY)
        birdnet = await _get(client, SUMMARY, analyzer="birdnet")
        bats = await _get(client, SUMMARY, analyzer="bats")
        both = await _get(client, SUMMARY, analyzer="birdnet,bats")

        assert everything["detection_count"] == 6
        assert birdnet["detection_count"] == 4
        assert bats["detection_count"] == 2
        assert birdnet["detection_count"] != everything["detection_count"]
        assert bats["detection_count"] != everything["detection_count"]
        assert both["detection_count"] == everything["detection_count"]
        for narrowed in (birdnet, bats):
            assert narrowed["recording_count"] == everything["recording_count"] == 2
            assert narrowed["recorded_duration_s"] == everything["recorded_duration_s"] == 25.0

    async def test_analyzer_narrows_species_count(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """``analyzer`` narrows ``species_count`` while recording figures stay unchanged."""
        await self._seed_two_analyzers(station)
        everything = await _get(client, SUMMARY)
        birdnet = await _get(client, SUMMARY, analyzer="birdnet")
        bats = await _get(client, SUMMARY, analyzer="bats")

        assert everything["species_count"] == 4
        assert birdnet["species_count"] == 2
        assert bats["species_count"] == 2
        assert birdnet["species_count"] != everything["species_count"]
        assert bats["species_count"] != everything["species_count"]
        for narrowed in (birdnet, bats):
            assert narrowed["recording_count"] == everything["recording_count"] == 2
            assert narrowed["recorded_duration_s"] == everything["recorded_duration_s"] == 25.0

    async def test_analyzer_narrows_new_species_count(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """``analyzer`` narrows ``new_species_count`` all-time and inside a window."""
        await self._seed_two_analyzers(station)
        everything = await _get(client, SUMMARY)
        birdnet = await _get(client, SUMMARY, analyzer="birdnet")
        bats = await _get(client, SUMMARY, analyzer="bats")

        assert everything["new_species_count"] == 4
        assert birdnet["new_species_count"] == 2
        assert bats["new_species_count"] == 2
        assert birdnet["new_species_count"] != everything["new_species_count"]
        assert bats["new_species_count"] != everything["new_species_count"]

        day2_window = {"from": "2026-11-10T00:00:00Z"}
        day2_all = await _get(client, SUMMARY, **day2_window)
        day2_birdnet = await _get(client, SUMMARY, analyzer="birdnet", **day2_window)
        day2_bats = await _get(client, SUMMARY, analyzer="bats", **day2_window)
        assert day2_all["new_species_count"] == 1
        assert day2_birdnet["new_species_count"] == 0
        assert day2_bats["new_species_count"] == 1
        assert day2_birdnet["recording_count"] == day2_all["recording_count"] == 1
        assert day2_birdnet["recorded_duration_s"] == day2_all["recorded_duration_s"] == 15.0

    async def test_unknown_analyzer_returns_zero_counts(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """An unknown analyzer (open enum, matching timeline) matches nothing; recordings stay."""
        await self._seed_two_analyzers(station)
        everything = await _get(client, SUMMARY)
        unknown = await _get(client, SUMMARY, analyzer="dragon")

        assert unknown["detection_count"] == 0
        assert unknown["species_count"] == 0
        assert unknown["new_species_count"] == 0
        assert unknown["recording_count"] == everything["recording_count"] == 2
        assert unknown["recorded_duration_s"] == everything["recorded_duration_s"] == 25.0

    async def test_analyzer_isolates_mixed_models(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Choosing an analyzer with one model succeeds even when another analyzer has two."""
        await self._seed_two_analyzers(station)
        (newer_birdnet,) = await _register(station, other_test_model("2.0"))
        mic = microphone()
        rec = recording(mic, T0 + timedelta(days=2), duration_s=10.0)
        await station.add(mic)
        await station.add(rec)
        blackbird = species("Turdus merula", {"en": "Common Blackbird"}, category="bird")
        await station.detect(detection(rec, blackbird, 1.0, model_id=newer_birdnet))

        assert (await client.get(SUMMARY)).status_code == 422
        assert (await client.get(SUMMARY, params={"analyzer": "birdnet"})).status_code == 422
        bats_only = await _get(client, SUMMARY, analyzer="bats")
        assert (bats_only["detection_count"], bats_only["species_count"]) == (2, 2)

    @pytest.mark.parametrize(
        ("params", "pointer", "code"),
        [
            ({"min_confidence": 0.55}, "min_confidence", "not_supported"),
            ({"from": "2026-11-10T00:30:00Z"}, "from", "not_on_hour"),
            ({"to": "2026-11-10T00:00:01Z"}, "to", "not_on_hour"),
            ({"from": "yesterday"}, "from", "invalid_format"),
        ],
    )
    async def test_unanswerable_or_invalid(
        self, client: httpx.AsyncClient, params: dict[str, Any], pointer: str, code: str
    ) -> None:
        """What hourly counters cannot answer is refused, not approximated."""
        response = await client.get(SUMMARY, params=params)
        assert response.status_code == 422
        assert response.json()["errors"][0]["pointer"] == pointer
        assert response.json()["errors"][0]["code"] == code


@pytest.mark.integration
class TestTimeline:
    """Detections and species per bucket."""

    async def test_empty(self, client: httpx.AsyncClient) -> None:
        """No rollups, no buckets."""
        body = await _get(client, TIMELINE, bucket="day")
        assert body == {"bucket": "day", "timezone": "UTC", "items": []}

    @pytest.mark.parametrize(
        ("bucket", "timezone", "expected"),
        [
            (
                "hour",
                None,
                [
                    ("2026-11-09T06:00:00Z", 2, 1),
                    ("2026-11-09T07:00:00Z", 1, 1),
                    ("2026-11-10T06:00:00Z", 1, 1),
                ],
            ),
            ("day", None, [("2026-11-09T00:00:00Z", 3, 1), ("2026-11-10T00:00:00Z", 1, 1)]),
            (
                "day",
                "Europe/Berlin",
                [("2026-11-08T23:00:00Z", 3, 1), ("2026-11-09T23:00:00Z", 1, 1)],
            ),
            ("week", None, [("2026-11-09T00:00:00Z", 4, 2)]),
            ("month", "Europe/Berlin", [("2026-10-31T23:00:00Z", 4, 2)]),
        ],
    )
    async def test_buckets(
        self,
        client: httpx.AsyncClient,
        station: Station,
        bucket: str,
        timezone: str | None,
        expected: list[tuple[str, int, int]],
    ) -> None:
        """Buckets start at local boundaries; species are counted once per bucket."""
        await _rollups(station)
        params: dict[str, Any] = {"bucket": bucket}
        if timezone:
            params["timezone"] = timezone
        body = await _get(client, TIMELINE, **params)
        assert body["timezone"] == (timezone or "UTC")
        assert [
            (item["start"], item["detection_count"], item["species_count"])
            for item in body["items"]
        ] == expected

    async def test_filters(self, client: httpx.AsyncClient, station: Station) -> None:
        """Microphone, species, analyzer and window narrow the counts."""
        rows = await _rollups(station)
        by_mic = await _get(client, TIMELINE, bucket="day", microphone_id=str(rows.mic_b.id))
        assert [item["detection_count"] for item in by_mic["items"]] == [1]
        by_species = await _get(client, TIMELINE, bucket="month", species_id="turdus-merula")
        assert [item["detection_count"] for item in by_species["items"]] == [3]
        assert (await _get(client, TIMELINE, bucket="day", analyzer="bats"))["items"] == []
        windowed = await _get(client, TIMELINE, bucket="hour", **{"from": "2026-11-09T07:00:00Z"})
        assert [item["start"] for item in windowed["items"]] == [
            "2026-11-09T07:00:00Z",
            "2026-11-10T06:00:00Z",
        ]

    @pytest.mark.parametrize(
        ("params", "pointer"),
        [
            ({}, "bucket"),
            ({"bucket": "year"}, "bucket"),
            ({"bucket": "day", "timezone": "Mars/Olympus"}, "timezone"),
            ({"bucket": "day", "min_confidence": 0.72}, "min_confidence"),
            ({"bucket": "day", "microphone_id": "a"}, "microphone_id"),
            ({"bucket": "day", "from": "2026-11-09T06:15:00Z"}, "from"),
        ],
    )
    async def test_invalid_parameters(
        self, client: httpx.AsyncClient, params: dict[str, Any], pointer: str
    ) -> None:
        """Each invalid or unanswerable parameter is a 422 that names it."""
        response = await client.get(TIMELINE, params=params)
        assert response.status_code == 422
        assert [error["pointer"] for error in response.json()["errors"]] == [pointer]

    async def test_half_hour_zone_is_refused_when_it_matters(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Local hours of Asia/Kolkata do not consist of UTC hours."""
        await _rollups(station)
        response = await client.get(TIMELINE, params={"bucket": "day", "timezone": "Asia/Kolkata"})
        assert response.status_code == 422
        assert response.json()["errors"][0]["pointer"] == "timezone"

    async def test_without_include_categories_answer_is_unchanged_byte_for_byte(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Without ``include_categories``, the wire payload matches the pre-bn3 bytes exactly."""
        await _rollups(station)
        expected = (
            b'{"bucket":"day","timezone":"UTC","items":['
            b'{"start":"2026-11-09T00:00:00Z","detection_count":3,"species_count":1},'
            b'{"start":"2026-11-10T00:00:00Z","detection_count":1,"species_count":1}'
            b"]}"
        )
        default_resp = await client.get(TIMELINE, params={"bucket": "day"})
        false_resp = await client.get(
            TIMELINE, params={"bucket": "day", "include_categories": "false"}
        )
        assert default_resp.status_code == 200
        assert default_resp.content == expected
        assert false_resp.content == expected

    async def test_include_categories_order_sound_classes_and_agreement_with_stats_categories(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Per-bucket categories follow SpeciesCategory order and agree with /stats/categories."""
        mic = microphone()
        # Seed out of SpeciesCategory order: environment, human, insect, bird.
        engine = species("Engine", {"en": "Engine"}, category="environment")
        engine.record_type = "sound_class"
        siren = species("Siren", {"en": "Siren"}, category="environment")
        siren.record_type = "sound_class"
        human = species("Homo sapiens", {"en": "Human"}, category="human")
        human.record_type = "sound_class"
        cricket = species("Gryllus campestris", {"en": "Field Cricket"}, category="insect")
        blackbird = species("Turdus merula", {"en": "Common Blackbird"}, category="bird")
        robin = species("Erithacus rubecula", {"en": "European Robin"}, category="bird")

        day1 = recording(mic, T0)
        day2 = recording(mic, T0 + timedelta(days=1))
        await station.add(mic, engine, siren, human, cricket, blackbird, robin)
        await station.add(day1, day2)
        await station.detect(
            # Day 1: 2 birds (3 detections, 2 species), 1 insect (1 det), 2 environment classes
            # (3 dets, 2 classes), 1 human voice (1 det, 1 class).
            detection(day1, blackbird, 1.0, confidence=0.9),
            detection(day1, blackbird, 2.0, confidence=0.8),
            detection(day1, robin, 3.0, confidence=0.7),
            detection(day1, cricket, 4.0, confidence=0.6),
            detection(day1, engine, 5.0, confidence=0.9),
            detection(day1, engine, 6.0, confidence=0.5),
            detection(day1, siren, 7.0, confidence=0.8),
            detection(day1, human, 8.0, confidence=0.75),
            # Day 2: only sound classes (no biological species).
            detection(day2, engine, 1.0, confidence=0.85),
        )

        body = await _get(client, TIMELINE, bucket="day", include_categories="true")
        assert len(body["items"]) == 2
        d1, d2 = body["items"]

        # Bucket totals: detection_count includes sound classes; species_count counts species only.
        assert (d1["detection_count"], d1["species_count"]) == (8, 3)
        assert d1["categories"] == [
            {
                "category": "bird",
                "record_type": "species",
                "detection_count": 3,
                "species_count": 2,
            },
            {
                "category": "insect",
                "record_type": "species",
                "detection_count": 1,
                "species_count": 1,
            },
            {
                "category": "human",
                "record_type": "sound_class",
                "detection_count": 1,
                "species_count": 1,
            },
            {
                "category": "environment",
                "record_type": "sound_class",
                "detection_count": 3,
                "species_count": 2,
            },
        ]

        # Day 2 has only environment sound class -> bucket species_count is 0,
        # while the sound-class category counts 1 distinct class.
        assert (d2["detection_count"], d2["species_count"]) == (1, 0)
        assert d2["categories"] == [
            {
                "category": "environment",
                "record_type": "sound_class",
                "detection_count": 1,
                "species_count": 1,
            }
        ]

        # Sum of detection_count per category across buckets agrees with /stats/categories.
        cats_resp = await _get(client, CATEGORIES)
        expected_totals = {item["category"]: item["detection_count"] for item in cats_resp["items"]}
        summed: dict[str, int] = {}
        for bucket in body["items"]:
            for entry in bucket["categories"]:
                summed[entry["category"]] = (
                    summed.get(entry["category"], 0) + entry["detection_count"]
                )
        assert summed == expected_totals

        # On a single day both counts, detections and classes, agree with /stats/categories.
        for bucket in body["items"]:
            start = datetime.fromisoformat(bucket["start"])
            same_day = await _get(
                client,
                CATEGORIES,
                **{"from": bucket["start"], "to": (start + timedelta(days=1)).isoformat()},
            )
            assert bucket["categories"] == [
                {key: item[key] for key in bucket["categories"][0]} for item in same_day["items"]
            ]

    async def test_include_categories_applies_filters_and_refuses_mixed_models(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """category, analyzer, model_id and min_confidence narrow totals and categories alike."""
        (bats_model,) = await _register(
            station, other_test_model("bats-1").model_copy(update={"analyzer": "bats"})
        )
        mic = microphone()
        blackbird = species("Turdus merula", {"en": "Common Blackbird"}, category="bird")
        pipistrelle = species(
            "Pipistrellus pipistrellus",
            {"en": "Common Pipistrelle"},
            analyzer="bats",
            category="bat",
        )
        engine = species("Engine", {"en": "Engine"}, category="environment")
        engine.record_type = "sound_class"
        rec = recording(mic, T0)
        await station.add(mic, blackbird, pipistrelle, engine)
        await station.add(rec)
        await station.detect(
            detection(rec, blackbird, 1.0, confidence=0.85),
            detection(rec, blackbird, 2.0, confidence=0.45),
            detection(rec, engine, 3.0, confidence=0.9),
            detection(rec, pipistrelle, 4.0, confidence=0.8, analyzer="bats", model_id=bats_model),
        )

        # Filter by analyzer=bats
        bats_only = await _get(
            client, TIMELINE, bucket="day", analyzer="bats", include_categories="true"
        )
        assert [
            (item["detection_count"], item["species_count"], item["categories"])
            for item in bats_only["items"]
        ] == [
            (
                1,
                1,
                [
                    {
                        "category": "bat",
                        "record_type": "species",
                        "detection_count": 1,
                        "species_count": 1,
                    }
                ],
            )
        ]

        # Filter by category=bird,environment and min_confidence=0.8
        filtered = await _get(
            client,
            TIMELINE,
            bucket="day",
            category="bird,environment",
            min_confidence=0.8,
            include_categories="true",
        )
        assert [
            (item["detection_count"], item["species_count"], item["categories"])
            for item in filtered["items"]
        ] == [
            (
                2,
                1,
                [
                    {
                        "category": "bird",
                        "record_type": "species",
                        "detection_count": 1,
                        "species_count": 1,
                    },
                    {
                        "category": "environment",
                        "record_type": "sound_class",
                        "detection_count": 1,
                        "species_count": 1,
                    },
                ],
            )
        ]

        # Filter by model_id agrees with /stats/categories?model_id=...
        by_model = await _get(
            client,
            TIMELINE,
            bucket="day",
            model_id=TEST_MODEL_ID,
            include_categories="true",
        )
        cats_by_model = await _get(client, CATEGORIES, model_id=TEST_MODEL_ID)
        assert {
            entry["category"]: entry["detection_count"]
            for entry in by_model["items"][0]["categories"]
        } == {item["category"]: item["detection_count"] for item in cats_by_model["items"]}

        # A second birdnet model still triggers 422 mixed-model refusal with include_categories.
        (newer_birdnet,) = await _register(station, other_test_model("2.0"))
        await station.detect(detection(rec, blackbird, 5.0, model_id=newer_birdnet))
        refused = await client.get(TIMELINE, params={"bucket": "day", "include_categories": "true"})
        assert refused.status_code == 422
        assert refused.json()["errors"][0]["pointer"] == "model_id"
        assert refused.json()["analyzer"] == "birdnet"


@pytest.mark.integration
class TestHeatmap:
    """Detections by local date and hour."""

    async def test_empty(self, client: httpx.AsyncClient) -> None:
        """No rollups, no cells."""
        assert await _get(client, HEATMAP) == {"timezone": "UTC", "items": []}

    async def test_cells_in_local_time(self, client: httpx.AsyncClient, station: Station) -> None:
        """06 h UTC in November is 07 h in Berlin; empty cells are left out."""
        await _rollups(station)
        utc = await _get(client, HEATMAP)
        assert [(c["date"], c["hour"], c["detection_count"]) for c in utc["items"]] == [
            ("2026-11-09", 6, 2),
            ("2026-11-09", 7, 1),
            ("2026-11-10", 6, 1),
        ]
        berlin = await _get(client, HEATMAP, timezone="Europe/Berlin", species_id="turdus-merula")
        assert [(c["date"], c["hour"], c["detection_count"]) for c in berlin["items"]] == [
            ("2026-11-09", 7, 2),
            ("2026-11-09", 8, 1),
        ]

    @pytest.mark.parametrize(
        ("stored", "used"), [("Europe/Berlin", "Europe/Berlin"), ("Mars/Olympus", "UTC")]
    )
    async def test_station_timezone_is_the_default(
        self, client: httpx.AsyncClient, station: Station, stored: str, used: str
    ) -> None:
        """Without ``timezone`` the station's counts; one the database does not know, UTC."""
        await station.identity(timezone=stored)
        await _rollups(station)
        body = await _get(client, HEATMAP, species_id="turdus-merula")
        assert body["timezone"] == used
        hours = [c["hour"] for c in body["items"]]
        assert hours == ([7, 8] if used == "Europe/Berlin" else [6, 7])
        explicit = await _get(client, HEATMAP, timezone="UTC", species_id="turdus-merula")
        assert explicit["timezone"] == "UTC"


async def _with_a_bat(station: Station) -> None:
    """The rollups of ``_rollups`` and a bat at 06 h on 11 Nov (confidence 0.95)."""
    await _rollups(station)
    bat = species("Pipistrellus pipistrellus", {"en": "Common Pipistrelle"}, category="bat")
    mic = microphone()
    await station.add(mic, bat)
    late = recording(mic, T0 + timedelta(days=2))
    await station.add(late)
    await station.detect(detection(late, bat, 1.0, confidence=0.95))


@pytest.mark.integration
class TestCategory:
    """A species category narrows the timeline, the heatmap and the confidence."""

    async def test_birds_and_bats(self, client: httpx.AsyncClient, station: Station) -> None:
        """Birds count the four bird detections, bats the one bat; an unknown category none."""
        await _with_a_bat(station)
        birds = await _get(client, TIMELINE, bucket="month", category="bird")
        assert [item["detection_count"] for item in birds["items"]] == [4]
        bats = await _get(client, HEATMAP, timezone="UTC", category="bat")
        assert [(c["date"], c["hour"], c["detection_count"]) for c in bats["items"]] == [
            ("2026-11-11", 6, 1)
        ]
        both = await _get(client, TIMELINE, bucket="month", category="bird,bat")
        assert [item["detection_count"] for item in both["items"]] == [5]
        assert (await _get(client, HEATMAP, category="dragon"))["items"] == []
        confidence = await _get(client, CONFIDENCE, category="bat")
        assert [band["detection_count"] for band in confidence["items"]] == [0] * 9 + [1]


@pytest.mark.integration
class TestConfidence:
    """Detections per tenth of confidence, from the rollups' bands."""

    async def test_empty(self, client: httpx.AsyncClient) -> None:
        """No rollups: all ten bands, each with 0."""
        body = await _get(client, CONFIDENCE)
        assert [band["detection_count"] for band in body["items"]] == [0] * 10
        assert [band["confidence_from"] for band in body["items"]] == [
            band / 10 for band in range(10)
        ]
        assert body["items"][-1]["confidence_to"] == 1.0

    async def test_bands_and_filters(self, client: httpx.AsyncClient, station: Station) -> None:
        """A detection counts in the band of its tenth; 1.0 in the last; filters narrow."""
        mic_a, mic_b = microphone(), microphone()
        blackbird = species("Turdus merula", {"en": "Common Blackbird"})
        robin = species("Erithacus rubecula", {"en": "European Robin"})
        first, second = recording(mic_a, T0), recording(mic_b, T0 + timedelta(hours=1))
        await station.add(mic_a, mic_b, blackbird, robin)
        await station.add(first, second)
        await station.detect(
            detection(first, blackbird, 1.0, confidence=0.7),
            detection(first, blackbird, 2.0, confidence=0.6999999999999999),
            detection(first, robin, 3.0, confidence=0.12),
            detection(second, blackbird, 1.0, confidence=1.0),
            detection(second, robin, 2.0, confidence=0.95, review_state="rejected"),
        )
        counts = [band["detection_count"] for band in (await _get(client, CONFIDENCE))["items"]]
        assert counts == [0, 1, 0, 0, 0, 0, 1, 1, 0, 2]  # the rejected one counts too
        by_species = await _get(client, CONFIDENCE, species_id="erithacus-rubecula")
        assert [b["detection_count"] for b in by_species["items"]] == [0, 1] + [0] * 7 + [1]
        by_mic = await _get(client, CONFIDENCE, microphone_id=str(mic_b.id))
        assert sum(b["detection_count"] for b in by_mic["items"]) == 2
        windowed = await _get(client, CONFIDENCE, to="2026-11-09T07:00:00Z")
        assert sum(b["detection_count"] for b in windowed["items"]) == 3
        of_bats = await _get(client, CONFIDENCE, analyzer="bats")
        assert sum(b["detection_count"] for b in of_bats["items"]) == 0

    @pytest.mark.parametrize(
        ("params", "pointer"),
        [
            ({"from": "2026-11-09T06:15:00Z"}, "from"),
            ({"to": "2026-11-09T06:00:00Z", "from": "2026-11-09T07:00:00Z"}, "to"),
            ({"microphone_id": "a"}, "microphone_id"),
        ],
    )
    async def test_invalid_parameters(
        self, client: httpx.AsyncClient, params: dict[str, Any], pointer: str
    ) -> None:
        """Each invalid or unanswerable parameter is a 422 that names it."""
        response = await client.get(CONFIDENCE, params=params)
        assert response.status_code == 422
        assert [error["pointer"] for error in response.json()["errors"]] == [pointer]


@pytest.mark.integration
class TestMinConfidence:
    """A whole tenth of confidence from the rollups' bands; the same as on the detections."""

    async def test_whole_tenth(self, client: httpx.AsyncClient, station: Station) -> None:
        """Bands 7 to 9 hold what ``confidence >= 0.7`` finds, 1.0 and the boundary included."""
        mic = microphone()
        blackbird = species("Turdus merula", {"en": "Common Blackbird"})
        robin = species("Erithacus rubecula", {"en": "European Robin"})
        first, second = recording(mic, T0), recording(mic, T0 + timedelta(hours=1))
        await station.add(mic, blackbird, robin)
        await station.add(first, second)
        await station.detect(
            detection(first, blackbird, 1.0, confidence=0.7),
            detection(first, blackbird, 2.0, confidence=0.6999999999999999),
            detection(first, robin, 3.0, confidence=0.65),
            detection(second, blackbird, 1.0, confidence=1.0),
        )
        params = {"min_confidence": 0.7}
        summary = await _get(client, SUMMARY, **params)
        assert (summary["detection_count"], summary["species_count"]) == (2, 1)
        assert summary["new_species_count"] == 1  # the robin never reached 0.7
        timeline = await _get(client, TIMELINE, bucket="hour", timezone="UTC", **params)
        assert [item["detection_count"] for item in timeline["items"]] == [1, 1]
        heatmap = await _get(client, HEATMAP, timezone="UTC", **params)
        assert [cell["detection_count"] for cell in heatmap["items"]] == [1, 1]
        detections = await _get(client, "/api/v1/detections", **params)
        assert len(detections["items"]) == summary["detection_count"]

        everything = await _get(client, SUMMARY, min_confidence=0.0)
        assert (everything["detection_count"], everything["species_count"]) == (4, 2)

    async def test_inside_a_band_is_refused(self, client: httpx.AsyncClient) -> None:
        """0.75 lies inside band 7: refused, not rounded."""
        for path in (SUMMARY, CATEGORIES, TIMELINE, HEATMAP):
            params: dict[str, Any] = {"min_confidence": 0.75, "bucket": "day"}
            response = await client.get(path, params=params)
            assert response.status_code == 422, path
            assert response.json()["errors"][0]["code"] == "not_supported"


async def _register(station: Station, *models: AnalysisModelInfo) -> list[str]:
    """Register further analysis models; the test model comes with ``detect``."""
    async with AsyncSession(station.engine) as session:
        ids = [await add_test_model(session, info) for info in models]
        await session.commit()
    return ids


@pytest.mark.integration
class TestModels:
    """Counts by the model that made them; species without sound classes."""

    async def test_shared_species_and_sound_class(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A species both analyzers report counts for each; an engine is no species."""
        (bats_model,) = await _register(
            station, other_test_model("bats-1").model_copy(update={"analyzer": "bats"})
        )
        mic = microphone()
        blackbird = species("Turdus merula", {"en": "Common Blackbird"})
        engine = species("Engine", {"en": "Engine"}, category="environment")
        engine.record_type = "sound_class"
        rec = recording(mic, T0)
        await station.add(mic, blackbird, engine)
        await station.add(rec)
        await station.detect(
            detection(rec, blackbird, 1.0),
            detection(rec, blackbird, 2.0, analyzer="bats", model_id=bats_model),
            detection(rec, engine, 3.0),
        )
        summary = await _get(client, SUMMARY)
        assert (summary["detection_count"], summary["species_count"]) == (3, 1)
        assert summary["new_species_count"] == 1
        for analyzer, detections, species_count in (("bats", 1, 1), ("birdnet", 2, 1)):
            body = await _get(client, TIMELINE, bucket="day", analyzer=analyzer)
            [item] = body["items"]
            assert (item["detection_count"], item["species_count"]) == (detections, species_count)

    async def test_two_models_of_one_analyzer(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Two BirdNET versions on the same recording are not added up: 422 until chosen."""
        (newer,) = await _register(station, other_test_model("2.0"))
        mic = microphone()
        blackbird = species("Turdus merula", {"en": "Common Blackbird"})
        rec = recording(mic, T0)
        await station.add(mic, blackbird)
        await station.add(rec)
        await station.detect(
            detection(rec, blackbird, 1.0),
            detection(rec, blackbird, 1.0, model_id=newer),
        )
        for path in (SUMMARY, CATEGORIES, TIMELINE, HEATMAP, CONFIDENCE):
            response = await client.get(path, params={"bucket": "day"})
            assert response.status_code == 422, path
            body = response.json()
            assert body["analyzer"] == "birdnet"
            assert body["model_ids"] == sorted([TEST_MODEL_ID, newer])
            error = body["errors"][0]
            assert (error["pointer"], error["code"]) == ("model_id", "not_supported")
            assert newer in error["detail"]
        for model in (TEST_MODEL_ID, newer):
            summary = await _get(client, SUMMARY, model_id=model)
            assert (summary["detection_count"], summary["new_species_count"]) == (1, 1)
            categories = await _get(client, CATEGORIES, model_id=model)
            assert [item["detection_count"] for item in categories["items"]] == [1]
            body = await _get(client, HEATMAP, model_id=model)
            assert [cell["detection_count"] for cell in body["items"]] == [1]
            bands = await _get(client, CONFIDENCE, model_id=model)
            assert sum(band["detection_count"] for band in bands["items"]) == 1


@pytest.mark.integration
class TestCategoryStats:
    """Detection and distinct-class figures per species category (GET /stats/categories)."""

    async def test_empty(self, client: httpx.AsyncClient) -> None:
        """An empty station answers with an empty items list."""
        assert await _get(client, CATEGORIES) == {"items": []}

    async def test_three_categories_order_record_type_and_validation(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Counts, record_type and validation in SpeciesCategory order, reading rollups only."""
        mic = microphone()
        # Deliberately seed out of SpeciesCategory order: environment, insect, bird.
        engine = species(
            "Engine", {"en": "Engine"}, category="environment", record_type="sound_class"
        )
        siren = species("Siren", {"en": "Siren"}, category="environment", record_type="sound_class")
        cricket = species("Gryllus campestris", {"en": "Field Cricket"}, category="insect")
        blackbird = species("Turdus merula", {"en": "Common Blackbird"}, category="bird")
        robin = species("Erithacus rubecula", {"en": "European Robin"}, category="bird")
        rec = recording(mic, T0)
        await station.add(mic, engine, siren, cricket, blackbird, robin)
        await station.add(rec)
        await station.detect(
            detection(rec, engine, 0.5, confidence=0.8),
            detection(rec, engine, 1.5, confidence=0.9),
            detection(rec, siren, 2.5, confidence=0.7),
            detection(rec, cricket, 3.0, confidence=0.6),
            detection(rec, cricket, 4.0, confidence=0.8),
            detection(rec, blackbird, 5.0, confidence=0.9),
            detection(rec, blackbird, 6.0, confidence=0.8, review_state="rejected"),
            detection(rec, blackbird, 7.0, confidence=0.7),
            detection(rec, robin, 8.0, confidence=0.85),
        )
        expected = {
            "items": [
                {
                    "category": "bird",
                    "record_type": "species",
                    "detection_count": 4,
                    "species_count": 2,
                    "validation": "benchmarked",
                },
                {
                    "category": "insect",
                    "record_type": "species",
                    "detection_count": 2,
                    "species_count": 1,
                    "validation": "unvalidated",
                },
                {
                    "category": "environment",
                    "record_type": "sound_class",
                    "detection_count": 3,
                    "species_count": 2,
                    "validation": "unvalidated",
                },
            ]
        }
        assert await _get(client, CATEGORIES) == expected
        # Retention deletes rows from ``detections``; the rollups still answer the same.
        async with AsyncSession(station.engine) as session:
            await session.execute(delete(Detection))
            await session.commit()
        assert await _get(client, CATEGORIES) == expected

    async def test_window_cuts_out_category_and_sum_matches_summary(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A window omits categories without detections in it and agrees with /stats/summary."""
        mic = microphone()
        blackbird = species("Turdus merula", {"en": "Common Blackbird"}, category="bird")
        cricket = species("Gryllus campestris", {"en": "Field Cricket"}, category="insect")
        engine = species(
            "Engine", {"en": "Engine"}, category="environment", record_type="sound_class"
        )
        rec_day1_early = recording(mic, T0)
        rec_day1_later = recording(mic, T0 + timedelta(hours=2))
        rec_day2 = recording(mic, T0 + timedelta(days=1))
        await station.add(mic, blackbird, cricket, engine)
        await station.add(rec_day1_early, rec_day1_later, rec_day2)
        await station.detect(
            detection(rec_day1_early, blackbird, 1.0, confidence=0.9),
            detection(rec_day1_early, blackbird, 4.0, confidence=0.8),
            detection(rec_day1_later, cricket, 2.0, confidence=0.7),
            detection(rec_day2, engine, 1.0, confidence=0.85),
        )

        window = {"from": "2026-11-09T06:00:00Z", "to": "2026-11-10T00:00:00Z"}
        body = await _get(client, CATEGORIES, **window)
        assert [item["category"] for item in body["items"]] == ["bird", "insect"]
        summary = await _get(client, SUMMARY, **window)
        assert sum(item["detection_count"] for item in body["items"]) == summary["detection_count"]

        all_time = await _get(client, CATEGORIES)
        all_summary = await _get(client, SUMMARY)
        assert (
            sum(item["detection_count"] for item in all_time["items"])
            == all_summary["detection_count"]
        )

    async def test_min_confidence_narrows_and_refuses_non_tenth(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """``min_confidence=0.5`` narrows counts; ``0.55`` is refused like /stats/summary."""
        mic = microphone()
        blackbird = species("Turdus merula", {"en": "Common Blackbird"}, category="bird")
        robin = species("Erithacus rubecula", {"en": "European Robin"}, category="bird")
        cricket = species("Gryllus campestris", {"en": "Field Cricket"}, category="insect")
        rec = recording(mic, T0)
        await station.add(mic, blackbird, robin, cricket)
        await station.add(rec)
        await station.detect(
            detection(rec, blackbird, 1.0, confidence=0.8),
            detection(rec, blackbird, 3.0, confidence=0.5),
            detection(rec, robin, 5.0, confidence=0.45),
            detection(rec, cricket, 7.0, confidence=0.35),
        )

        narrowed = await _get(client, CATEGORIES, min_confidence=0.5)
        assert narrowed == {
            "items": [
                {
                    "category": "bird",
                    "record_type": "species",
                    "detection_count": 2,
                    "species_count": 1,
                    "validation": "benchmarked",
                }
            ]
        }

        summary_refused = await client.get(SUMMARY, params={"min_confidence": 0.55})
        categories_refused = await client.get(CATEGORIES, params={"min_confidence": 0.55})
        assert categories_refused.status_code == summary_refused.status_code == 422
        assert categories_refused.json()["errors"] == summary_refused.json()["errors"]

    async def test_two_models_matches_summary(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Two models of one analyzer are refused like /stats/summary; two analyzers merge."""
        newer, bats_model = await _register(
            station,
            other_test_model("2.0"),
            other_test_model("bats-1").model_copy(update={"analyzer": "bats"}),
        )
        mic = microphone()
        blackbird = species("Turdus merula", {"en": "Common Blackbird"}, category="bird")
        pipistrelle = species("Pipistrellus pipistrellus", {"en": "Pipistrelle"}, category="bat")
        rec = recording(mic, T0)
        await station.add(mic, blackbird, pipistrelle)
        await station.add(rec)
        await station.detect(
            detection(rec, blackbird, 1.0),
            detection(rec, blackbird, 2.0, model_id=newer),
            detection(rec, pipistrelle, 3.0, analyzer="bats", model_id=bats_model),
        )

        summary_refused = await client.get(SUMMARY)
        categories_refused = await client.get(CATEGORIES)
        assert categories_refused.status_code == summary_refused.status_code == 422
        assert categories_refused.json()["errors"] == summary_refused.json()["errors"]

        # Choosing one model of birdnet alongside bats answers 200 for both endpoints.
        chosen = await _get(client, CATEGORIES, model_id=f"{newer},{bats_model}")
        chosen_summary = await _get(client, SUMMARY, model_id=f"{newer},{bats_model}")
        assert [item["category"] for item in chosen["items"]] == ["bird", "bat"]
        assert (
            sum(item["detection_count"] for item in chosen["items"])
            == chosen_summary["detection_count"]
        )

    @pytest.mark.parametrize(
        ("params", "pointer", "code"),
        [
            ({"from": "2026-11-10T00:30:00Z"}, "from", "not_on_hour"),
            ({"to": "2026-11-10T00:00:01Z"}, "to", "not_on_hour"),
            ({"from": "2026-11-10T06:00:00Z", "to": "2026-11-09T06:00:00Z"}, "to", "invalid_range"),
        ],
    )
    async def test_invalid_window_matches_summary(
        self, client: httpx.AsyncClient, params: dict[str, Any], pointer: str, code: str
    ) -> None:
        """Window checks reuse /stats/summary's rules."""
        response = await client.get(CATEGORIES, params=params)
        summary = await client.get(SUMMARY, params=params)
        assert response.status_code == summary.status_code == 422
        assert response.json()["errors"][0]["pointer"] == pointer
        assert response.json()["errors"][0]["code"] == code
        assert response.json()["errors"] == summary.json()["errors"]


@pytest.mark.integration
class TestStorage:
    """Disk use, thresholds, breakdown and forecast."""

    async def test_empty_station(self, client: httpx.AsyncClient) -> None:
        """Without settings and recordings: default thresholds, zero breakdown."""
        body = await _get(client, "/api/v1/storage")
        assert body["thresholds"] == {
            "warning_percent": 70.0,
            "critical_percent": 80.0,
            "emergency_percent": 90.0,
        }
        breakdown = body["breakdown"]
        assert (breakdown["recordings_raw_bytes"], breakdown["recordings_processed_bytes"]) == (
            0,
            0,
        )
        assert breakdown["clips_bytes"] == 0
        assert 0 <= breakdown["other_bytes"] <= body["used_bytes"]
        assert body["growth_bytes_per_day"] is None
        assert body["days_until_cleanup"] is None
        assert body["oldest_recording_at"] is None
        assert body["held_for_archive_bytes"] == 0
        assert body["used_bytes"] + body["free_bytes"] <= body["total_bytes"]
        writable = body["used_bytes"] + body["free_bytes"]
        assert body["used_percent"] == round(body["used_bytes"] * 100 / writable, 2)
        assert body["retention_level"] in {"normal", "warning", "critical", "emergency"}

    async def test_clips_count_on_the_same_filesystem(
        self, client: httpx.AsyncClient, workspace: Path
    ) -> None:
        """The analyzers' clip directories are summed; ``other_bytes`` is the rest of ``used``."""
        clips = workspace / "birdnet" / "clips" / "2026-11-10"
        clips.mkdir(parents=True)
        (clips / "a.wav").write_bytes(b"\0" * 300)
        (clips / "b.wav").write_bytes(b"\0" * 200)
        body = await _get(client, "/api/v1/storage")
        breakdown = body["breakdown"]
        assert breakdown["clips_bytes"] == 500
        assert breakdown["other_bytes"] == max(0, body["used_bytes"] - 500)

    async def test_breakdown_and_forecast(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Only audio still on disk counts; growth is the last day's rate while recording."""
        await station.add(
            SettingsSection(
                section="storage",
                value={"warning_percent": 60, "critical_percent": 75, "emergency_percent": 85},
            )
        )
        mic = microphone()
        recent = datetime.now(UTC) - timedelta(hours=2)
        await station.add(mic)
        await station.add(
            recording(mic, T0, raw_size_bytes=100, processed_size_bytes=10),
            recording(mic, T0 - timedelta(days=1), raw_size_bytes=5, deleted_at=T0),
            recording(mic, recent, raw_size_bytes=1000, processed_size_bytes=0),
        )
        body = await _get(client, "/api/v1/storage")
        assert body["thresholds"]["warning_percent"] == 60
        breakdown = body["breakdown"]
        assert (breakdown["recordings_raw_bytes"], breakdown["recordings_processed_bytes"]) == (
            1100,
            10,
        )
        assert body["oldest_recording_at"] == "2026-11-09T06:00:00Z"
        # 1000 bytes in a 10-second segment: 100 bytes a second, all day
        assert body["growth_bytes_per_day"] == pytest.approx(100 * DAY_S)
        if body["retention_level"] == "normal":
            assert body["days_until_cleanup"] > 0
        else:
            assert body["days_until_cleanup"] is None

    async def test_growth_ignores_a_pause(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Ten hours without recording in the window do not lower the rate."""
        mic = microphone()
        now = datetime.now(UTC)
        await station.add(mic)
        await station.add(
            recording(mic, now - timedelta(hours=20), raw_size_bytes=1000, processed_size_bytes=0),
            # the Recorder stood still from here ...
            recording(mic, now - timedelta(hours=8), raw_size_bytes=1000, processed_size_bytes=0),
            # ... and an older segment, deleted since, still counts as written
            recording(
                mic,
                now - timedelta(hours=23),
                raw_size_bytes=1000,
                processed_size_bytes=0,
                deleted_at=now,
            ),
        )
        body = await _get(client, "/api/v1/storage")
        assert body["growth_bytes_per_day"] == pytest.approx(100 * DAY_S)

    async def test_growth_of_a_young_station(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A station recording for minutes reports its full rate, not a day's average."""
        first, second = microphone(), microphone()
        now = datetime.now(UTC)
        await station.add(first, second)
        await station.add(
            recording(
                first, now - timedelta(minutes=5), raw_size_bytes=500, processed_size_bytes=0
            ),
            recording(
                second, now - timedelta(minutes=5), raw_size_bytes=50, processed_size_bytes=0
            ),
            # outside the window: gone from the rate
            recording(first, now - timedelta(hours=25), raw_size_bytes=10**9),
        )
        body = await _get(client, "/api/v1/storage")
        # 50 and 5 bytes a second, both microphones at once
        assert body["growth_bytes_per_day"] == pytest.approx(55 * DAY_S)

    async def test_held_for_archive(self, client: httpx.AsyncClient, station: Station) -> None:
        """Both streams of what the archive still owes; nothing without a target."""
        mic = microphone()
        await station.add(mic)
        await station.add(
            recording(mic, T0, raw_size_bytes=100, processed_size_bytes=10),
            recording(mic, T0 + timedelta(seconds=10), raw_size_bytes=7, uploaded_at=T0),
            recording(mic, T0 + timedelta(seconds=20), raw_size_bytes=5, deleted_at=T0),
        )
        assert (await _get(client, "/api/v1/storage"))["held_for_archive_bytes"] == 0
        await station.modules(cloud_sync=True)
        assert (await _get(client, "/api/v1/storage"))["held_for_archive_bytes"] == 0
        await station.add(
            SettingsSection(section="sync", value={"remote_type": "sftp", "remote_config": {}})
        )
        assert (await _get(client, "/api/v1/storage"))["held_for_archive_bytes"] == 110

    async def test_unmeasurable_filesystem(self, station: Station, tmp_path: Path) -> None:
        """A missing mount is a 503 problem, not a crash."""
        reader = create_station_engine(tmp_path / "silvasonic.db", read_only=True)
        app = create_app(ApiSettings(API_STORAGE_PATH=tmp_path / "absent"), engine=reader)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
            response = await http.get("/api/v1/storage")
        await reader.dispose()
        assert response.status_code == 503
        assert response.json()["code"] == "storage_unavailable"
