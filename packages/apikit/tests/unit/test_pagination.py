"""Unit tests for keyset paging: the cursor and the condition that continues after it."""

import uuid
from typing import Any

import pytest
from silvasonic.apikit.pagination import SortOrder, decode_cursor, encode_cursor
from silvasonic.apikit.problems import ApiError
from sqlalchemy import Integer, column
from sqlalchemy.dialects import sqlite


def _sql(statement: Any) -> str:
    compiled = statement.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})
    return " ".join(str(compiled).split())


ORDER = SortOrder("-x", (column("x", Integer), column("id", Integer)), (True, False), (int, int))


@pytest.mark.unit
class TestKeysetPaging:
    """The cursor and the condition that continues after it."""

    def test_cursor_round_trip(self) -> None:
        """A cursor decodes to the key it was made from, ids included."""
        order = SortOrder("-t", (column("t"), column("id")), (True, True), (int, uuid.UUID))
        key = (1_700_000_000_000_000, uuid.UUID(int=5))
        assert decode_cursor(encode_cursor(order, key), order) == key

    def test_float_key_accepts_an_integral_value(self) -> None:
        """JSON writes 1.0 as 1; a confidence of 1 still decodes as float."""
        order = SortOrder("-c", (column("c"), column("id")), (True, True), (float, str))
        assert decode_cursor(encode_cursor(order, (1, "a")), order) == (1.0, "a")

    @pytest.mark.parametrize(
        "cursor",
        [
            "not base64 at all!",
            encode_cursor(SortOrder("other", ORDER.columns, ORDER.descending, ORDER.types), (1, 2)),
            encode_cursor(ORDER, (1,)),
            encode_cursor(ORDER, (True, 2)),
            encode_cursor(ORDER, ("1", 2)),
        ],
    )
    def test_foreign_or_broken_cursor_is_refused(self, cursor: str) -> None:
        """A cursor of another sort, of the wrong shape or tampered with is a 422."""
        with pytest.raises(ApiError) as raised:
            decode_cursor(cursor, ORDER)
        assert raised.value.errors[0].pointer == "cursor"
        assert raised.value.errors[0].code == "invalid_cursor"

    def test_after_expands_mixed_directions(self) -> None:
        """``x DESC, id ASC`` continues with ``x < :x OR (x = :x AND id > :id)``."""
        assert _sql(ORDER.after((10, 3))) == "x < 10 OR x = 10 AND id > 3"

    def test_order_by(self) -> None:
        """Each column carries its direction."""
        assert [_sql(clause) for clause in ORDER.order_by()] == ["x DESC", "id ASC"]
