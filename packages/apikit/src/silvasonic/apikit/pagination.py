"""Cursor paging (keyset) for the lists of the API.

A list returns ``{items, next_cursor}``.  The cursor names the sort order and
the sort key of the last item served; the next page starts strictly after
that key.  Keyset paging stays correct while new rows arrive, and its cost
does not grow with the page number, unlike ``OFFSET``.

Every sort key ends with the row's unique id, so it orders rows totally.
The cursor is opaque to clients (base64url of a small JSON array); one made
for another sort order, or tampered with, is refused with ``422``.
"""

import base64
import binascii
import json
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from silvasonic.apikit.problems import invalid_parameter
from sqlalchemy import ColumnElement, Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import InstrumentedAttribute

DEFAULT_LIMIT = 50
MAX_LIMIT = 500

#: A value in a sort key: epoch microseconds, a number, a text, or the row id.
type KeyValue = int | float | str | uuid.UUID

#: A column to order by: an SQL expression or a mapped attribute.
type SortColumn = ColumnElement[Any] | InstrumentedAttribute[Any]


@dataclass(frozen=True)
class SortOrder:
    """How a list is ordered, and how a cursor records a position in it.

    Attributes:
        name: The value of the ``sort`` parameter (with any other input the
            order depends on, such as the language of a sort by name).
        columns: The SQL expressions to order by, the unique id last.
        descending: Per column, whether it is ordered descending.
        types: Per column, the Python type of its value in a cursor.
    """

    name: str
    columns: tuple[SortColumn, ...]
    descending: tuple[bool, ...]
    types: tuple[type, ...]

    def order_by(self) -> list[ColumnElement[Any]]:
        """The ``ORDER BY`` clauses."""
        return [
            column.desc() if desc else column.asc()
            for column, desc in zip(self.columns, self.descending, strict=True)
        ]

    def after(self, key: Sequence[KeyValue]) -> ColumnElement[bool]:
        """The condition for rows that come after ``key`` in this order.

        For columns ``(a, b)``, both descending: ``a < :a OR (a = :a AND b < :b)``.
        """
        condition: ColumnElement[bool] | None = None
        for column, desc, value in reversed(
            list(zip(self.columns, self.descending, key, strict=True))
        ):
            beyond = column < value if desc else column > value
            condition = (
                beyond if condition is None else or_(beyond, and_(column == value, condition))
            )
        assert condition is not None  # a sort order has at least one column
        return condition

    def from_key(self, key: Sequence[KeyValue]) -> ColumnElement[bool]:
        """The rows at or beyond ``key``'s first column: implied by :meth:`after`.

        SQLite does not derive a range from the ``OR`` of :meth:`after`; with
        this bound beside it the scan of the first column's index starts at
        ``key`` instead of at the beginning.
        """
        first, desc = self.columns[0], self.descending[0]
        return first <= key[0] if desc else first >= key[0]


def encode_cursor(order: SortOrder, key: Sequence[KeyValue]) -> str:
    """Return the opaque cursor that points after ``key``."""
    values = [value.hex if isinstance(value, uuid.UUID) else value for value in key]
    payload = json.dumps([order.name, values], separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).rstrip(b"=").decode()


def decode_cursor(cursor: str, order: SortOrder) -> tuple[KeyValue, ...]:
    """Return the sort key a cursor points after.

    Raises:
        ApiError: 422 if the cursor is malformed or belongs to another order.
    """
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        name, values = json.loads(base64.urlsafe_b64decode(padded.encode()))
        if name != order.name or len(values) != len(order.types):
            raise ValueError("cursor of another sort order")
        return tuple(_typed(value, kind) for value, kind in zip(values, order.types, strict=True))
    except (ValueError, TypeError, binascii.Error) as exc:
        raise invalid_parameter(
            "cursor",
            "invalid_cursor",
            "Pass back the next_cursor of the previous page, with the same sort.",
        ) from exc


def _typed(value: Any, kind: type) -> KeyValue:
    """Check and convert one decoded cursor value to ``kind``."""
    if kind is uuid.UUID and isinstance(value, str):
        return uuid.UUID(hex=value)
    if kind is float and isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    if kind in (int, str) and type(value) is kind:
        return value
    raise ValueError(f"cursor value {value!r} is not a {kind.__name__}")


