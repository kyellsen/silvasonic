"""A merge patch of one settings section, judged against the section's model.

``PATCH /settings/{section}`` (``routes/settings.py``) takes a JSON object
and changes only the fields it names.  The model the services read the
section with (``SETTINGS_SECTIONS``) is the only schema: nothing here lists
a field, except :data:`READ_ONLY`, which the contract marks ``readOnly``, and
:data:`HELD`, which the contract leaves out of the patch for now.

Judging runs in two steps, so the answer names the field at fault:

1.  **The patch alone** (:func:`patch_errors`, :func:`operator_errors`).
    Every key must be a field of the model at its level, neither read-only,
    held nor station-only (the upload target is ``/sync/target``).  Every
    value is validated strictly, as JSON, against its field: no string or
    boolean read as a number, no number as a boolean, no ``null`` where the
    field is not nullable.  An object for a field whose type is a model is
    judged field by field.  A value an operator sets keeps the API's own
    bounds where the stored model is wider (the storage thresholds and the
    detection horizon, from core).
2.  **The merged section** (:func:`merge`, then the model and
    :func:`merged_errors`, by the caller).  The patch is merged into the
    stored section, objects key by key; a ``null`` stores ``null``, it
    removes nothing, since every row holds every field of its model
    (ADR-0039 §2).  Then the whole section must validate: a rule across
    fields, such as a window without its end, is refused here.

What a valid change would delete at once is the caller's last check
(:func:`lowered_thresholds`, :func:`horizon_lowered`): it asks for
``confirm``.
"""

import json
import types
from collections.abc import Iterator, Mapping
from typing import Any, Union, get_args, get_origin

from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo
from silvasonic.apikit.problems import field_error_code
from silvasonic.core.schemas.api import ProblemFieldError
from silvasonic.core.schemas.settings import (
    API_DETECTION_MIN_AGE_DAYS,
    API_STORAGE_THRESHOLD_BOUNDS,
    station_only_fields,
)

#: Fields the contract marks ``readOnly``: operational tuning no operator sets.
READ_ONLY: Mapping[str, frozenset[str]] = {
    "storage": frozenset(
        {
            "cleanup_interval_s",
            "cleanup_batch_files",
            "index_interval_s",
            "detection_cleanup_batch_rows",
            "wal_checkpoint_interval_s",
        }
    ),
    "sync": frozenset({"poll_interval_s"}),
}

#: Operator fields no patch sets yet, by their path in the section.
#: ``sync.archive.release_silent`` keeps raw ultrasonic files the bat worker
#: judged silent out of the archive; until its activity trigger has a guard
#: against dense calling, a listed microphone could lose files that held
#: calls (``services/processor/README.md``, hold (f)).
HELD: Mapping[str, frozenset[tuple[str, ...]]] = {
    "sync": frozenset({("archive", "release_silent")}),
}

#: The storage thresholds, in the order of the Janitor's modes.
THRESHOLDS = ("warning_percent", "critical_percent", "emergency_percent")

#: Error types whose message a validator writes itself and may quote a
#: stored value in; such an entry gets this detail instead.
_VALIDATOR_MESSAGES = frozenset({"value_error", "assertion_error"})
_RULE_DETAIL = "The section as patched breaks a rule of its fields; see the contract."


def pointer(path: tuple[str | int, ...]) -> str:
    """A JSON Pointer into the section (RFC 6901); ``""`` is the section itself."""
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in path)


def _model_of(field: FieldInfo) -> type[BaseModel] | None:
    """The model a field holds, also when it may be ``None``; else ``None``."""
    annotation = field.annotation
    candidates = (
        get_args(annotation)
        if get_origin(annotation) in (Union, types.UnionType)
        else (annotation,)
    )
    models = [c for c in candidates if isinstance(c, type) and issubclass(c, BaseModel)]
    return models[0] if len(models) == 1 else None


def _strict_errors(
    field: FieldInfo, value: Any, path: tuple[str | int, ...]
) -> list[ProblemFieldError]:
    """The value against its field alone, strictly and as JSON."""
    try:
        text = json.dumps(value, allow_nan=False)
    except ValueError:  # NaN or Infinity, which the request's JSON reader lets through
        return [ProblemFieldError(pointer=pointer(path), code="invalid_type", detail=None)]
    adapter: TypeAdapter[Any] = TypeAdapter(field.rebuild_annotation())
    try:
        adapter.validate_json(text, strict=True)
    except ValidationError as exc:
        return field_errors(exc, path)
    return []


def field_errors(
    exc: ValidationError, prefix: tuple[str | int, ...] = ()
) -> list[ProblemFieldError]:
    """One entry per error, located under ``prefix``; no validator's own words."""
    return [
        ProblemFieldError(
            pointer=pointer((*prefix, *error["loc"])),
            code=field_error_code(error["type"]),
            detail=_RULE_DETAIL if error["type"] in _VALIDATOR_MESSAGES else error["msg"],
        )
        for error in exc.errors(include_input=False, include_url=False, include_context=False)
    ]


