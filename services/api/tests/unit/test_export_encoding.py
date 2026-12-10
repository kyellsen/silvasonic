"""Unit tests for the detections export: CSV and NDJSON encoding, filters, keyset chunks."""

import csv
import io
import json
import sqlite3
import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
from silvasonic.api.export import (
    CSV_COLUMNS,
    FORMATS,
    ExportRow,
    csv_cell,
    encode_chunks,
    encode_csv,
    encode_ndjson,
)
from silvasonic.api.routes.detections import (
    SORT_ORDERS,
    DetectionFilters,
    detection_filters,
    statement,
    under_fence,
)
from silvasonic.apikit.pagination import SortOrder
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.schema import migrate
from silvasonic.core.schemas import api as v1
from sqlalchemy import Integer, column
from sqlalchemy.dialects import sqlite

T0 = datetime(2026, 11, 9, 6, tzinfo=UTC)


def _sql(statement: Any) -> str:
    compiled = statement.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})
    return " ".join(str(compiled).split())


@pytest.fixture
def schema() -> Iterator[sqlite3.Connection]:
    """The station schema in memory, empty and without statistics, as on a new station."""
    connection = sqlite3.connect(":memory:", isolation_level=None)
    migrate(connection)
    yield connection
    connection.close()


def _plan(schema: sqlite3.Connection, filters: DetectionFilters, *, in_time_order: bool) -> str:
    """SQLite's plan for one export chunk under ``filters``, one step per line."""
    order = SORT_ORDERS["started_at"]
    chunk = (
        filters.apply(statement(), in_time_order=in_time_order)
        .where(under_fence(10))
        .order_by(*order.order_by())
        .limit(1000)
    )
    steps = schema.execute("EXPLAIN QUERY PLAN " + _sql(chunk)).fetchall()
    return "\n".join(step[3] for step in steps)


def _detection(**values: Any) -> v1.Detection:
    review = v1.DetectionReview(
        state=values.pop("review_state", "unreviewed"),
        corrected_species_id=values.pop("corrected_species_id", None),
        note=values.pop("review_note", None),
        reviewed_at=values.pop("reviewed_at", None),
        reviewed_by=None,
    )
    defaults: dict[str, Any] = {
        "id": uuid.UUID(int=1),
        "recording_id": uuid.UUID(int=2),
        "microphone_id": uuid.UUID(int=3),
        "analyzer": "birdnet",
        "species_id": "turdus-merula",
        "scientific_name": "Turdus merula",
        "common_name": "Amsel",
        "started_at": T0,
        "ended_at": T0.replace(second=3),
        "offset_s": 1.5,
        "confidence": 0.91,
        "clock_synced": True,
        "clip_url": "/api/v1/detections/1/clip",
        "model_version": "2.4",
        "details": {"sensitivity": 1.0},
        "review": review,
    }
    return v1.Detection(**{**defaults, **values})


def _row(*, category: str = "bird", **values: Any) -> ExportRow:
    return ExportRow(detection=_detection(**values), category=category)


def _rows(data: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(data.decode(), newline="")))


@pytest.mark.unit
class TestCsvCell:
    """One cell: empty, boolean, number or text safe from spreadsheet formulas."""

    @pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "\t", "\r"])
    def test_formula_start_is_quoted(self, prefix: str) -> None:
        """A text that a spreadsheet would run as a formula gets a leading ``'``."""
        assert csv_cell(f"{prefix}HYPERLINK(1)") == f"'{prefix}HYPERLINK(1)"

    def test_other_values_stay(self) -> None:
        """Plain text and numbers stay as they are, a negative number included."""
        assert csv_cell("Amsel") == "Amsel"
        assert csv_cell("a=b") == "a=b"
        assert csv_cell(0.5) == 0.5
        assert csv_cell(-1.5) == -1.5
        assert csv_cell(0) == 0

    def test_none_and_booleans(self) -> None:
        """``None`` is an empty cell; booleans are written as JSON writes them."""
        assert csv_cell(None) == ""
        assert csv_cell(True) == "true"
        assert csv_cell(False) == "false"


