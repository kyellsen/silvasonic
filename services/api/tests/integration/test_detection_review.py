"""Integration tests: ``PATCH /detections/{detection_id}`` on a real SQLite file.

Covers every state transition and refusal of detection review:
- confirm, reject, correct with an existing species, note, and back to unreviewed
- idempotency: the same patch twice keeps the same row and ``reviewed_at``
- refusals: writes off (403), unknown detection (404), orphan detection without
  species (404), ``confirmed`` with ``corrected_species_id`` (422), unknown
  corrected species (422), read-only fields (422), invalid bodies (422), and
  locked database (503)
- contract conformity against ``docs/api/openapi.yaml`` (``Detection`` & ``Problem``)
- side-effect freedom: never deletes or moves the detection, its clip or its recording,
  leaves other detections untouched, and preserves detection rollup statistics
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
import yaml
from silvasonic.api.deps import get_session
from silvasonic.core.database import session as database_session
from silvasonic.core.database.models import Detection, Recording
from sqlalchemy import select

from ._factories import (
    T0,
    StaticStatus,
    Station,
    detection,
    microphone,
    recording,
    species,
    write_wav,
)
from .test_contract import CONTRACT_FILE, assert_conforms
from .test_module_writes import _app

MERGE_PATCH = {"Content-Type": "application/merge-patch+json"}
COLUMNS = tuple(column.key for column in Detection.__table__.columns)


@pytest.fixture(scope="module")
def contract() -> dict[str, Any]:
    """The contract document."""
    loaded: dict[str, Any] = yaml.safe_load(CONTRACT_FILE.read_text(encoding="utf-8"))
    return loaded


@pytest.fixture
async def writable(
    station: Station, status: StaticStatus, workspace: Path, tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    """The API with writes switched on, on its own writable engine."""
    app, engines = _app(status, workspace, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
        yield http
    for engine in engines:
        await engine.dispose()


def _url(detection_id: uuid.UUID | str) -> str:
    return f"/api/v1/detections/{detection_id}"


async def _row(station: Station, detection_id: uuid.UUID) -> dict[str, Any]:
    """Every stored column of one detection row."""
    async with station.engine.connect() as connection:
        row = (
            await connection.execute(
                select(*Detection.__table__.columns).where(Detection.id == detection_id)
            )
        ).one()
    return {key: getattr(row, key) for key in COLUMNS}


def _writes(logs: Sequence[Mapping[str, Any]]) -> list[tuple[str, Any, Any]]:
    return [
        (entry["field"], entry["old"], entry["new"])
        for entry in logs
        if entry.get("event") == "api.write"
    ]


def _assert_problem(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == code


async def _patch(
    http: httpx.AsyncClient,
    detection_id: uuid.UUID | str,
    body: Any,
    *,
    headers: Mapping[str, str] | None = None,
) -> httpx.Response:
    merged_headers = {**MERGE_PATCH, **(headers or {})}
    return await http.patch(_url(detection_id), json=body, headers=merged_headers)


async def _seed_pair(
    station: Station, workspace: Path
) -> tuple[Detection, Detection, Path, Recording]:
    """Seed two species, one recording, and two detections (one with a WAV clip)."""
    mic = microphone()
    blackbird = species("Turdus merula", {"en": "Common Blackbird", "de": "Amsel"})
    robin = species("Erithacus rubecula", {"en": "European Robin", "de": "Rotkehlchen"})
    rec = recording(mic, T0)
    await station.add(mic, blackbird, robin)
    await station.add(rec)
    target = detection(rec, blackbird, offset_s=1.0, confidence=0.88, clip_path="clips/target.wav")
    other = detection(rec, robin, offset_s=5.0, confidence=0.77)
    await station.detect(target, other)
    clip = workspace / "birdnet" / "clips" / "target.wav"
    write_wav(clip)
    return target, other, clip, rec


@pytest.mark.integration
class TestReviewDetection:
    """Confirm, reject, correct, note and reset a detection."""

    async def test_confirm_and_language_header(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        workspace: Path,
        contract: dict[str, Any],
    ) -> None:
        """Confirming stores state, server timestamp, null reviewer, and respects language."""
        target, other, clip, _ = await _seed_pair(station, workspace)
        before_target = await _row(station, target.id)
        before_other = await _row(station, other.id)
        clip_bytes = clip.read_bytes()

        with structlog.testing.capture_logs() as logs:
            response = await _patch(
                writable,
                target.id,
                {"review": {"state": "confirmed", "note": "Clear song"}},
                headers={"Accept-Language": "de"},
            )
        assert response.status_code == 200, response.text
        assert_conforms(contract, response)
        assert "accept-language" in response.headers.get("vary", "").lower()

        body = response.json()
        assert body["common_name"] == "Amsel"
        assert body["review"]["state"] == "confirmed"
        assert body["review"]["corrected_species_id"] is None
        assert body["review"]["note"] == "Clear song"
        assert body["review"]["reviewed_by"] is None
        reviewed_at = datetime.fromisoformat(body["review"]["reviewed_at"])
        assert abs((datetime.now(UTC) - reviewed_at).total_seconds()) < 5

        after_target = await _row(station, target.id)
        assert after_target == {
            **before_target,
            "review_state": "confirmed",
            "review_note": "Clear song",
            "reviewed_at": reviewed_at,
            "reviewed_by": None,
        }
        assert await _row(station, other.id) == before_other
        assert clip.read_bytes() == clip_bytes
        assert _writes(logs) == [
            ("review_note", None, "Clear song"),
            ("review_state", "unreviewed", "confirmed"),
        ]

    async def test_reject_correct_and_back_to_unreviewed(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        workspace: Path,
        contract: dict[str, Any],
    ) -> None:
        """Reject with a correction and note, update note alone, then reset to unreviewed."""
        target, _, clip, rec = await _seed_pair(station, workspace)
        before_clip = clip.read_bytes()

        # Reject and correct to European Robin.
        corrected = await _patch(
            writable,
            target.id,
            {
                "review": {
                    "state": "rejected",
                    "corrected_species_id": "erithacus-rubecula",
                    "note": "Power supply hum? No, robin.",
                }
            },
        )
        assert corrected.status_code == 200, corrected.text
        assert_conforms(contract, corrected)
        assert corrected.json()["review"]["state"] == "rejected"
        assert corrected.json()["review"]["corrected_species_id"] == "erithacus-rubecula"
        assert corrected.json()["review"]["note"] == "Power supply hum? No, robin."

        # Merge patch omitting corrected_species_id keeps it while clearing note.
        cleared_note = await _patch(
            writable,
            target.id,
            {"review": {"state": "rejected", "note": None}},
        )
        assert cleared_note.status_code == 200, cleared_note.text
        assert_conforms(contract, cleared_note)
        assert cleared_note.json()["review"]["corrected_species_id"] == "erithacus-rubecula"
        assert cleared_note.json()["review"]["note"] is None

        # Back to unreviewed clears corrected_species_id, note, reviewed_at, reviewed_by.
        reset = await _patch(writable, target.id, {"review": {"state": "unreviewed"}})
        assert reset.status_code == 200, reset.text
        assert_conforms(contract, reset)
        assert reset.json()["review"] == {
            "state": "unreviewed",
            "corrected_species_id": None,
            "note": None,
            "reviewed_at": None,
            "reviewed_by": None,
        }

        # Neither clip nor recording nor detection was deleted or moved.
        assert clip.read_bytes() == before_clip
        async with station.engine.connect() as connection:
            stored_rec = (
                await connection.execute(select(Recording.id).where(Recording.id == rec.id))
            ).scalar_one_or_none()
        assert stored_rec == rec.id

    async def test_same_patch_twice_gives_same_row(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        workspace: Path,
        contract: dict[str, Any],
    ) -> None:
        """Repeating the exact same patch leaves ``reviewed_at`` intact and logs nothing."""
        target, _, _, _ = await _seed_pair(station, workspace)
        payload = {"review": {"state": "rejected", "note": "Power supply"}}

        first = await _patch(writable, target.id, payload)
        assert first.status_code == 200, first.text
        assert_conforms(contract, first)
        stored_after_first = await _row(station, target.id)

        with structlog.testing.capture_logs() as logs:
            second = await _patch(writable, target.id, payload)
        assert second.status_code == 200, second.text
        assert_conforms(contract, second)
        assert second.json() == first.json()
        assert await _row(station, target.id) == stored_after_first
        assert _writes(logs) == []

    async def test_statistics_keep_counting_rejected_detections(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        workspace: Path,
    ) -> None:
        """Per V-2, rejecting a detection does not alter the rollup statistics."""
        target, _, _, _ = await _seed_pair(station, workspace)
        before = (await writable.get("/api/v1/stats/summary")).json()
        assert before["detection_count"] == 2

        response = await _patch(writable, target.id, {"review": {"state": "rejected"}})
        assert response.status_code == 200, response.text

        after = (await writable.get("/api/v1/stats/summary")).json()
        assert after["detection_count"] == before["detection_count"]

    async def test_answer_needs_no_read_after_commit(
        self,
        station: Station,
        status: StaticStatus,
        workspace: Path,
        tmp_path: Path,
    ) -> None:
        """The answer is built inside the write transaction, not from a later read."""
        target, _, _, _ = await _seed_pair(station, workspace)
        app, engines = _app(status, workspace, tmp_path)

        async def broken() -> AsyncIterator[Any]:
            raise RuntimeError("read engine down")
            yield  # pragma: no cover

        app.dependency_overrides[get_session] = broken
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
            response = await _patch(http, target.id, {"review": {"state": "confirmed"}})
        for engine in engines:
            await engine.dispose()
        assert response.status_code == 200, response.text
        assert response.json()["review"]["state"] == "confirmed"


@pytest.mark.integration
class TestReviewDetectionRefusals:
    """Every refusal leaves the database and audit log untouched."""

    @pytest.mark.parametrize(
        "body",
        [
            {"review": {"state": "confirmed"}},
            {"review": {"state": "not-a-state"}},
        ],
        ids=["valid", "invalid"],
    )
    async def test_writes_off(
        self,
        client: httpx.AsyncClient,
        station: Station,
        workspace: Path,
        contract: dict[str, Any],
        body: dict[str, Any],
    ) -> None:
        """403 ``writes_disabled`` before the body is judged; nothing stored."""
        target, _, _, _ = await _seed_pair(station, workspace)
        before = await _row(station, target.id)
        response = await _patch(client, target.id, body)
        _assert_problem(response, 403, "writes_disabled")
        assert_conforms(contract, response)
        assert await _row(station, target.id) == before

    async def test_unknown_detection_is_404(
        self, writable: httpx.AsyncClient, contract: dict[str, Any]
    ) -> None:
        """Unknown UUID answers 404 ``not_found``."""
        response = await _patch(writable, uuid.uuid4(), {"review": {"state": "confirmed"}})
        _assert_problem(response, 404, "not_found")
        assert_conforms(contract, response)

    async def test_orphan_detection_without_species_is_404(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
    ) -> None:
        """A detection with ``species_id = NULL`` is invisible to GET and PATCH alike (404)."""
        mic = microphone()
        rec = recording(mic, T0)
        await station.add(mic)
        await station.add(rec)
        orphan = detection(rec, None, offset_s=1.0, confidence=0.9)
        await station.detect(orphan)
        before = await _row(station, orphan.id)
        response = await _patch(writable, orphan.id, {"review": {"state": "confirmed"}})
        _assert_problem(response, 404, "not_found")
        assert_conforms(contract, response)
        assert await _row(station, orphan.id) == before

    async def test_confirmed_with_corrected_species_is_422(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        workspace: Path,
        contract: dict[str, Any],
    ) -> None:
        """Confirming with a corrected species is refused (422) without mutating the row."""
        target, _, _, _ = await _seed_pair(station, workspace)
        before = await _row(station, target.id)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(
                writable,
                target.id,
                {"review": {"state": "confirmed", "corrected_species_id": "erithacus-rubecula"}},
            )
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        error = response.json()["errors"][0]
        assert (error["pointer"], error["code"]) == ("/review/corrected_species_id", "not_allowed")
        assert _writes(logs) == []
        assert await _row(station, target.id) == before

    async def test_unknown_corrected_species_is_422(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        workspace: Path,
        contract: dict[str, Any],
    ) -> None:
        """A corrected species not in the station's species table is refused (422)."""
        target, _, _, _ = await _seed_pair(station, workspace)
        before = await _row(station, target.id)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(
                writable,
                target.id,
                {"review": {"state": "rejected", "corrected_species_id": "no-such-species"}},
            )
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        error = response.json()["errors"][0]
        assert (error["pointer"], error["code"]) == (
            "/review/corrected_species_id",
            "unknown_species",
        )
        assert _writes(logs) == []
        assert await _row(station, target.id) == before

    async def test_confirming_corrected_detection_without_clearing_is_422_and_with_null_is_200(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        workspace: Path,
        contract: dict[str, Any],
    ) -> None:
        """Merge-patch keeps stored correction; confirming must pass null to clear it."""
        target, _, _, _ = await _seed_pair(station, workspace)
        first = await _patch(
            writable,
            target.id,
            {"review": {"state": "rejected", "corrected_species_id": "erithacus-rubecula"}},
        )
        assert first.status_code == 200
        stored = await _row(station, target.id)

        refused = await _patch(writable, target.id, {"review": {"state": "confirmed"}})
        _assert_problem(refused, 422, "validation_failed")
        assert_conforms(contract, refused)
        assert await _row(station, target.id) == stored

        ok = await _patch(
            writable,
            target.id,
            {"review": {"state": "confirmed", "corrected_species_id": None}},
        )
        assert ok.status_code == 200, ok.text
        assert_conforms(contract, ok)
        assert ok.json()["review"]["state"] == "confirmed"
        assert ok.json()["review"]["corrected_species_id"] is None

    @pytest.mark.parametrize(
        ("body", "pointer", "code"),
        [
            ({}, "/review", "required"),
            ({"review": {}}, "/review/state", "required"),
            ({"review": {"state": "maybe"}}, "/review/state", "not_allowed"),
            ({"review": {"state": None}}, "/review/state", "not_allowed"),
            (
                {"review": {"state": "rejected", "corrected_species_id": "Not A Slug"}},
                "/review/corrected_species_id",
                "invalid_format",
            ),
            (
                {"review": {"state": "rejected", "corrected_species_id": 7}},
                "/review/corrected_species_id",
                "invalid_type",
            ),
            (
                {"review": {"state": "rejected", "note": "x" * 1001}},
                "/review/note",
                "too_long",
            ),
            (
                {"review": {"state": "rejected", "note": 12}},
                "/review/note",
                "invalid_type",
            ),
            (
                {"review": {"state": "confirmed", "reviewed_at": "2026-11-10T06:00:00Z"}},
                "/review/reviewed_at",
                "not_allowed",
            ),
            (
                {
                    "review": {
                        "state": "confirmed",
                        "reviewed_by": "0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f",
                    }
                },
                "/review/reviewed_by",
                "not_allowed",
            ),
            (
                {"review": {"state": "unreviewed", "note": "nope"}},
                "/review/note",
                "not_allowed",
            ),
            (
                {"review": {"state": "unreviewed", "corrected_species_id": "erithacus-rubecula"}},
                "/review/corrected_species_id",
                "not_allowed",
            ),
            ({"review": {"state": "confirmed"}, "confidence": 0.99}, "/confidence", "invalid"),
        ],
        ids=[
            "missing-review",
            "missing-state",
            "unknown-state",
            "null-state",
            "bad-slug",
            "number-slug",
            "long-note",
            "number-note",
            "readonly-reviewed-at",
            "readonly-reviewed-by",
            "unreviewed-with-note",
            "unreviewed-with-correction",
            "unknown-top-field",
        ],
    )
    async def test_invalid_bodies(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        workspace: Path,
        contract: dict[str, Any],
        body: dict[str, Any],
        pointer: str,
        code: str,
    ) -> None:
        """Every invalid body answers 422 with the offending field pointer."""
        target, _, _, _ = await _seed_pair(station, workspace)
        before = await _row(station, target.id)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, target.id, body)
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        error = response.json()["errors"][0]
        assert (error["pointer"], error["code"]) == (pointer, code)
        assert _writes(logs) == []
        assert await _row(station, target.id) == before

    @pytest.mark.parametrize(
        "body", [[], None, "confirmed", 1], ids=["array", "null", "str", "int"]
    )
    async def test_non_object_body_is_422(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        workspace: Path,
        contract: dict[str, Any],
        body: Any,
    ) -> None:
        """Non-object JSON bodies answer 422."""
        target, _, _, _ = await _seed_pair(station, workspace)
        before = await _row(station, target.id)
        response = await writable.patch(
            _url(target.id), content=json.dumps(body), headers=MERGE_PATCH
        )
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        assert await _row(station, target.id) == before

    async def test_database_busy_is_503(
        self,
        station: Station,
        status: StaticStatus,
        workspace: Path,
        tmp_path: Path,
        contract: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A locked database answers 503 ``database_busy`` with ``Retry-After``."""
        monkeypatch.setattr(database_session, "BUSY_TIMEOUT_MS", 200)
        target, _, _, _ = await _seed_pair(station, workspace)
        app, engines = _app(status, workspace, tmp_path)
        holder = sqlite3.connect(tmp_path / "silvasonic.db", isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
                with structlog.testing.capture_logs() as logs:
                    response = await _patch(http, target.id, {"review": {"state": "confirmed"}})
        finally:
            holder.rollback()
            holder.close()
            for engine in engines:
                await engine.dispose()
        _assert_problem(response, 503, "database_busy")
        assert_conforms(contract, response)
        assert response.headers["retry-after"] == "5"
        assert _writes(logs) == []
