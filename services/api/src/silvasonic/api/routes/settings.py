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

``PATCH /settings/{section}`` is a write (``silvasonic.api.writes``): a merge
patch judged by ``silvasonic.api.settings_patch``, conditional on that
``ETag``, stored in one transaction.  A database trigger raises the row's
``revision`` on every update, so a patch that changes nothing is not
written.  None of these sections reaches a Recorder: ``recording`` is read
by the Controller's profile matcher, ``storage`` and ``sync`` by the
Processor, ``birdnet`` and ``bats`` by their workers, which watch the
revision (ADR-0031).  Each changed field logs one ``api.write`` line after
the commit, and a repaired invalid section one more; no section served here
holds a secret, since the station-only fields are refused.

A valid change may still delete stored data at once: a lowered storage
threshold the disk already reaches makes the Janitor delete recordings in
its next cycle, a shorter detection horizon deletes detections and their
clips.  Such a change is ``409 would_delete_recordings`` or
``409 would_delete_detections`` unless the client sends ``confirm=true``;
a disk that cannot be measured is ``503 storage_unavailable``, never a
change let through unjudged.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Body, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from silvasonic.api.auth import require_role
from silvasonic.api.deps import API_PREFIX, Session, Settings
from silvasonic.api.redaction import is_encrypted, is_secret_key
from silvasonic.api.routes.storage import disk_usage
from silvasonic.api.settings_patch import (
    HELD,
    READ_ONLY,
    field_errors,
    horizon_lowered,
    leaves,
    lowered_thresholds,
    merge,
    merged_errors,
    operator_errors,
    patch_errors,
    value_at,
)
from silvasonic.api.writes import Writers, audit, precondition_required, require_match, write
from silvasonic.apikit.problems import ApiError, field_error_code, problem_document
from silvasonic.core.database.models import SettingsSection
from silvasonic.core.disk import used_percent
from silvasonic.core.schemas.api import ProblemFieldError
from silvasonic.core.schemas.settings import (
    SETTINGS_SECTIONS,
    station_only_fields,
    valid_section,
)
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


@router.get("/settings", dependencies=[Depends(require_role("viewer"))])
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


def _no_section(section: str) -> ApiError:
    return ApiError(404, "not_found", f"This station serves no settings section {section}.")


def _refused(errors: list[ProblemFieldError]) -> ApiError:
    return ApiError(
        422, "validation_failed", "The change to this section is invalid.", errors=errors
    )


#: What each threshold starts the Janitor deleting, for the 409's detail.
_MODES = {
    "warning_percent": (
        "Housekeeping deletes recordings that are analysed and uploaded, or owed to no archive"
    ),
    "critical_percent": (
        "Defensive deletes uploaded recordings, analysed or not, and without an "
        "archive target any recording by age"
    ),
    "emergency_percent": "Panic deletes the oldest recordings whatever their state",
}

ConfirmDeletion = Annotated[
    bool,
    Query(description="`true` to go ahead with a change that deletes stored data at once"),
]


@dataclass(frozen=True)
class Deletion:
    """What a valid change deletes at once: the 409 without ``confirm``, the audit with it."""

    error: ApiError
    used_percent: float | None  # None: not measured, or not a matter of the disk

    def audited(self) -> dict[str, Any]:
        """The ``new`` value of the ``confirm`` audit line."""
        return {
            "code": self.error.code,
            "fields": [entry.pointer for entry in self.error.errors],
            "used_percent": None if self.used_percent is None else round(self.used_percent, 1),
        }


def _recordings_deleted(
    after: Mapping[str, Any], fields: list[str], percent: float | None
) -> ApiError:
    """The 409 for thresholds lowered to or below the disk's use (``None``: not measured)."""
    use = "could not be measured" if percent is None else f"is at {percent:.1f} %"
    return ApiError(
        409,
        "would_delete_recordings",
        f"The disk {use} of its writable space; at the thresholds sent, retention "
        "deletes recordings from its next cycle on. Send confirm=true to go ahead.",
        errors=[
            ProblemFieldError(
                pointer=f"/{field}",
                code="would_delete_recordings",
                detail=f"{after[field]:g} is at or below the disk's use: "
                f"{_MODES[field]}, until the disk is below {after[field]:g} %.",
            )
            for field in fields
        ],
    )