@pytest.mark.unit
class TestEncoding:
    """The CSV and NDJSON lines of detections."""

    def test_csv_header_and_values(self) -> None:
        """The header names the columns; a row holds the contract's values, in UTC."""
        rows = _rows(encode_csv([_row()], header=True))
        assert rows[0] == list(CSV_COLUMNS)
        assert CSV_COLUMNS[-3:] == ("reviewed_at", "category", "validation")
        record = dict(zip(rows[0], rows[1], strict=True))
        assert record["id"] == str(uuid.UUID(int=1))
        assert record["started_at"] == "2026-11-09T06:00:00Z"
        assert record["common_name"] == "Amsel"
        assert record["scientific_name"] == "Turdus merula"
        assert record["confidence"] == "0.91"
        assert record["analyzer"] == "birdnet"
        assert record["model_version"] == "2.4"
        assert record["clock_synced"] == "true"
        assert record["clip_url"] == "/api/v1/detections/1/clip"
        assert record["review_state"] == "unreviewed"
        assert record["corrected_species_id"] == ""
        assert record["reviewed_at"] == ""
        assert record["category"] == "bird"
        assert record["validation"] == "benchmarked"
        assert "details" not in record
        assert "reviewed_by" not in record

    def test_csv_unvalidated_category(self) -> None:
        """An unvalidated category carries its category name and ``unvalidated``."""
        rows = _rows(encode_csv([_row(category="insect")], header=True))
        record = dict(zip(rows[0], rows[1], strict=True))
        assert (record["category"], record["validation"]) == ("insect", "unvalidated")

    def test_csv_review_time(self) -> None:
        """When a detection was reviewed, in UTC as every other timestamp."""
        reviewed = datetime(2026, 11, 10, 9, 30, tzinfo=UTC)
        rows = _rows(encode_csv([_row(reviewed_at=reviewed)], header=True))
        record = dict(zip(rows[0], rows[1], strict=True))
        assert record["reviewed_at"] == "2026-11-10T09:30:00Z"

    def test_csv_lines_end_with_crlf(self) -> None:
        """RFC 4180: every record ends with CRLF."""
        data = encode_csv([_row()], header=True)
        assert data.count(b"\r\n") == 2
        assert data.endswith(b"\r\n")

    def test_csv_quotes_commas_quotes_and_newlines(self) -> None:
        """Names with commas, quotes and line breaks survive a round trip through a CSV reader."""
        name = 'Amsel, "schwarz"\nzweite Zeile'
        data = encode_csv([_row(common_name=name, review_note="ok, sure")], header=False)
        (row,) = _rows(data)
        assert row[CSV_COLUMNS.index("common_name")] == name
        assert row[CSV_COLUMNS.index("review_note")] == "ok, sure"

    def test_csv_refuses_formula_injection(self) -> None:
        """A name or note that starts like a formula is written as text."""
        data = encode_csv(
            [_row(common_name="=cmd|'/c calc'!A1", review_note="@SUM(A1)")], header=False
        )
        (row,) = _rows(data)
        assert row[CSV_COLUMNS.index("common_name")] == "'=cmd|'/c calc'!A1"
        assert row[CSV_COLUMNS.index("review_note")] == "'@SUM(A1)"

    def test_csv_without_header(self) -> None:
        """A later chunk has no header row."""
        assert len(_rows(encode_csv([_row()], header=False))) == 1

    def test_ndjson_is_one_detection_per_line(self) -> None:
        """Each line is one detection with ``category`` and ``validation`` appended."""
        first = _row(category="bird")
        second = _row(category="insect", id=uuid.UUID(int=9), common_name='a "b"')
        lines = encode_ndjson([first, second], header=True).decode().splitlines()
        assert [json.loads(line) for line in lines] == [
            {
                **first.detection.model_dump(mode="json"),
                "category": "bird",
                "validation": "benchmarked",
            },
            {
                **second.detection.model_dump(mode="json"),
                "category": "insect",
                "validation": "unvalidated",
            },
        ]

    def test_formats(self) -> None:
        """Each format names its media type and file extension."""
        assert FORMATS["csv"].media_type.startswith("text/csv")
        assert FORMATS["ndjson"].media_type == "application/x-ndjson"
        assert (FORMATS["csv"].extension, FORMATS["ndjson"].extension) == ("csv", "ndjson")


