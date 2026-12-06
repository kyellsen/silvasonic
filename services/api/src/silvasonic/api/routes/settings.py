"""Settings: ``GET /settings`` and ``GET /settings/{section}`` — reading only.

Each section is a row of the ``settings`` table, read through the Pydantic
model the services themselves parse it with (``SETTINGS_SECTIONS`` in
``silvasonic.core.schemas.settings``): the API keeps no schema of its own, so
a field added to a model is served without a change here.

*   **Sections.**  Every section of ``SETTINGS_SECTIONS`` but ``station``,
    which is served as ``GET /station``.  A section the station has no model
    for (``weather``, ``notifications`` of the contract, or any other name)
    is ``404 not_found``.
*   **Defaults.**  A missing row, and every field a row leaves out, takes the
    model's default, as the service reading it does.
*   **Invalid sections.**  A stored row the model rejects is not passed on
    and never a 500: ``GET /settings/{section}`` answers ``409
    settings_invalid`` with one ``errors`` entry per rejected field (a JSON
    Pointer into the stored section, without the stored value), and ``GET
    /settings`` leaves the section out and puts that same problem document
    under ``invalid_sections``.  Which values a service then runs on is the
    service's own rule (its values in use, or the defaults), and the API
    cannot see it.
*   **Secrets.**  A field marked ``STATION_ONLY`` on its model is left out:
    today the upload target of ``sync`` (its credentials, and the target
    itself, which ``GET /sync`` shows without its secret).  As a safety net,
    a key that names a secret and a value encrypted at rest (``enc:``) are
    dropped too, wherever they sit, and logged: the model should mark it.
*   **ETag.**  ``GET /settings/{section}`` names the version it shows: the
    row's ``revision`` and a hash of the representation, so a later write can
    require it in ``If-Match``.

Nothing here writes: changing a section changes what the Recorder, the
analysis and the upload do, and waits for its own decision.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from silvasonic.api.deps import API_PREFIX, Session
from silvasonic.api.problems import ApiError, field_error_code, problem_document
from silvasonic.core.database.models import SettingsSection
from silvasonic.core.schemas.api import ProblemFieldError
from silvasonic.core.schemas.settings import SETTINGS_SECTIONS, station_only_fields
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger()

router = APIRouter(tags=["Settings"])

#: Sections served elsewhere: ``station`` is ``GET /station`` and ``PATCH /station``.
SERVED_ELSEWHERE = frozenset({"station"})

#: The sections this station serves, by name, in the order of ``config/defaults.yml``.
SECTIONS: Mapping[str, type[BaseModel]] = {
    name: model for name, model in SETTINGS_SECTIONS.items() if name not in SERVED_ELSEWHERE
}

#: The key of ``GET /settings`` that holds the sections the station cannot read.
INVALID_KEY = "invalid_sections"

#: Problem code of a stored section its model rejects.
SETTINGS_INVALID = "settings_invalid"

#: Prefix of a value Fernet-encrypted at rest (``silvasonic.core.crypto``).
ENCRYPTED_PREFIX = "enc:"

#: A key that names a secret: rclone's ``pass``, or one of these words in a
#: ``snake_case`` name (``secret_access_key``, ``client_secret``, ``token``).
#: ``pass`` counts only alone, so a ``high_pass_hz`` stays.
SECRET_KEY = re.compile(
    r"^(pass|passwd)$|(^|_)(password|passphrase|secret|token|credentials?|api_key|private_key)(_|$)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SectionReading:
    """One section as read: its public values, or the problem that keeps them back."""

    name: str
    revision: int
    values: dict[str, Any] | None
    problem: ApiError | None


def scrub(value: Any, section: str, path: str = "") -> Any:
    """``value`` without secret-looking keys and encrypted values, at any depth."""
    if isinstance(value, Mapping):
        kept: dict[str, Any] = {}
        for key, item in value.items():
            where = f"{path}/{key}"
            if SECRET_KEY.search(str(key)) or _encrypted(item):
                logger.warning("api.settings_secret_dropped", section=section, field=where)
                continue
            kept[str(key)] = scrub(item, section, where)
        return kept
    if isinstance(value, list):
        return [scrub(item, section, f"{path}/{index}") for index, item in enumerate(value)]
    return value


def _encrypted(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(ENCRYPTED_PREFIX)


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
        f"The stored settings section {section} does not validate; "
        "the services do not run on it as stored.",
        errors=[
            ProblemFieldError(
                pointer=_pointer(tuple(error["loc"])),
                code=field_error_code(error["type"]),
                detail=error["msg"],
            )
            for error in exc.errors(include_input=False, include_url=False)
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
    """A strong ETag of the representation: the row's revision and a hash of the values."""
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
    """One section, with the ETag of the version shown."""
    if section not in SECTIONS:
        raise ApiError(404, "not_found", f"This station has no settings section {section}.")
    (reading,) = await read_sections(session, [section])
    if reading.problem is not None:
        raise reading.problem
    return JSONResponse(reading.values, headers={"ETag": etag_of(reading)})
