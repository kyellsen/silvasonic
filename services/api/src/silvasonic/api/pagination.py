"""Moved to :mod:`silvasonic.apikit.pagination` (R3).

This name forwards until the Station API imports the module from there.
"""

from silvasonic.apikit.pagination import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    SortOrder,
    TooManyRowsError,
    count_up_to,
    decode_cursor,
    encode_cursor,
    fetch_chunks,
    fetch_page,
    page_of_sorted,
)

__all__ = [
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "SortOrder",
    "TooManyRowsError",
    "count_up_to",
    "decode_cursor",
    "encode_cursor",
    "fetch_chunks",
    "fetch_page",
    "page_of_sorted",
]