async def _chunks(*chunks: Sequence[ExportRow]) -> AsyncIterator[Sequence[ExportRow]]:
    for chunk in chunks:
        yield chunk


async def _collect(pieces: AsyncIterator[bytes]) -> bytes:
    return b"".join([piece async for piece in pieces])


@pytest.mark.unit
class TestEncodeChunks:
    """The file as a stream of pieces."""

    async def test_header_once_across_chunks(self) -> None:
        """The CSV header is written before the first chunk only."""
        data = await _collect(encode_chunks(_chunks([_row()], [_row(), _row()]), FORMATS["csv"]))
        rows = _rows(data)
        assert rows[0] == list(CSV_COLUMNS)
        assert len(rows) == 4

    async def test_empty_csv_is_its_header(self) -> None:
        """Without a single row, a CSV still names its columns."""
        data = await _collect(encode_chunks(_chunks(), FORMATS["csv"]))
        assert _rows(data) == [list(CSV_COLUMNS)]

    async def test_empty_ndjson_is_empty(self) -> None:
        """Without a single row, an NDJSON file is empty."""
        assert await _collect(encode_chunks(_chunks(), FORMATS["ndjson"])) == b""


@pytest.mark.unit
class TestExportQuery:
    """The filters the export shares with the list, and how it reads in time order."""

    def test_from_key_bounds_the_first_column(self) -> None:
        """The bound beside the keyset condition: at or past the key in the order's direction."""
        ascending = SortOrder("t", (column("t", Integer), column("id")), (False, False), (int, str))
        descending = SortOrder("-t", (column("t", Integer), column("id")), (True, True), (int, str))
        assert _sql(ascending.from_key((5, "a"))) == "t >= 5"
        assert _sql(descending.from_key((5, "a"))) == "t <= 5"

    @pytest.mark.parametrize(
        ("filters", "own_index"),
        [
            (DetectionFilters(species=["turdus-merula"]), "ix_detections_species_id"),
            (DetectionFilters(analyzers=["birdnet"]), "ix_detections_analyzer"),
            (
                DetectionFilters(microphones=[uuid.UUID(int=3)]),
                "ix_recordings_microphone_id_started_at",
            ),
        ],
        ids=["species", "analyzer", "microphone"],
    )
    def test_time_order_walks_the_time_index(
        self, schema: sqlite3.Connection, filters: DetectionFilters, own_index: str
    ) -> None:
        """A chunk in time order walks ``started_at``; otherwise the filter's own index serves."""
        planned = _plan(schema, filters, in_time_order=False)
        ordered = _plan(schema, filters, in_time_order=True)
        assert own_index in planned
        assert "USE TEMP B-TREE FOR ORDER BY" in planned
        assert "ix_detections_started_at" in ordered
        assert own_index not in ordered
        assert "USE TEMP B-TREE FOR ORDER BY" not in ordered

    def test_a_recording_keeps_its_index(self, schema: sqlite3.Connection) -> None:
        """A recording's detections are few: its index serves in time order too."""
        filters = DetectionFilters(recording_id=uuid.UUID(int=2), species=["turdus-merula"])
        assert "ix_detections_recording_id" in _plan(schema, filters, in_time_order=True)

    def test_filters_are_read_as_the_list_reads_them(self) -> None:
        """Lists split on commas; the range, microphone ids and review states are checked."""
        filters = detection_filters(
            from_=T0,
            to=T0.replace(hour=7),
            species_id=["turdus-merula,erithacus-rubecula"],
            category=["bird"],
            microphone_id=[str(uuid.UUID(int=3))],
            review_state=["unreviewed,confirmed"],
        )
        assert filters.species == ["turdus-merula", "erithacus-rubecula"]
        assert filters.microphones == [uuid.UUID(int=3)]
        assert filters.reviews == ["unreviewed", "confirmed"]
        with pytest.raises(ApiError, match="invalid parameter"):
            detection_filters(from_=T0, to=T0)
        with pytest.raises(ApiError, match="invalid parameter"):
            detection_filters(microphone_id=["mic-1"])
        with pytest.raises(ApiError, match="invalid parameter"):
            detection_filters(review_state=["maybe"])
