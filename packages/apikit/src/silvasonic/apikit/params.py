"""Request parameters shared by the routes, as the contract names them.

Array parameters use ``style: form, explode: false`` in the contract:
``?species_id=turdus-merula,erithacus-rubecula``.  A repeated parameter
(``?species_id=a&species_id=b``) is accepted as well.
"""

import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Header, Query
from pydantic import AwareDatetime
from silvasonic.apikit.pagination import DEFAULT_LIMIT, MAX_LIMIT
from silvasonic.apikit.problems import invalid_parameter

__all__ = [
    "DEFAULT_LIMIT",
    "AcceptLanguage",
    "Cursor",
    "From",
    "Limit",
    "ListParam",
    "MinConfidence",
    "To",
    "check_range",
    "parse_choices",
    "parse_timezone",
    "parse_uuids",
    "split_list",
]

From = Annotated[
    AwareDatetime | None,
    Query(alias="from", description="Start of the time range, inclusive (RFC 3339)"),
]
To = Annotated[
    AwareDatetime | None,
    Query(alias="to", description="End of the time range, exclusive (RFC 3339)"),
]
Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
Cursor = Annotated[str | None, Query(description="The next_cursor of the previous page")]
MinConfidence = Annotated[float | None, Query(ge=0, le=1)]
ListParam = Annotated[list[str] | None, Query()]
AcceptLanguage = Annotated[str | None, Header()]


def split_list(values: Iterable[str] | None) -> list[str]:
    """Split comma-separated values; drop empty entries, keep the order."""
    if not values:
        return []
    return [part.strip() for value in values for part in value.split(",") if part.strip()]


def parse_uuids(name: str, values: Iterable[str] | None) -> list[uuid.UUID]:
    """Parse an array parameter of identifiers.

    Raises:
        ApiError: 422 for a value that is not a UUID.
    """
    result: list[uuid.UUID] = []
    for value in split_list(values):
        try:
            result.append(uuid.UUID(value))
        except ValueError as exc:
            raise invalid_parameter(name, "invalid_format", f"{value!r} is not a UUID.") from exc
    return result


def parse_choices(name: str, values: Iterable[str] | None, allowed: Iterable[str]) -> list[str]:
    """Parse an array parameter whose values form a closed enum.

    Raises:
        ApiError: 422 for a value outside ``allowed``.
    """
    choices = list(allowed)
    result = split_list(values)
    for value in result:
        if value not in choices:
            raise invalid_parameter(
                name, "not_allowed", f"{value!r} is not one of {', '.join(choices)}."
            )
    return result


def check_range(start: datetime | None, end: datetime | None) -> None:
    """Refuse a range that ends before it starts (``from`` inclusive, ``to`` exclusive).

    Raises:
        ApiError: 422 if ``to`` is not later than ``from``.
    """
    if start is not None and end is not None and end <= start:
        raise invalid_parameter("to", "invalid_range", "'to' must be later than 'from'.")


def parse_timezone(value: str | None, default: str) -> ZoneInfo:
    """Return the IANA time zone ``value``, or ``default`` when absent.

    Raises:
        ApiError: 422 for a name the time zone database does not know.
    """
    name = value or default
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise invalid_parameter(
            "timezone", "unknown_timezone", f"{name!r} is not an IANA time zone."
        ) from exc