async def fetch_page[T](
    session: AsyncSession,
    statement: Select[*tuple[Any, ...]],
    order: SortOrder,
    *,
    limit: int,
    cursor: str | None,
    key_of: Callable[[Any], Sequence[KeyValue]],
    item_of: Callable[[Any], T],
) -> tuple[list[T], str | None]:
    """Run ``statement`` for one page and return its items and the next cursor.

    Args:
        session: The read session.
        statement: The filtered query, without order or limit.
        order: The sort order of the list.
        limit: Items per page.
        cursor: The ``cursor`` parameter, if any.
        key_of: Returns the sort key of a result row, in ``order``'s columns.
        item_of: Turns a result row into a response item.

    Returns:
        The items and the cursor of the next page (``None`` on the last).
    """
    if cursor is not None:
        statement = statement.where(order.after(decode_cursor(cursor, order)))
    rows = (await session.execute(statement.order_by(*order.order_by()).limit(limit + 1))).all()
    next_cursor = encode_cursor(order, key_of(rows[limit - 1])) if len(rows) > limit else None
    return [item_of(row) for row in rows[:limit]], next_cursor


async def count_up_to(
    session: AsyncSession, statement: Select[*tuple[Any, ...]], cap: int, *, column: SortColumn
) -> int:
    """The rows of ``statement``, counted up to ``cap``: its cost stops there.

    ``column`` is one column of the statement's tables; counting it alone
    keeps the joins and filters but reads no other column.
    """
    bounded = statement.with_only_columns(column).limit(cap).subquery()
    return (await session.execute(select(func.count()).select_from(bounded))).scalar_one()


class TooManyRowsError(Exception):
    """A chunked read found more rows than it may return."""


async def fetch_chunks[T](
    sessions: async_sessionmaker[AsyncSession],
    statement: Select[*tuple[Any, ...]],
    order: SortOrder,
    *,
    chunk: int,
    limit: int,
    key_of: Callable[[Any], Sequence[KeyValue]],
    item_of: Callable[[Any], T],
) -> AsyncIterator[list[T]]:
    """Every row of ``statement`` in ``order``, ``chunk`` at a time, until none is left.

    Each chunk is one keyset page read in a session (a read transaction) of
    its own, closed before the chunk is yielded: memory holds one chunk, and
    a slow consumer holds no database snapshot.  The rows are therefore not
    one snapshot: a row written or deleted meanwhile may or may not appear.
    The read never stops early: it ends only with a chunk that is not full.

    Args:
        sessions: Opens one read session per chunk.
        statement: The filtered query, without order or limit.
        order: The order to read in; its first column should have an index.
        chunk: Rows per chunk.
        limit: Rows in all, at most; more raises :class:`TooManyRowsError`.
        key_of: Returns the sort key of a result row, in ``order``'s columns.
        item_of: Turns a result row into an item, inside its session.

    Yields:
        The items of each chunk; never an empty chunk.

    Raises:
        TooManyRowsError: Before any row beyond ``limit`` is yielded.  In a
            streamed response this aborts the transfer, so the client sees a
            failed download, never a well-formed short file.
    """
    key: Sequence[KeyValue] | None = None
    read = 0
    while True:
        page = statement if key is None else statement.where(order.from_key(key), order.after(key))
        async with sessions() as session:
            rows = (await session.execute(page.order_by(*order.order_by()).limit(chunk))).all()
            items = [item_of(row) for row in rows]
        if read + len(items) > limit:
            raise TooManyRowsError(f"more than {limit} rows")
        if items:
            yield items
        read += len(items)
        if len(rows) < chunk:
            return
        key = key_of(rows[-1])


def page_of_sorted[T](
    items: Iterable[T],
    order: SortOrder,
    *,
    limit: int,
    cursor: str | None,
    key_of: Callable[[T], tuple[Any, ...]],
) -> tuple[list[T], str | None]:
    """One page of a list built in memory, ordered ascending by ``key_of``.

    ``order`` names the order and the types of the key in the cursor; its
    columns are not used.  The key must end with a unique id.

    Raises:
        ApiError: 422 if the cursor is malformed or belongs to another order.
    """
    ordered = sorted(items, key=key_of)
    if cursor is not None:
        after: tuple[Any, ...] = decode_cursor(cursor, order)
        ordered = [item for item in ordered if key_of(item) > after]
    page = ordered[:limit]
    next_cursor = encode_cursor(order, key_of(page[-1])) if len(ordered) > limit else None
    return page, next_cursor
