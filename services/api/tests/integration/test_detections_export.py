"""Integration tests: GET /detections/export against a station database."""

import csv
import io
import json
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from fastapi import FastAPI
from silvasonic.api.app import create_app
from silvasonic.api.export import CSV_COLUMNS, RETRY_AFTER_S, ExportDeadlineError
from silvasonic.api.routes import detections as detections_route
from silvasonic.api.settings import ApiSettings
from silvasonic.apikit.pagination import TooManyRowsError
from silvasonic.core.database.models import Detection, Microphone, Recording
from silvasonic.core.database.session import create_station_engine
from silvasonic.test_utils.analysis_models import TEST_MODEL
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import QueuePool
from starlette.types import Message, Scope

from ._factories import T0, StaticStatus, Station, detection, microphone, recording, species

EXPORT = "/api/v1/detections/export"


@dataclass
class Rows:
    """The rows ``_rows`` wrote."""

    mic_a: Microphone
    mic_b: Microphone
    rec_a: Recording
    rec_b: Recording
    detections: list[Detection]


async def _rows(station: Station) -> Rows:
    """Two microphones, three species with awkward names, and detections of each.

    One species' German name holds a comma and quotes, another's English
    name starts like a spreadsheet formula.  Two detections share their
    start; one detection has no species; one bat detection.
    """
    mic_a, mic_b = microphone(), microphone()
    blackbird = species("Turdus merula", {"en": "Common Blackbird", "de": 'Amsel, "schwarz"'})
    robin = species("Erithacus rubecula", {"en": "=HYPERLINK(1)", "de": "Rotkehlchen"})
    bat = species("Myotis daubentonii", {"en": "Daubenton's Bat"}, category="bat")
    rec_a = recording(mic_a, T0)
    rec_b = recording(mic_b, T0 + timedelta(days=1))
    await station.add(mic_a, mic_b, blackbird, robin, bat)
    await station.add(rec_a, rec_b)
    rows = [
        detection(rec_a, blackbird, 1.0, 0.9, clip_path="clips/a.wav"),
        detection(rec_a, robin, 1.0, 0.6),  # same start as the one before
        detection(rec_a, blackbird, 5.0, 0.4, review_state="rejected", review_note="@noise"),
        detection(rec_b, robin, 2.0, 0.8),
        detection(rec_b, bat, 4.0, 0.95, analyzer="bats"),
    ]
    await station.detect(*rows, detection(rec_b, None, 6.0, 0.99))
    return Rows(mic_a, mic_b, rec_a, rec_b, rows)


def _csv(response: httpx.Response) -> list[dict[str, str]]:
    reader = csv.DictReader(io.StringIO(response.content.decode(), newline=""))
    assert reader.fieldnames == list(CSV_COLUMNS)
    return list(reader)


async def _listed(client: httpx.AsyncClient, params: dict[str, Any]) -> list[str]:
    """The ids ``GET /detections`` shows for ``params``, oldest first."""
    response = await client.get(
        "/api/v1/detections", params={**params, "sort": "started_at", "limit": 500}
    )
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