async def _deletions(
    section: str,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    storage_path: Path,
    *,
    confirm: bool,
) -> list[Deletion]:
    """What the change deletes at once: each a 409 without ``confirm``, an audit line with it.

    A lowered threshold needs the disk's use: one not measurable is 503,
    unless the client confirmed, when every lowered threshold counts.
    """
    deletions: list[Deletion] = []
    if section != "storage":
        return deletions
    if lowered := [field for field in _MODES if after[field] < before[field]]:
        try:
            # Compared unrounded, as the Janitor compares; rounded only where shown.
            percent: float | None = used_percent(await disk_usage(storage_path))
        except ApiError:
            if not confirm:
                raise
            percent = None
        reached = lowered if percent is None else lowered_thresholds(before, after, percent)
        if reached:
            deletions.append(Deletion(_recordings_deleted(after, reached, percent), percent))
    if horizon_lowered(before, after):
        deletions.append(
            Deletion(
                ApiError(
                    409,
                    "would_delete_detections",
                    "Detections older than the new horizon are deleted with their clips in "
                    "the next cleanup; the hourly counts stay. Send confirm=true to go ahead.",
                    errors=[
                        ProblemFieldError(
                            pointer="/detection_max_age_days",
                            code="would_delete_detections",
                            detail="Shorter than the horizon in use.",
                        )
                    ],
                ),
                None,
            )
        )
    return deletions


@router.get("/settings/{section}", dependencies=[Depends(require_role("viewer"))])
async def get_settings_section(section: str, session: Session) -> JSONResponse:
    """One section, with the ETag of the version shown, a valid one or not."""
    if section not in SECTIONS:
        raise _no_section(section)
    (reading,) = await read_sections(session, [section])
    if reading.problem is not None:
        reading.problem.headers["ETag"] = etag_of(reading)
        raise reading.problem
    return JSONResponse(reading.values, headers={"ETag": etag_of(reading)})


@router.patch("/settings/{section}", dependencies=[Depends(require_role("admin"))])
async def update_settings_section(
    section: str,
    patch: Annotated[dict[str, Any], Body(media_type="application/merge-patch+json")],
    writers: Writers,
    settings: Settings,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
    confirm: ConfirmDeletion = False,
) -> JSONResponse:
    """Change fields of one section; the whole section is validated before it is stored."""
    if if_match is None or not if_match.strip():
        raise precondition_required()
    if section not in SECTIONS:
        raise _no_section(section)
    model = SECTIONS[section]
    if not patch:
        raise _refused(
            [ProblemFieldError(pointer="", code="required", detail="Name a field to change.")]
        )
    if errors := patch_errors(
        model,
        patch,
        read_only=READ_ONLY.get(section, frozenset()),
        held=HELD.get(section, frozenset()),
    ) or operator_errors(section, patch):
        raise _refused(errors)
    defaults = model().model_dump(mode="json")
    now = datetime.now(UTC)
    async with write(writers) as writer:
        row = await writer.get(SettingsSection, section)
        reading = read_section(section, row)
        require_match(if_match, etag_of(reading))
        # No row, or one that is no object (RFC 7396 replaces it): the defaults
        # are patched, so the row holds every field (ADR-0039 §2).
        if row is not None and isinstance(row.value, Mapping):
            stored: dict[str, Any] = dict(row.value)
        else:
            stored = defaults
        merged = merge(stored, patch)
        try:
            model.model_validate(merged)
        except ValidationError as exc:
            raise _refused(field_errors(exc)) from None
        if errors := merged_errors(section, patch, merged):
            raise _refused(errors)
        before, after = merge(defaults, stored), merge(defaults, merged)
        # Judged against what the services run on now: a rejected stored
        # value is in use as its default (valid_section), as they read it.
        in_use = valid_section(model, row.value if row is not None else None, None)[0]
        deletions = await _deletions(
            section,
            in_use.model_dump(mode="json"),
            after,
            settings.API_STORAGE_PATH,
            confirm=confirm,
        )
        if deletions and not confirm:
            raise deletions[0].error
        changes = [
            (path, value_at(before, path), value_at(after, path))
            for path in leaves(patch)
            if value_at(before, path) != value_at(after, path)
        ]
        # A section that did not validate is stored as patched even when no
        # value differs from what it showed: it validates now.
        repaired = row is not None and reading.problem is not None
        discarded = row is not None and repaired and not isinstance(row.value, Mapping)
        if row is None:
            if changes:
                row = SettingsSection(section=section, value=after)
                writer.add(row)
        elif changes or repaired:
            # Every field, the defaults included, so the row holds its whole model.
            row.value = after  # a new dict: the JSON column notices assignment
        # The answer is read in this transaction, the revision the trigger
        # set included: nothing after the commit can fail a stored change.
        if row is not None:
            await writer.flush()
            await writer.refresh(row)
        answer = read_section(section, row)
    for deletion in deletions:
        # A deletion the client confirmed, with the disk's use it was judged at.
        audit("settings", section, "confirm", False, deletion.audited(), now)
    if repaired:
        # The whole section: what was stored did not validate, and an object
        # that was none is replaced by the defaults with the patch.
        audit("settings", section, "", "discarded" if discarded else "invalid", "repaired", now)
    for path, old, new in changes:
        audit("settings", section, ".".join(path), old, new, now)
    assert answer.values is not None  # the merged section validated above
    return JSONResponse(answer.values, headers={"ETag": etag_of(answer)})
