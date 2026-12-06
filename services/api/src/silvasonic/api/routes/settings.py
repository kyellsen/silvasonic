"""Settings: ``GET /settings`` and ``GET /settings/{section}`` — reading only.

Each section is a row of the ``settings`` table, read through the Pydantic
model the services themselves parse it with (``SETTINGS_SECTIONS`` in
``silvasonic.core.schemas.settings``): the API keeps no schema of its own, so
a field added to a model is served without a change here.

*   **Sections.**  Only those named in :data:`SERVED_SECTIONS`; every other
    section of ``SETTINGS_SECTIONS`` is named in :data:`NOT_SERVED` with the
    reason, so a section added to core is served only by a decision here
    (a unit test fails until it is made).  ``station`` is ``GET /station``;
    ``auth`` (the default password) is no settings section at all.  A name
    the station serves no settings for is ``404 not_found``.
*   **Defaults.**  A missing row, and every field a row leaves out, takes the
    model's default, as the service reading it does.
*   **Invalid sections.**  A stored row the model rejects is not passed on
    and never a 500: ``GET /settings/{section}`` answers ``409
    settings_invalid`` with one ``errors`` entry per rejected field (a JSON
    Pointer into the stored section and a code; the detail only where it is
    Pydantic's own words, never a validator's message, which may quote the
    stored value), and ``GET /settings`` leaves the section out and puts that
    same problem document under ``invalid_sections``.  The section as stored
    is invalid, and no service uses it as stored; what a service uses instead
    is its own rule, which the API cannot see.
*   **Secrets.**  A field marked ``STATION_ONLY`` on its model is left out:
    today the upload target of ``sync`` (its credentials, and the target
    itself, which ``GET /sync`` shows without its secret).  Behind that, the
    best-effort net of ``silvasonic.api.redaction`` drops keys whose name
    marks a secret and values encrypted at rest (``enc:``), in objects and
    lists, and logs each place once: the model should mark such a field.
*   **ETag.**  ``GET /settings/{section}`` names the version it shows: the
    row's ``revision`` and a hash of the representation, or the revision and
    ``invalid`` for a section that does not validate, so a later write can
    require it in ``If-Match`` and repair exactly that section.

Nothing here writes: changing a section changes what the Recorder, the
analysis and the upload do, and waits for its own decision.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from silvasonic.api.deps import API_PREFIX, Session
from silvasonic.api.problems import ApiError, field_error_code, problem_document
from silvasonic.api.redaction import is_encrypted, is_secret_key
from silvasonic.core.database.models import SettingsSection
from silvasonic.core.schemas.api import ProblemFieldError
from silvasonic.core.schemas.settings import SETTINGS_SECTIONS, station_only_fields
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger()

router = APIRouter(tags=["Settings"])

#: The sections ``GET /settings`` serves, in the order of ``config/defaults.yml``.
SERVED_SECTIONS: tuple[str, ...] = ("recording", "storage", "sync", "birdnet", "bats")

#: The sections of ``SETTINGS_SECTIONS`` that are not served here, and why.
NOT_SERVED: Mapping[str, str] = {
    "station": "served as GET /station and PATCH /station",
}

#: The model of each served section.
SECTIONS: Mapping[str, type[BaseModel]] = {
    name: SETTINGS_SECTIONS[name] for name in SERVED_SECTIONS if name in SETTINGS_SECTIONS
}

#: The key of ``GET /settings`` that holds the sections the station cannot read.
INVALID_KEY = "invalid_sections"

#: Problem code of a stored section its model rejects.
SETTINGS_INVALID = "settings_invalid"

#: Pydantic error types whose message a validator writes itself, and may
#: quote the stored value in (``got 0.9``): their ``detail`` is left out.
VALIDATOR_MESSAGES = frozenset({"value_error", "assertion_error"})

#: Places the net has already logged, so a polling client does not repeat them.
_LOGGED_DROPS: set[tuple[str, str]] = set()


@dataclass(frozen=True)
class SectionReading:
    """One section as read: its public values, or the problem that keeps them back."""

    name: str
    revision: int
    values: dict[str, Any] | None
    problem: ApiError | None


def _dropped(section: str, where: str) -> None:
    if (section, where) not in _LOGGED_DROPS:
        _LOGGED_DROPS.add((section, where))
        logger.warning("api.settings_secret_dropped", section=section, field=where)


def scrub(value: Any, section: str, path: str = "") -> Any:
    """``value`` without secret-looking keys and encrypted values, in objects and lists."""
    if isinstance(value, Mapping):
        kept: dict[str, Any] = {}
        for key, item in value.items():
            where = f"{path}/{key}"
            if is_secret_key(str(key)) or is_encrypted(item):
                _dropped(section, where)
                continue
            kept[str(key)] = scrub(item, section, where)
        return kept
    if isinstance(value, list):
        items: list[Any] = []
        for index, item in enumerate(value):
            if is_encrypted(item):
                _dropped(section, f"{path}/{index}")
                continue
            items.append(scrub(item, section, f"{path}/{index}"))
        return items
    return value


def public_values(section: str, settings: BaseModel) -> dict[str, Any]:
    """The values of a section that may leave the station, as JSON."""
    dumped = settings.model_dump(mode="json", exclude=set(station_only_fields(type(settings))))
    return scrub(dumped, section)


def _pointer(location: tuple[int | str, ...]) -> str:
    """A JSON Pointer into the stored section; ``""`` is the section as a whole."""
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in location)


def invalid(section: str, exc: ValidationError) -> ApiError:
    """``409 settings_invalid``: the stored section, field by field, without its values."""
    return ApiError(
        409,
        SETTINGS_INVALID,
        f"The stored settings section {section} is invalid; no service uses it as it is stored.",
        errors=[
            ProblemFieldError(
                pointer=_pointer(tuple(error["loc"])),
                code=field_error_code(error["type"]),
                detail=None if error["type"] in VALIDATOR_MESSAGES else error["msg"],
            )
            for error in exc.errors(include_input=False, include_url=False, include_context=False)
        ],
    )


def read_section(name: str, row: SettingsSection | None) -> SectionReading:
    """Validate one stored section with its model; the defaults where there is no row."""
    model = SECTIONS[name]
    if row is None:
        return SectionReading(name, 0, public_values(name, model()), None)
    try:
        settings = model.model_validate(row.value)
    except ValidationError as exc:
        logger.warning("api.settings_invalid", section=name, errors=exc.error_count())
        return SectionReading(name, row.revision, None, invalid(name, exc))
    return SectionReading(name, row.revision, public_values(name, settings), None)


async def read_sections(session: AsyncSession, names: list[str]) -> list[SectionReading]:
    """The sections ``names``, in that order, read in one query."""
    rows = {
        row.section: row
        for row in (
            await session.execute(select(SettingsSection).where(SettingsSection.section.in_(names)))
        ).scalars()
    }
    return [read_section(name, rows.get(name)) for name in names]


def etag_of(reading: SectionReading) -> str:
    """A strong ETag of the version shown.

    The row's revision and a hash of the values; for a section that does not
    validate the revision and ``invalid``: nothing of what is stored is
    hashed, so the tag tells nothing about a value it does not show.
    """
    if reading.values is None:
        return f'"{reading.revision}-invalid"'
    body = json.dumps(reading.values, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(body.encode()).hexdigest()[:16]
    return f'"{reading.revision}-{digest}"'


def section_path(name: str) -> str:
    """Where one section is served."""
    return f"{API_PREFIX}/settings/{name}"


@router.get("/settings")
async def get_settings(request: Request, session: Session) -> JSONResponse:
    """All sections at once; one that does not validate is under ``invalid_sections``."""
    body: dict[str, Any] = {}
    problems: dict[str, Any] = {}
    for reading in await read_sections(session, list(SECTIONS)):
        if reading.problem is not None:
            document = problem_document(request, reading.problem, section_path(reading.name))
            problems[reading.name] = document.model_dump(mode="json", exclude_none=True)
        else:
            body[reading.name] = reading.values
    body[INVALID_KEY] = problems
    return JSONResponse(body)


@router.get("/settings/{section}")
async def get_settings_section(section: str, session: Session) -> JSONResponse:
    """One section, with the ETag of the version shown, a valid one or not."""
    if section not in SECTIONS:
        raise ApiError(404, "not_found", f"This station serves no settings section {section}.")
    (reading,) = await read_sections(session, [section])
    if reading.problem is not None:
        reading.problem.headers["ETag"] = etag_of(reading)
        raise reading.problem
    return JSONResponse(reading.values, headers={"ETag": etag_of(reading)})
