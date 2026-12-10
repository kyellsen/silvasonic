"""Detections as a file (``GET /detections/export``): CSV or NDJSON, streamed.

**Formats.**  NDJSON is one ``Detection`` of the contract per line, with the
species' ``category`` and ``validation`` appended.  CSV is RFC 4180 (comma,
``"`` quoting, CRLF), UTF-8 without a byte order mark, with a header row; its
columns are :data:`CSV_COLUMNS`, the contract's field names, the review
flattened to ``review_state``, ``corrected_species_id``, ``review_note`` and
``reviewed_at`` (not who reviewed: a user id means nothing in a table),
``category`` and ``validation`` appended after them, and the analyzer-specific
``details`` left out.

**Spreadsheets.**  A spreadsheet runs a cell that starts with ``=``, ``+``,
``-`` or ``@`` (or a tab or carriage return before one) as a formula.  A text
value that starts so gets a leading ``'``, which a spreadsheet shows as
text (:func:`csv_cell`).  Numbers, booleans and timestamps are written by
this module and never start so, except a negative number, which stays a
number.

**Memory and the database.**  Rows are read in keyset chunks of
:data:`CHUNK_ROWS`, each in a read transaction of its own: memory holds one
chunk, and a slow client holds no WAL snapshot between chunks.  Two reads
can still be long: the count before the first byte, over up to the limit
plus one joined rows, and a chunk of a filter that keeps few rows of a long
range.  The file is not one snapshot; what it guarantees is the route's
fence (``routes/detections.py``): every detection that matched when the
request arrived and was not deleted since.

**Failure.**  A read that fails after the first byte, or finds more rows than
the limit (:class:`~silvasonic.apikit.pagination.TooManyRowsError`), raises out of
the stream: the server drops the connection without the terminating chunk,
and the client reports a failed download instead of keeping a short file.

**One at a time.**  The station streams one export at a time
(:class:`ExportSlot`): a second request is answered ``429`` while the first
streams.  Two would compete for the CPU and the database with the
analyzers and the dashboard, and each holds a connection while a chunk is
read.  The slot is free again when the transfer ends, also when the client
goes away in the middle, and at the latest when the transfer's deadline
passes and it is aborted (:class:`SlotResponse`).
"""

import csv
import io
import json
from collections.abc import AsyncIterable, AsyncIterator, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import anyio
import structlog
from fastapi.responses import StreamingResponse
from silvasonic.apikit.pagination import TooManyRowsError
from silvasonic.apikit.problems import ApiError
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.species import validation_of
from starlette.types import Receive, Scope, Send

logger = structlog.get_logger()

#: Detections read per chunk, in one short read transaction.
CHUNK_ROWS = 1000

#: ``Retry-After`` of the ``429`` while another export streams, in seconds.
RETRY_AFTER_S = 10

#: From this many matches on, the chunks walk the time index (``in_time_order``).
#: Below it a filter's own index is as fast or faster: a chunk re-reads and
#: sorts every match still to come, which costs little for few matches.  On
#: 5 M detections over a year the two ways break even at about 15 000
#: matches of one species; a shorter range moves that point lower.
TIME_ORDER_MIN_ROWS = 10 * CHUNK_ROWS

ExportFormat = Literal["csv", "ndjson"]

#: The CSV columns, in order: the ``Detection`` fields a table can hold.
CSV_COLUMNS: tuple[str, ...] = (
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
)


@dataclass(frozen=True)
class ExportRow:
    """One exported detection paired with its species category."""

    detection: v1.Detection
    category: str


#: First characters that make a spreadsheet read a cell as a formula.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def csv_cell(value: Any) -> Any:
    """One CSV cell: empty for ``None``, ``true``/``false``, text safe from formulas."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str) and value.startswith(FORMULA_PREFIXES):
        return "'" + value
    return value


def csv_record(row: ExportRow) -> list[Any]:
    """The CSV cells of one detection, in :data:`CSV_COLUMNS` order."""
    detection = row.detection
    fields = detection.model_dump(mode="json", exclude={"details", "review"})
    review = detection.review.model_dump(mode="json")
    fields["review_state"] = review["state"]
    fields["corrected_species_id"] = review["corrected_species_id"]
    fields["review_note"] = review["note"]
    fields["reviewed_at"] = review["reviewed_at"]
    fields["category"] = row.category
    fields["validation"] = validation_of(row.category)
    return [csv_cell(fields[column]) for column in CSV_COLUMNS]


def encode_csv(rows: Iterable[ExportRow], *, header: bool) -> bytes:
    """CSV lines of ``rows``, the header row first if ``header``."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    if header:
        writer.writerow(CSV_COLUMNS)
    writer.writerows(csv_record(row) for row in rows)
    return buffer.getvalue().encode()


