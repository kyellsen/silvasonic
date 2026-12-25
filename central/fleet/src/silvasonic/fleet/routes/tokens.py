"""Station tokens: list them, create one, revoke one (ADR-0047 §2.3).

The same three things the command line does (``python -m silvasonic.fleet
token …``), for the Console.  A secret is in the answer to its creation and
nowhere else.
"""

import uuid

from fastapi import APIRouter, Response
from silvasonic.apikit.pagination import SortOrder, fetch_page
from silvasonic.apikit.params import DEFAULT_LIMIT, Cursor, Limit
from silvasonic.apikit.problems import ApiError, not_found
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.fleet import StationToken, StationTokenCreate, StationTokenCreated
from silvasonic.fleet import models
from silvasonic.fleet.deps import Now, Session, WriteSession
from silvasonic.fleet.tokens import RetiredStationError, create_token, revoke_token
from sqlalchemy import collate, select

router = APIRouter(tags=["Station Tokens"])

_NAME = collate(models.Token.name, "NOCASE")

#: Tokens are listed by name, without regard to case; the id breaks a tie.
ORDER = SortOrder("name", (_NAME, models.Token.id), (False, False), (str, uuid.UUID))


def token_of(token: models.Token) -> StationToken:
    """The contract's ``StationToken`` of a stored token: everything but the secret."""
    return StationToken(
        id=token.id,
        name=token.name,
        token_prefix=token.token_prefix,
        station_id=token.station_id,
        created_at=token.created_at,
        last_used_at=token.last_used_at,
    )


@router.get("/station-tokens", response_model=v1.Page[StationToken])
async def list_station_tokens(
    session: Session, limit: Limit = DEFAULT_LIMIT, cursor: Cursor = None
) -> v1.Page[StationToken]:
    """The tokens stations report with, ordered by name; a revoked one is gone."""
    items, next_cursor = await fetch_page(
        session,
        select(models.Token),
        ORDER,
        limit=limit,
        cursor=cursor,
        key_of=lambda row: (row.Token.name, row.Token.id),
        item_of=lambda row: token_of(row.Token),
    )
    return v1.Page[StationToken](items=items, next_cursor=next_cursor)


@router.post("/station-tokens", status_code=201, response_model=StationTokenCreated)
async def create_station_token(
    session: WriteSession, now: Now, body: StationTokenCreate
) -> StationTokenCreated:
    """Create a token, for a new station or bound to a known one."""
    try:
        token, secret = await create_token(session, body.name, now=now, station_id=body.station_id)
    except LookupError:
        raise not_found("station", body.station_id) from None
    except RetiredStationError:
        raise ApiError(
            409,
            "station_retired",
            "A retired station cannot receive a new token.",
        ) from None
    await session.commit()
    return StationTokenCreated(**token_of(token).model_dump(), token=secret)


@router.delete("/station-tokens/{token_id}", status_code=204, response_class=Response)
async def revoke_station_token(session: WriteSession, token_id: uuid.UUID) -> Response:
    """Revoke a token: its station's next report is refused, its data stays."""
    if not await revoke_token(session, token_id):
        raise not_found("station token", token_id)
    await session.commit()
    return Response(status_code=204)
