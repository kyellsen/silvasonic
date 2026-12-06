"""A merge patch of one settings section, judged against the section's model.

``PATCH /settings/{section}`` (``routes/settings.py``) takes a JSON object
and changes only the fields it names.  The model the services read the
section with (``SETTINGS_SECTIONS``) is the only schema: nothing here lists
a field, except :data:`READ_ONLY`, which the contract marks ``readOnly``.

Judging runs in two steps, so the answer names the field at fault:

1.  **The patch alone** (:func:`patch_errors`).  Every key must be a field
    of the model at its level, neither read-only nor station-only (the
    upload target is ``/sync/target``).  Every value is validated strictly,
    as JSON, against its field: no string or boolean read as a number, no
    number as a boolean, no ``null`` where the field is not nullable.  An
    object for a field whose type is a model is judged field by field.
2.  **The merged section** (:func:`merge`, then the model, by the caller).
    The patch is merged into the stored section, objects key by key; a
    ``null`` stores ``null``, it removes nothing, since every row holds
    every field of its model (ADR-0039 §2).  Then the whole section must
    validate: a rule across fields, such as the storage thresholds rising
    strictly, or a window without its end, is refused here.
"""

import json
import types
from collections.abc import Iterator, Mapping
from typing import Any, Union, get_args, get_origin

from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo
from silvasonic.api.problems import field_error_code
from silvasonic.core.schemas.api import ProblemFieldError
from silvasonic.core.schemas.settings import station_only_fields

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
    path: tuple[str | int, ...] = (),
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
        elif key in refused:
            errors.append(
                ProblemFieldError(
                    pointer=pointer(where),
                    code="not_allowed",
                    detail="This field is not set through this section.",
                )
            )
        elif isinstance(value, Mapping) and (nested := _model_of(field)) is not None:
            errors.extend(patch_errors(nested, value, path=where))
        else:
            errors.extend(_strict_errors(field, value, where))
    return errors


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
