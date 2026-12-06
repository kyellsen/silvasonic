"""Integration tests: GET /detections, /detections/{id}, /species, /species/{id}."""

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
import pytest
from silvasonic.core.database.models import Detection, Microphone, Recording
from silvasonic.test_utils.analysis_models import TEST_MODEL

from ._factories import T0, Station, detection, microphone, recording, species


@dataclass
class Birds:
    """The rows ``_birds`` wrote."""

    mic_a: Microphone
    mic_b: Microphone
    rec_a: Recording
    best: Detection
    weak: Detection
    rejected: Detection
    red: Detection
    orphan: Detection


async def _birds(station: Station) -> Birds:
    """Two microphones, a blackbird, a robin and a bat species, with detections.

    Blackbird: 0.9 and 0.6 on mic A, rejected 0.95 on mic B.  Robin: 0.7 on mic B,
    a day later.  Bat: never detected.  One detection has no species.
    """
    mic_a, mic_b = microphone(), microphone()
    blackbird = species(
        "Turdus merula",
        {"en": "Common Blackbird", "de": "Amsel"},
        descriptions={"en": "A thrush.", "de": "Eine Drossel."},
        description_sources={
            "de": {"url": "https://de.wikipedia.org/wiki/Amsel", "license": "CC BY-SA 4.0"}
        },
        image_path="wiki_images/turdus-merula.jpg",
        image_author="A. Photographer",
        image_license="CC BY 4.0",
        conservation_status="LC",
    )
    robin = species("Erithacus rubecula", {"en": "European Robin", "de": "Rotkehlchen"})
    bat = species("Pipistrellus pipistrellus", {"en": "Common Pipistrelle"}, category="bat")
    rec_a = recording(mic_a, T0)
    rec_b = recording(mic_b, T0 + timedelta(days=1))
    await station.add(mic_a, mic_b, blackbird, robin, bat)
    await station.add(rec_a, rec_b)
    best = detection(rec_a, blackbird, offset_s=1.5, confidence=0.9, clip_path="clips/a.wav")
    weak = detection(rec_a, blackbird, offset_s=6.0, confidence=0.6)
    rejected = detection(rec_b, blackbird, confidence=0.95, review_state="rejected")
    red = detection(rec_b, robin, offset_s=3.0, confidence=0.7)
    orphan = detection(rec_b, None, confidence=0.99)
    await station.detect(best, weak, rejected, red, orphan)
    return Birds(mic_a, mic_b, rec_a, best, weak, rejected, red, orphan)