def patch_errors(
    model: type[BaseModel],
    patch: Mapping[str, Any],
    *,
    read_only: frozenset[str] = frozenset(),
    held: frozenset[tuple[str, ...]] = frozenset(),
    path: tuple[str, ...] = (),
) -> list[ProblemFieldError]:
    """What is wrong with ``patch`` on its own, at every level of ``model``."""
    errors: list[ProblemFieldError] = []
    fields = model.model_fields
    refused = read_only | station_only_fields(model)
    for key, value in patch.items():
        where = (*path, key)
        field = fields.get(key)
        if field is None:
            errors.append(
                ProblemFieldError(pointer=pointer(where), code="invalid", detail="Unknown field.")
            )
        elif where in held:
            errors.append(
                ProblemFieldError(
                    pointer=pointer(where),
                    code="not_allowed",
                    detail="This field is not writable yet; see the contract.",
                )
            )
        elif key in refused:
            errors.append(
                ProblemFieldError(
                    pointer=pointer(where),
                    code="not_allowed",
                    detail="This field is not set through this section.",
                )
            )
        elif isinstance(value, Mapping) and (nested := _model_of(field)) is not None:
            errors.extend(patch_errors(nested, value, held=held, path=where))
        else:
            errors.extend(_strict_errors(field, value, where))
    return errors


def _out_of_range(field: str, detail: str) -> ProblemFieldError:
    return ProblemFieldError(pointer=pointer((field,)), code="out_of_range", detail=detail)


def operator_errors(section: str, patch: Mapping[str, Any]) -> list[ProblemFieldError]:
    """The API's own bounds on values an operator sets, where the model is wider.

    Run on a patch :func:`patch_errors` passed, so every value has its type.
    """
    if section != "storage":
        return []
    errors: list[ProblemFieldError] = []
    for field in THRESHOLDS:
        if field in patch:
            low, high = API_STORAGE_THRESHOLD_BOUNDS[field]
            if not low <= patch[field] <= high:
                errors.append(_out_of_range(field, f"Set through the API: {low:g} to {high:g}."))
    days = patch.get("detection_max_age_days")
    if days is not None and 0 < days < API_DETECTION_MIN_AGE_DAYS:
        errors.append(
            _out_of_range(
                "detection_max_age_days",
                f"Set through the API: 0 or null (keep every detection), "
                f"or at least {API_DETECTION_MIN_AGE_DAYS} days.",
            )
        )
    return errors


def merged_errors(
    section: str, patch: Mapping[str, Any], merged: Mapping[str, Any]
) -> list[ProblemFieldError]:
    """Rules the API keeps on what a patch sets in the merged section, beyond the model's."""
    window = merged.get("window") if section == "sync" and "window" in patch else None
    if isinstance(window, Mapping) and window.get("start") == window.get("end"):
        return [
            ProblemFieldError(
                pointer="/window",
                code="invalid",
                detail="A window whose start is its end is empty: nothing would be uploaded.",
            )
        ]
    return []


def lowered_thresholds(
    before: Mapping[str, Any], after: Mapping[str, Any], used_percent: float
) -> list[str]:
    """The thresholds lowered to or below the disk's use.

    The Janitor deletes down to the threshold, not only from it: Defensive
    and Panic delete batch after batch until the disk is below the new
    value, Housekeeping one batch a cycle.  So a lowered threshold the disk
    already stood above deletes too, down to the new value.
    """
    return [
        field
        for field in THRESHOLDS
        if after[field] < before[field] and after[field] <= used_percent
    ]


def _horizon(days: int | None) -> float:
    """Days a detection is kept; ``0`` and ``None`` keep it for ever."""
    return float("inf") if not days else float(days)


def horizon_lowered(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """Whether detections are now kept for a shorter time than before."""
    old = _horizon(before.get("detection_max_age_days"))
    return _horizon(after.get("detection_max_age_days")) < old


def merge(stored: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """``patch`` merged into ``stored``: objects key by key, every other value replaced."""
    merged = dict(stored)
    for key, value in patch.items():
        current = merged.get(key)
        if isinstance(value, Mapping) and isinstance(current, Mapping):
            merged[key] = merge(current, value)
        else:
            merged[key] = value
    return merged


def leaves(patch: Mapping[str, Any], path: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
    """The paths of the values a patch sets; an object is followed into its keys."""
    for key, value in patch.items():
        if isinstance(value, Mapping) and value:
            yield from leaves(value, (*path, key))
        else:
            yield (*path, key)


def value_at(document: Mapping[str, Any], path: tuple[str, ...]) -> Any:
    """The value at ``path``, ``None`` where the document has none."""
    current: Any = document
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current