def ndjson_record(row: ExportRow) -> dict[str, Any]:
    """The JSON object of one exported detection: ``Detection`` plus category and validation."""
    fields = row.detection.model_dump(mode="json")
    fields["category"] = row.category
    fields["validation"] = validation_of(row.category)
    return fields


def encode_ndjson(rows: Iterable[ExportRow], *, header: bool) -> bytes:
    """One JSON detection per line; NDJSON has no header, so ``header`` is ignored."""
    del header
    return b"".join(
        json.dumps(ndjson_record(row), ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        for row in rows
    )


@dataclass(frozen=True)
class FileFormat:
    """How one export format is served."""

    media_type: str
    extension: str
    encode: Callable[..., bytes]


FORMATS: dict[str, FileFormat] = {
    "csv": FileFormat("text/csv; charset=utf-8; header=present", "csv", encode_csv),
    "ndjson": FileFormat("application/x-ndjson", "ndjson", encode_ndjson),
}


class ExportSlot:
    """The one export the station streams at a time."""

    def __init__(self) -> None:
        """A free slot."""
        self._slot = anyio.Semaphore(1)

    def take(self) -> Callable[[], None]:
        """Take the slot, or refuse; returns its release, safe to call more than once.

        Raises:
            ApiError: 429 ``rate_limited`` while another export holds it.
        """
        try:
            self._slot.acquire_nowait()
        except anyio.WouldBlock:
            raise ApiError(
                429,
                "rate_limited",
                "The station is streaming another export; try again when it has finished.",
                headers={"Retry-After": str(RETRY_AFTER_S)},
            ) from None
        released = False

        def release() -> None:
            nonlocal released
            if not released:
                released = True
                self._slot.release()

        return release


class ExportDeadlineError(Exception):
    """An export was still streaming when its deadline passed."""


class SlotResponse(StreamingResponse):
    """A streamed export that releases its slot when the transfer ends, however it ends.

    Starlette cancels the stream when the client disconnects, also in the
    middle of a chunk's query; the ``finally`` runs then too.  A client that
    stays connected but stops reading would hold the slot as long as TCP
    lives, since Starlette has no send timeout: the whole transfer has a
    deadline, after which the stream is cancelled the same way and
    :class:`ExportDeadlineError` drops the connection without the
    terminating chunk.
    """

    def __init__(
        self,
        content: AsyncIterable[bytes],
        *,
        release: Callable[[], None],
        deadline_s: float,
        **kwargs: Any,
    ) -> None:
        """Stream ``content`` for at most ``deadline_s``; call ``release`` once done."""
        super().__init__(content, **kwargs)
        self._release = release
        self._deadline_s = deadline_s

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the response within the deadline, then release the slot.

        Raises:
            ExportDeadlineError: The deadline passed before the last byte.
        """
        try:
            with anyio.move_on_after(self._deadline_s) as deadline:
                await super().__call__(scope, receive, send)
            if deadline.cancelled_caught:
                logger.warning("api.export_deadline", deadline_s=self._deadline_s)
                msg = f"the export took longer than its deadline of {self._deadline_s:g} s"
                raise ExportDeadlineError(msg)
        finally:
            self._release()


async def encode_chunks(
    chunks: AsyncIterator[Sequence[ExportRow]], file_format: FileFormat
) -> AsyncIterator[bytes]:
    """The bytes of the file, one piece per chunk; a CSV header even without rows.

    Raises:
        TooManyRowsError: More rows than the limit turned up while streaming; the
            transfer must fail rather than end as a short file.
    """
    header = True
    try:
        async for chunk in chunks:
            yield file_format.encode(chunk, header=header)
            header = False
    except TooManyRowsError as exc:
        logger.warning("api.export_aborted", reason=str(exc))
        raise
    if header:
        yield file_format.encode((), header=True)