def _between_chunks(monkeypatch: pytest.MonkeyPatch, write: Callable[[], Awaitable[None]]) -> None:
    """Read two rows per chunk and run ``write`` after the first chunk is sent."""
    monkeypatch.setattr(detections_route, "CHUNK_ROWS", 2)
    original = detections_route.fetch_chunks

    def wrapped(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async def chunks() -> AsyncIterator[Any]:
            first = True
            async for chunk in original(*args, **kwargs):
                yield chunk
                if first:
                    first = False
                    await write()

        return chunks()

    monkeypatch.setattr(detections_route, "fetch_chunks", wrapped)


class Gate:
    """``app.state.sessions`` that holds its ``hold``-th session in a query until ``go``.

    The route's own session (the count) is the first; the first chunk's is
    the second.
    """

    def __init__(self, sessions: async_sessionmaker[AsyncSession], *, hold: int) -> None:
        """Open sessions from ``sessions``; hold the ``hold``-th."""
        self._sessions = sessions
        self._hold = hold
        self._opened = 0
        self.holding = anyio.Event()
        self.go = anyio.Event()

    @asynccontextmanager
    async def __call__(self) -> AsyncGenerator[AsyncSession]:
        self._opened += 1
        number = self._opened
        async with self._sessions() as session:
            if number == self._hold:
                await session.execute(text("SELECT 1"))  # a pooled connection is held
                self.holding.set()
                await self.go.wait()
            yield session


@dataclass
class Api:
    """The app, a client of it and its read pool."""

    app: FastAPI
    client: httpx.AsyncClient
    pool: QueuePool

    def gate(self, *, hold: int = 2) -> Gate:
        """Put a :class:`Gate` in front of the app's sessions."""
        gate = Gate(self.app.state.sessions, hold=hold)
        self.app.state.sessions = gate
        return gate


@pytest.fixture
async def api(
    request: pytest.FixtureRequest,
    station: Station,
    status: StaticStatus,
    workspace: Path,
    tmp_path: Path,
) -> AsyncIterator[Api]:
    """The API on the test's database, with the app and its pool at hand.

    Settings of its own come as the indirect parameter, a dict.
    """
    reader = create_station_engine(tmp_path / "silvasonic.db", read_only=True)
    settings = ApiSettings(
        API_STORAGE_PATH=tmp_path,
        API_RECORDINGS_PATH=workspace / "recorder",
        API_ANALYZER_WORKSPACES_PATH=workspace,
        **getattr(request, "param", {}),
    )
    app = create_app(settings, engine=reader, status_source=status)
    pool = reader.sync_engine.pool
    assert isinstance(pool, QueuePool)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
        yield Api(app, http, pool)
    await reader.dispose()


def _export_scope(query: bytes) -> Scope:
    """A raw ASGI request for the export, as a server hands it over."""
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": EXPORT,
        "raw_path": EXPORT.encode(),
        "query_string": query,
        "headers": [(b"host", b"station")],
        "client": ("127.0.0.1", 1),
        "server": ("station", 80),
        "root_path": "",
    }