@pytest.mark.integration
class TestDetections:
    """Classification results."""

    async def test_empty(self, client: httpx.AsyncClient) -> None:
        """No detections, one empty page."""
        response = await client.get("/api/v1/detections")
        assert (response.status_code, response.json()) == (200, {"items": [], "next_cursor": None})

    async def test_representation_and_language(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A detection names its species in the requested language."""
        rows = await _birds(station)
        best = rows.best
        response = await client.get(
            f"/api/v1/detections/{best.id}",
            headers={"Accept-Language": "de-DE,de;q=0.9"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["species_id"] == "turdus-merula"
        assert body["common_name"] == "Amsel"
        assert body["microphone_id"] == str(rows.mic_a.id)
        assert body["offset_s"] == 1.5
        assert body["started_at"] == "2026-11-09T06:00:01.500000Z"
        assert body["clip_url"] == f"/api/v1/detections/{best.id}/clip"
        # The version of the model row the detection names (ADR-0046)
        assert body["model_version"] == TEST_MODEL.version
        assert body["review"]["state"] == "unreviewed"
        english = await client.get(f"/api/v1/detections/{best.id}")
        assert english.json()["common_name"] == "Common Blackbird"

    async def test_detection_without_species_is_not_shown(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """The contract requires a species; a detection without one is left out."""
        rows = await _birds(station)
        orphan_id = str(rows.orphan.id)
        listed = [item["id"] for item in (await client.get("/api/v1/detections")).json()["items"]]
        assert orphan_id not in listed
        assert len(listed) == 4
        assert (await client.get(f"/api/v1/detections/{orphan_id}")).status_code == 404

    async def test_filters_and_sort(self, client: httpx.AsyncClient, station: Station) -> None:
        """Species, microphone, confidence, review and window filters; sort by confidence."""
        rows = await _birds(station)

        async def ids(**params: Any) -> list[str]:
            response = await client.get("/api/v1/detections", params=params)
            assert response.status_code == 200, response.text
            return [item["id"] for item in response.json()["items"]]

        def id_of(name: str) -> str:
            row: Detection = getattr(rows, name)
            return str(row.id)

        assert await ids(species_id="erithacus-rubecula") == [id_of("red")]
        assert await ids(microphone_id=str(rows.mic_a.id), sort="started_at") == [
            id_of("best"),
            id_of("weak"),
        ]
        assert await ids(min_confidence=0.8, sort="-confidence") == [
            id_of("rejected"),
            id_of("best"),
        ]
        assert await ids(review_state="rejected") == [id_of("rejected")]
        assert await ids(review_state="unreviewed,confirmed", recording_id=str(rows.rec_a.id)) == [
            id_of("weak"),
            id_of("best"),
        ]
        assert await ids(analyzer="bats") == []
        assert await ids(**{"from": "2026-11-10T00:00:00Z"}) == [id_of("red"), id_of("rejected")]

    async def test_category(self, client: httpx.AsyncClient, station: Station) -> None:
        """The detected species' category, comma-separated or repeated; unknown matches nothing."""
        rows = await _birds(station)
        daubenton = species("Myotis daubentonii", {"en": "Daubenton's Bat"}, category="bat")
        await station.add(daubenton)
        bat = detection(rows.rec_a, daubenton, offset_s=9.0, analyzer="bats")
        await station.detect(bat)

        async def ids(params: Any) -> set[str]:
            response = await client.get("/api/v1/detections", params=params)
            assert response.status_code == 200, response.text
            return {item["id"] for item in response.json()["items"]}

        birds = {str(d.id) for d in (rows.best, rows.weak, rows.rejected, rows.red)}
        assert await ids({"category": "bat"}) == {str(bat.id)}
        assert await ids({"category": "bird"}) == birds
        assert await ids({"category": "bird,bat"}) == birds | {str(bat.id)}
        assert await ids([("category", "bird"), ("category", "bat")]) == birds | {str(bat.id)}
        assert await ids({"category": "dragon"}) == set()
        assert await ids({"category": "bat", "species_id": "turdus-merula"}) == set()

    async def test_paging_by_confidence(self, client: httpx.AsyncClient, station: Station) -> None:
        """Paging over a float key returns every detection once."""
        await _birds(station)
        seen: list[float] = []
        cursor = None
        while True:
            params: dict[str, Any] = {"limit": 1, "sort": "-confidence"}
            if cursor:
                params["cursor"] = cursor
            body = (await client.get("/api/v1/detections", params=params)).json()
            seen += [item["confidence"] for item in body["items"]]
            cursor = body["next_cursor"]
            if cursor is None:
                break
        assert seen == [0.95, 0.9, 0.7, 0.6]

    @pytest.mark.parametrize(
        ("params", "pointer"),
        [
            ({"review_state": "maybe"}, "review_state"),
            ({"microphone_id": "a,b"}, "microphone_id"),
            ({"min_confidence": 1.5}, "min_confidence"),
            ({"sort": "species"}, "sort"),
        ],
    )
    async def test_invalid_parameters(
        self, client: httpx.AsyncClient, params: dict[str, Any], pointer: str
    ) -> None:
        """Each invalid parameter is a 422 problem that names it."""
        response = await client.get("/api/v1/detections", params=params)
        assert response.status_code == 422
        assert [error["pointer"] for error in response.json()["errors"]] == [pointer]

    async def test_unknown_and_malformed_id(self, client: httpx.AsyncClient) -> None:
        """404 for an unknown UUID, 422 for something that is none."""
        missing = await client.get("/api/v1/detections/0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f")
        assert missing.status_code == 404
        assert (await client.get("/api/v1/detections/42")).status_code == 422


@pytest.mark.integration
class TestSpecies:
    """Species with their statistics."""

    async def test_empty(self, client: httpx.AsyncClient) -> None:
        """No species, one empty page; also with ``detected=false``."""
        for params in ({}, {"detected": "false"}):
            response = await client.get("/api/v1/species", params=params)
            assert response.json() == {"items": [], "next_cursor": None}

    async def test_detected_species_with_statistics(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Rejected detections do not count; the newest detected species comes first."""
        await _birds(station)
        response = await client.get("/api/v1/species", headers={"Accept-Language": "de"})
        assert response.status_code == 200
        items = response.json()["items"]
        assert [item["id"] for item in items] == ["erithacus-rubecula", "turdus-merula"]
        blackbird = items[1]
        assert blackbird["common_name"] == "Amsel"
        assert blackbird["common_names"] == {"en": "Common Blackbird", "de": "Amsel"}
        assert blackbird["description"] == "Eine Drossel."
        assert blackbird["description_attribution"] == (
            "CC BY-SA 4.0, https://de.wikipedia.org/wiki/Amsel"
        )
        assert blackbird["reference_url"] == "https://de.wikipedia.org/wiki/Amsel"
        assert blackbird["image_url"] == "/api/v1/species/turdus-merula/image"
        assert blackbird["image_attribution"] == "A. Photographer, CC BY 4.0"
        assert blackbird["analyzers"] == ["birdnet"]
        assert blackbird["stats"] == {
            "detection_count": 2,
            "first_detected_at": "2026-11-09T06:00:01.500000Z",
            "last_detected_at": "2026-11-09T06:00:06Z",
            "max_confidence": 0.9,
            "first_ever_detected_at": "2026-11-09T06:00:01.500000Z",
        }

    async def test_all_species_and_filters(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """``detected=false`` adds the never detected; search, category, window, confidence."""
        await _birds(station)

        async def ids(**params: Any) -> list[str]:
            response = await client.get("/api/v1/species", params=params)
            assert response.status_code == 200, response.text
            return [item["id"] for item in response.json()["items"]]

        assert await ids(detected="false", sort="name") == [
            "turdus-merula",  # Common Blackbird
            "pipistrellus-pipistrellus",  # Common Pipistrelle
            "erithacus-rubecula",  # European Robin
        ]
        assert await ids(detected="false", category="bat") == ["pipistrellus-pipistrellus"]
        assert await ids(detected="false", q="kehl") == ["erithacus-rubecula"]
        assert await ids(detected="false", q="TURDUS") == ["turdus-merula"]
        assert await ids(detected="false", q="100%") == []
        assert await ids(min_confidence=0.8) == ["turdus-merula"]
        assert await ids(**{"to": "2026-11-10T00:00:00Z"}) == ["turdus-merula"]
        assert await ids(sort="-detection_count") == ["turdus-merula", "erithacus-rubecula"]
        # The rarest first; one never detected still comes last.
        assert await ids(sort="detection_count") == ["erithacus-rubecula", "turdus-merula"]
        assert await ids(sort="detection_count", detected="false") == [
            "erithacus-rubecula",
            "turdus-merula",
            "pipistrellus-pipistrellus",
        ]
        assert await ids(analyzer="bats") == []
        assert await ids(watched="true") == []

    async def test_window_keeps_first_ever(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Within a later window the blackbird counts nothing; first_ever stays."""
        await _birds(station)
        response = await client.get(
            "/api/v1/species/turdus-merula", headers={"Accept-Language": "fr"}
        )
        body = response.json()
        assert body["common_name"] == "Common Blackbird"  # station language
        assert body["stats"]["first_ever_detected_at"] == "2026-11-09T06:00:01.500000Z"

    async def test_paging_rarest_first(self, client: httpx.AsyncClient, station: Station) -> None:
        """Paging fewest detections first returns each species once, the never detected last."""
        await _birds(station)
        ids: list[str] = []
        cursor = None
        while True:
            params: dict[str, Any] = {"limit": 1, "sort": "detection_count", "detected": "false"}
            if cursor:
                params["cursor"] = cursor
            response = await client.get("/api/v1/species", params=params)
            assert response.status_code == 200, response.text
            body = response.json()
            ids += [item["id"] for item in body["items"]]
            cursor = body["next_cursor"]
            if cursor is None:
                break
        assert ids == ["erithacus-rubecula", "turdus-merula", "pipistrellus-pipistrellus"]

    async def test_paging_by_name(self, client: httpx.AsyncClient, station: Station) -> None:
        """Paging by name in German returns each species once, in German order."""
        await _birds(station)
        names: list[str] = []
        cursor = None
        while True:
            params: dict[str, Any] = {"limit": 1, "sort": "name", "detected": "false"}
            if cursor:
                params["cursor"] = cursor
            body = (
                await client.get(
                    "/api/v1/species", params=params, headers={"Accept-Language": "de"}
                )
            ).json()
            names += [item["common_name"] for item in body["items"]]
            cursor = body["next_cursor"]
            if cursor is None:
                break
        assert names == ["Amsel", "Common Pipistrelle", "Rotkehlchen"]

    async def test_cursor_from_another_language_is_refused(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A name order depends on the language; its cursor does too."""
        await _birds(station)
        params: dict[str, Any] = {"limit": 1, "sort": "name", "detected": "false"}
        first = await client.get(
            "/api/v1/species", params=params, headers={"Accept-Language": "de"}
        )
        params["cursor"] = first.json()["next_cursor"]
        response = await client.get("/api/v1/species", params=params)
        assert response.status_code == 422

    @pytest.mark.parametrize(
        ("params", "pointer"),
        [
            ({"sort": "-confidence"}, "sort"),
            ({"detected": "perhaps"}, "detected"),
            ({"min_confidence": -1}, "min_confidence"),
        ],
    )
    async def test_invalid_parameters(
        self, client: httpx.AsyncClient, params: dict[str, Any], pointer: str
    ) -> None:
        """Each invalid parameter is a 422 problem that names it."""
        response = await client.get("/api/v1/species", params=params)
        assert response.status_code == 422
        assert [error["pointer"] for error in response.json()["errors"]] == [pointer]

    async def test_unknown_and_malformed_id(self, client: httpx.AsyncClient) -> None:
        """404 for an unknown slug, 422 for something that is no slug."""
        assert (await client.get("/api/v1/species/turdus-merula")).status_code == 404
        malformed = await client.get("/api/v1/species/Turdus merula")
        assert malformed.status_code == 422
        assert malformed.json()["errors"][0]["pointer"] == "species_id"


@pytest.mark.integration
class TestLanguageChain:
    """Requested language, then English, then the scientific name; ``Vary`` says so."""

    async def test_without_english_the_scientific_name(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A name in neither the requested language nor English is the scientific one."""
        mic = microphone()
        shrike = species("Lanius collurio", {"de": "Neuntöter", "fr": "Pie-grièche écorcheur"})
        rec = recording(mic, T0)
        await station.add(mic, shrike)
        await station.add(rec)
        found = detection(rec, shrike, confidence=0.8)
        await station.detect(found)
        spanish = {"Accept-Language": "es"}

        body = (await client.get(f"/api/v1/detections/{found.id}", headers=spanish)).json()
        assert body["common_name"] == "Lanius collurio"
        body = (await client.get("/api/v1/species/lanius-collurio", headers=spanish)).json()
        assert (body["common_name"], body["description"]) == ("Lanius collurio", None)
        german = {"Accept-Language": "de"}
        body = (await client.get(f"/api/v1/detections/{found.id}", headers=german)).json()
        assert body["common_name"] == "Neuntöter"

    async def test_vary(self, client: httpx.AsyncClient, station: Station) -> None:
        """Every response that chooses names by language says so to caches."""
        rows = await _birds(station)
        for path in (
            "/api/v1/detections",
            f"/api/v1/detections/{rows.best.id}",
            "/api/v1/species",
            "/api/v1/species/turdus-merula",
        ):
            response = await client.get(path)
            assert response.status_code == 200, path
            assert response.headers["vary"] == "Accept-Language", path
        assert "vary" not in (await client.get("/api/v1/station/status")).headers