@pytest.fixture
async def limited(
    station: Station, status: StaticStatus, workspace: Path, tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    """The API with an export limit of three detections."""
    reader = create_station_engine(tmp_path / "silvasonic.db", read_only=True)
    settings = ApiSettings(
        API_STORAGE_PATH=tmp_path,
        API_RECORDINGS_PATH=workspace / "recorder",
        API_ANALYZER_WORKSPACES_PATH=workspace,
        API_EXPORT_MAX_ROWS=3,
    )
    app = create_app(settings, engine=reader, status_source=status)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
        yield http
    await reader.dispose()


@pytest.mark.integration
class TestDetectionsExport:
    """Every detection the filters match, as one CSV or NDJSON file."""

    async def test_empty_station(self, client: httpx.AsyncClient) -> None:
        """No detections: a CSV of its header alone, an empty NDJSON file."""
        response = await client.get(EXPORT, params={"format": "csv"})
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "text/csv; charset=utf-8; header=present"
        disposition = response.headers["content-disposition"]
        assert disposition.startswith('attachment; filename="silvasonic-detections-')
        assert disposition.endswith('.csv"')
        assert response.headers["cache-control"] == "no-store"
        assert _csv(response) == []
        ndjson = await client.get(EXPORT, params={"format": "ndjson"})
        assert (ndjson.status_code, ndjson.content) == (200, b"")
        assert ndjson.headers["content-type"] == "application/x-ndjson"
        assert ndjson.headers["content-disposition"].endswith('.ndjson"')

    async def test_csv_rows(self, client: httpx.AsyncClient, station: Station) -> None:
        """Oldest first, names in the requested language, quoting and formulas made safe."""
        rows = await _rows(station)
        response = await client.get(
            EXPORT, params={"format": "csv"}, headers={"Accept-Language": "de"}
        )
        assert response.status_code == 200, response.text
        assert "Accept-Language" in response.headers["vary"]
        records = _csv(response)
        assert [r["id"] for r in records] == await _listed(client, {})
        assert len(records) == 5  # the detection without a species is left out, as in the list
        first = records[0]
        best = rows.detections[0]
        assert first["started_at"] == "2026-11-09T06:00:01Z"
        assert first["recording_id"] == str(rows.rec_a.id)
        assert first["microphone_id"] == str(rows.mic_a.id)
        assert first["species_id"] == "turdus-merula"
        assert first["scientific_name"] == "Turdus merula"
        assert first["common_name"] == 'Amsel, "schwarz"'
        assert first["confidence"] == "0.9"
        assert first["offset_s"] == "1.0"
        assert first["analyzer"] == "birdnet"
        assert first["model_version"] == TEST_MODEL.version
        assert first["clock_synced"] == "true"
        assert first["clip_url"] == f"/api/v1/detections/{best.id}/clip"
        by_id = {r["id"]: r for r in records}
        assert by_id[str(rows.detections[1].id)]["clip_url"] == ""
        rejected = by_id[str(rows.detections[2].id)]
        assert (rejected["review_state"], rejected["review_note"]) == ("rejected", "'@noise")
        english = _csv(await client.get(EXPORT, params={"format": "csv"}))
        robin = next(r for r in english if r["species_id"] == "erithacus-rubecula")
        assert robin["common_name"] == "'=HYPERLINK(1)"

    async def test_lang_wins_over_the_header(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """``lang`` names the language for a plain link; it wins over ``Accept-Language``."""
        await _rows(station)

        async def names(params: dict[str, str], language: str) -> set[str]:
            response = await client.get(
                EXPORT, params={"format": "csv", **params}, headers={"Accept-Language": language}
            )
            assert response.status_code == 200, response.text
            return {r["common_name"] for r in _csv(response) if r["species_id"] == "turdus-merula"}

        assert await names({"lang": "de"}, "en") == {'Amsel, "schwarz"'}
        assert await names({"lang": "de-AT"}, "en") == {'Amsel, "schwarz"'}
        assert await names({"lang": "en"}, "de") == {"Common Blackbird"}
        assert await names({"lang": "fr"}, "de") == {"Common Blackbird"}  # then English
        assert await names({}, "de") == {'Amsel, "schwarz"'}

    async def test_ndjson_rows_are_the_listed_detections(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Each line is the listed detection with ``category`` and ``validation`` appended."""
        await _rows(station)
        response = await client.get(EXPORT, params={"format": "ndjson"})
        assert response.status_code == 200, response.text
        lines = [json.loads(line) for line in response.content.decode().splitlines()]
        listed = await client.get("/api/v1/detections", params={"sort": "started_at"})
        expected = [
            {
                **item,
                "category": "bat" if item["species_id"] == "myotis-daubentonii" else "bird",
                "validation": (
                    "unvalidated" if item["species_id"] == "myotis-daubentonii" else "benchmarked"
                ),
            }
            for item in listed.json()["items"]
        ]
        assert lines == expected
        for line in lines:
            assert list(line)[-2:] == ["category", "validation"]

    async def test_category_and_validation_in_csv_and_ndjson(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """CSV and NDJSON append category and validation for bird and unvalidated categories."""
        mic = microphone()
        blackbird = species("Turdus merula", {"en": "Common Blackbird"}, category="bird")
        cricket = species("Gryllus campestris", {"en": "Field Cricket"}, category="insect")
        engine = species(
            "Engine", {"en": "Engine"}, category="environment", record_type="sound_class"
        )
        rec = recording(mic, T0)
        await station.add(mic, blackbird, cricket, engine)
        await station.add(rec)
        await station.detect(
            detection(rec, blackbird, 1.0, 0.9),
            detection(rec, cricket, 2.0, 0.8),
            detection(rec, engine, 3.0, 0.7),
        )

        csv_response = await client.get(EXPORT, params={"format": "csv"})
        assert csv_response.status_code == 200, csv_response.text
        raw_rows = list(csv.reader(io.StringIO(csv_response.content.decode(), newline="")))
        assert raw_rows[0] == [
            "id",
            "started_at",
            "ended_at",
            "offset_s",
            "recording_id",
            "microphone_id",
            "species_id",
            "scientific_name",
            "common_name",
            "confidence",
            "analyzer",
            "model_version",
            "clock_synced",
            "clip_url",
            "review_state",
            "corrected_species_id",
            "review_note",
            "reviewed_at",
            "category",
            "validation",
        ]
        csv_records = _csv(csv_response)
        assert [(r["species_id"], r["category"], r["validation"]) for r in csv_records] == [
            ("turdus-merula", "bird", "benchmarked"),
            ("gryllus-campestris", "insect", "unvalidated"),
            ("engine", "environment", "unvalidated"),
        ]

        ndjson_response = await client.get(EXPORT, params={"format": "ndjson"})
        assert ndjson_response.status_code == 200, ndjson_response.text
        ndjson_records = [
            json.loads(line) for line in ndjson_response.content.decode().splitlines()
        ]
        assert [(r["species_id"], r["category"], r["validation"]) for r in ndjson_records] == [
            ("turdus-merula", "bird", "benchmarked"),
            ("gryllus-campestris", "insect", "unvalidated"),
            ("engine", "environment", "unvalidated"),
        ]

    @pytest.mark.parametrize(
        "params",
        [
            {"species_id": "erithacus-rubecula"},
            {"species_id": "turdus-merula,myotis-daubentonii"},
            {"category": "bat"},
            {"analyzer": "birdnet"},
            {"min_confidence": 0.7},
            {"review_state": "unreviewed"},
            {"from": "2026-11-10T00:00:00Z"},
            {"to": "2026-11-10T00:00:00Z", "min_confidence": 0.5},
            {"analyzer": "bats", "category": "bird"},
        ],
    )
    @pytest.mark.parametrize("time_order_from", [0, 10**9], ids=["time-order", "planner"])
    async def test_filters_match_the_list(
        self,
        client: httpx.AsyncClient,
        station: Station,
        monkeypatch: pytest.MonkeyPatch,
        params: dict[str, Any],
        time_order_from: int,
    ) -> None:
        """What the list shows for a filter is what the file holds, read either way."""
        await _rows(station)
        monkeypatch.setattr(detections_route, "TIME_ORDER_MIN_ROWS", time_order_from)
        response = await client.get(EXPORT, params={"format": "csv", **params})
        assert response.status_code == 200, response.text
        assert [r["id"] for r in _csv(response)] == await _listed(client, params)

    async def test_microphone_and_recording_filters(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """The microphone and recording filters, as in the list."""
        rows = await _rows(station)
        for params in (
            {"microphone_id": str(rows.mic_b.id)},
            {"recording_id": str(rows.rec_a.id)},
        ):
            response = await client.get(EXPORT, params={"format": "csv", **params})
            exported = [r["id"] for r in _csv(response)]
            assert exported == await _listed(client, params)
            assert exported

    @pytest.mark.parametrize("time_order_from", [0, 10**9], ids=["time-order", "planner"])
    async def test_streams_in_chunks(
        self,
        client: httpx.AsyncClient,
        station: Station,
        monkeypatch: pytest.MonkeyPatch,
        time_order_from: int,
    ) -> None:
        """Read two at a time, every detection comes once, ties at a chunk's edge included."""
        await _rows(station)
        monkeypatch.setattr(detections_route, "CHUNK_ROWS", 2)
        monkeypatch.setattr(detections_route, "TIME_ORDER_MIN_ROWS", time_order_from)
        for params in (
            {},
            {"category": "bird"},
            {"species_id": "turdus-merula"},
            {"min_confidence": 0.5},
        ):
            response = await client.get(EXPORT, params={"format": "csv", **params})
            exported = [r["id"] for r in _csv(response)]
            assert exported == await _listed(client, params)
        response = await client.get(EXPORT, params={"format": "ndjson"})
        lines = response.content.splitlines()
        assert [json.loads(line)["id"] for line in lines] == await _listed(client, {})

    async def test_the_count_picks_time_order(
        self, client: httpx.AsyncClient, station: Station, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Time order from ``TIME_ORDER_MIN_ROWS`` matches on; below, the planner chooses."""
        await _rows(station)
        monkeypatch.setattr(detections_route, "TIME_ORDER_MIN_ROWS", 3)
        seen: list[bool] = []
        apply = detections_route.DetectionFilters.apply

        def spy(self: Any, query: Any, *, in_time_order: bool = False) -> Any:
            seen.append(in_time_order)
            return apply(self, query, in_time_order=in_time_order)

        monkeypatch.setattr(detections_route.DetectionFilters, "apply", spy)
        for params, time_order in (({"category": "bird"}, True), ({"category": "bat"}, False)):
            seen.clear()
            response = await client.get(EXPORT, params={"format": "csv", **params})
            assert response.status_code == 200, response.text
            assert seen[-1] is time_order, params

    async def test_a_row_written_between_chunks_takes_no_place(
        self, client: httpx.AsyncClient, station: Station, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A detection written mid-export inside the range: every earlier one is in the file."""
        rows = await _rows(station)
        before = await _listed(client, {})
        late = detection(rows.rec_a, None, 3.0, 0.5)
        late.species_id = rows.detections[0].species_id
        late.label = rows.detections[0].label
        _between_chunks(monkeypatch, lambda: station.detect(late))
        response = await client.get(EXPORT, params={"format": "csv"})
        assert response.status_code == 200, response.text
        exported = [r["id"] for r in _csv(response)]
        assert exported == before
        assert str(late.id) not in exported
        # The row is there now, and the next export has it.
        assert str(late.id) in await _listed(client, {})

    async def test_more_rows_than_the_limit_mid_export_fail_the_transfer(
        self, limited: httpx.AsyncClient, station: Station, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A row that comes to match after the count, past the limit: no well-formed short file."""
        rows = await _rows(station)
        rejected = rows.detections[2]

        async def review() -> None:
            async with AsyncSession(station.engine) as session:
                await session.execute(
                    update(Detection)
                    .where(Detection.id == rejected.id)
                    .values(review_state="unreviewed")
                )
                await session.commit()

        _between_chunks(monkeypatch, review)
        params = {"format": "csv", "category": "bird", "review_state": "unreviewed"}
        with pytest.raises(TooManyRowsError):
            await limited.get(EXPORT, params=params)

    async def test_one_export_at_a_time(self, api: Api, station: Station) -> None:
        """While one export streams another is refused with 429; after it, the next one runs."""
        await _rows(station)
        gate = api.gate()
        first: list[httpx.Response] = []
        busy: list[httpx.Response] = []

        async def export() -> None:
            first.append(await api.client.get(EXPORT, params={"format": "csv"}))

        async with anyio.create_task_group() as group:
            group.start_soon(export)
            with anyio.fail_after(5):
                await gate.holding.wait()
            busy.append(await api.client.get(EXPORT, params={"format": "ndjson"}))
            gate.go.set()
        [refused] = busy
        assert refused.status_code == 429
        assert refused.headers["content-type"] == "application/problem+json"
        assert refused.headers["Retry-After"] == str(RETRY_AFTER_S)
        assert refused.json()["code"] == "rate_limited"
        assert first[0].status_code == 200
        assert len(_csv(first[0])) == 5
        again = await api.client.get(EXPORT, params={"format": "csv"})
        assert again.status_code == 200
        assert api.pool.checkedout() == 0

    async def test_a_client_that_goes_away_frees_the_slot(self, api: Api, station: Station) -> None:
        """The client disconnects while a chunk is read: slot and connection are free again."""
        await _rows(station)
        gate = api.gate()
        requested = False
        sent: list[str] = []

        async def receive() -> Message:
            nonlocal requested
            if not requested:
                requested = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await gate.holding.wait()  # the first chunk's query is running
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            sent.append(message["type"])

        with anyio.fail_after(5):
            await api.app(_export_scope(b"format=csv"), receive, send)
        assert sent == ["http.response.start"]
        assert api.pool.checkedout() == 0
        gate.go.set()
        again = await api.client.get(EXPORT, params={"format": "csv"})
        assert again.status_code == 200
        assert len(_csv(again)) == 5

    @pytest.mark.parametrize("api", [{"API_EXPORT_DEADLINE_S": 0.5}], indirect=True)
    async def test_a_client_that_stops_reading_is_cut_off_at_the_deadline(
        self, api: Api, station: Station
    ) -> None:
        """A client that never takes the first chunk: dropped at the deadline, slot free."""
        await _rows(station)
        requested = False
        sent: list[str] = []

        async def receive() -> Message:
            nonlocal requested
            if not requested:
                requested = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await anyio.sleep_forever()  # the client stays connected
            raise AssertionError("unreachable")

        async def send(message: Message) -> None:
            sent.append(message["type"])
            if message["type"] == "http.response.body":
                await anyio.sleep_forever()  # the client stops reading

        with anyio.fail_after(5), pytest.raises(ExportDeadlineError, match=r"0\.5 s"):
            await api.app(_export_scope(b"format=csv"), receive, send)
        # The headers went out, the body never ended: no terminating chunk.
        assert sent == ["http.response.start", "http.response.body"]
        assert api.pool.checkedout() == 0
        again = await api.client.get(EXPORT, params={"format": "csv"})
        assert again.status_code == 200, again.text
        assert len(_csv(again)) == 5

    async def test_a_failure_before_the_response_frees_the_slot(
        self, api: Api, station: Station, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An error after the count, before the response exists, gives the slot back."""
        await _rows(station)

        def broken(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("the chunk reader cannot start")

        with monkeypatch.context() as patch:
            patch.setattr(detections_route, "fetch_chunks", broken)
            with pytest.raises(RuntimeError, match="cannot start"):
                await api.client.get(EXPORT, params={"format": "csv"})
        again = await api.client.get(EXPORT, params={"format": "csv"})
        assert again.status_code == 200, again.text
        assert len(_csv(again)) == 5

    async def test_limit(self, limited: httpx.AsyncClient, station: Station) -> None:
        """More matches than the limit: 422 before any byte; at the limit the file is whole."""
        await _rows(station)
        refused = await limited.get(EXPORT, params={"format": "csv"})
        assert refused.status_code == 422
        assert refused.headers["content-type"] == "application/problem+json"
        body = refused.json()
        assert body["code"] == "export_too_large"
        assert "3" in body["detail"]
        narrowed = await limited.get(
            EXPORT, params={"format": "csv", "category": "bird", "min_confidence": 0.5}
        )
        assert narrowed.status_code == 200, narrowed.text
        assert len(_csv(narrowed)) == 3

    @pytest.mark.parametrize(
        ("params", "pointer"),
        [
            ({}, "format"),
            ({"format": "xlsx"}, "format"),
            ({"format": "csv", "microphone_id": "mic-1"}, "microphone_id"),
            ({"format": "csv", "review_state": "maybe"}, "review_state"),
            ({"format": "csv", "from": "2026-11-10T00:00:00Z", "to": "2026-11-09T00:00:00Z"}, "to"),
            ({"format": "csv", "min_confidence": 2}, "min_confidence"),
            ({"format": "csv", "lang": "de_DE"}, "lang"),
            ({"format": "csv", "lang": "de, en;q=0.5"}, "lang"),
        ],
    )
    async def test_invalid_parameters(
        self, client: httpx.AsyncClient, params: dict[str, Any], pointer: str
    ) -> None:
        """A missing or unknown format and the list's invalid filters are a 422."""
        response = await client.get(EXPORT, params=params)
        assert response.status_code == 422
        body = response.json()
        assert body["code"] == "validation_failed"
        assert [error["pointer"] for error in body["errors"]] == [pointer]
