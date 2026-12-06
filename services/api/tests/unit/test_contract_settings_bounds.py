"""The contract's settings schemas say what the core settings models accept.

The core model is the source (ADR-0039): the station validates a stored
section with it, and the app builds its forms from the contract.  So a value
at a bound, or one step past it, must be accepted or refused by both alike,
and both name the same fields, defaults and choices.

A bound is the field's own: a rule across fields (the storage thresholds
rise) is in the schema's description, not in a property, so a value the
model refuses only for such a rule counts as accepted.  A field that refers
to another schema (``$ref``) is checked for its presence only; the schema it
refers to has an entry of its own.  A field marked ``STATION_ONLY`` is left
out: ``GET /settings`` never serves it, so the contract does not name it, and
every other field the model has is one the API serves.
"""

import math
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ValidationError
from silvasonic.core.schemas.bats import BatsSettings
from silvasonic.core.schemas.settings import (
    ArchiveSettings,
    BirdnetSettings,
    RecordingSettings,
    StorageSettings,
    SyncSettings,
    station_only_fields,
)

CONTRACT = Path(__file__).resolve().parents[4] / "docs" / "api" / "openapi.yaml"

#: Contract schema name per core model.
SECTIONS: dict[str, type[BaseModel]] = {
    "BirdnetSettings": BirdnetSettings,
    "BatsSettings": BatsSettings,
    "StorageSettings": StorageSettings,
    "RecordingSettings": RecordingSettings,
    "ArchiveSettings": ArchiveSettings,
    "SyncSettings": SyncSettings,
}

BOUNDS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum")


@cache
def contract_schemas() -> dict[str, Any]:
    """The contract's component schemas."""
    return yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))["components"]["schemas"]


def contract_properties(name: str) -> dict[str, Any]:
    """The property schemas of one contract schema."""
    return contract_schemas()[name]["properties"]


def model_properties(model: type[BaseModel]) -> dict[str, Any]:
    """The property schemas of one core model, nullable ones written as the contract does."""
    hidden = station_only_fields(model)
    return {
        field: nullable(schema)
        for field, schema in model.model_json_schema()["properties"].items()
        if field not in hidden
    }


def nullable(schema: dict[str, Any]) -> dict[str, Any]:
    """Pydantic's ``anyOf: [{type: X, ...}, {type: null}]`` as ``type: [X, 'null']``."""
    branches = schema.get("anyOf")
    if not branches or {"type": "null"} not in branches or len(branches) != 2:
        return schema
    (value,) = [branch for branch in branches if branch != {"type": "null"}]
    if "type" not in value:  # a reference: checked for presence only
        return schema
    rest = {key: item for key, item in schema.items() if key != "anyOf"}
    return rest | value | {"type": [value["type"], "null"]}


def refers(schema: dict[str, Any]) -> bool:
    """Whether the property is (or may be) another schema, by ``$ref``."""
    return "$ref" in str(schema)


def beyond(bound: str, value: float, integer: bool) -> float:
    """The next value past ``bound``, on the side the bound shuts out."""
    upward = bound in ("maximum", "exclusiveMaximum")
    if integer:
        return value + 1 if upward else value - 1
    return math.nextafter(value, math.inf if upward else -math.inf)


def model_accepts(model: type[BaseModel], field: str, value: object) -> bool:
    """Whether the model takes ``value`` for ``field``, the other fields at their defaults.

    Only an error located at the field counts: a rule across fields has no
    location, and the contract states it in the schema's description.
    """
    try:
        model.model_validate({field: value})
    except ValidationError as exc:
        return not any(error["loc"][:1] == (field,) for error in exc.errors())
    return True


def bound_cases() -> list[Any]:
    """One case per field and bound named by the contract or the model."""
    cases = []
    for name, model in SECTIONS.items():
        ours, theirs = contract_properties(name), model_properties(model)
        for field in sorted(ours.keys() & theirs.keys()):
            for bound in BOUNDS:
                for side in (ours[field], theirs[field]):
                    if bound in side:
                        case = (name, field, bound, side[bound])
                        cases.append(
                            pytest.param(*case, id=f"{name}.{field}.{bound}={side[bound]}")
                        )
    return cases


@pytest.mark.unit
@pytest.mark.parametrize("name", list(SECTIONS))
class TestFields:
    """Same fields, defaults and choices."""

    def test_same_fields(self, name: str) -> None:
        """The contract names every field the API serves, and no other."""
        assert set(contract_properties(name)) == set(model_properties(SECTIONS[name]))

    def test_same_defaults(self, name: str) -> None:
        """A field left out of the stored section reads as the contract's default."""
        ours = {f: s for f, s in contract_properties(name).items() if not refers(s)}
        defaults = {field: schema.get("default") for field, schema in ours.items()}
        assert defaults == SECTIONS[name]().model_dump(include=set(ours))

    def test_same_choices_and_types(self, name: str) -> None:
        """Enums and JSON types agree."""
        theirs = model_properties(SECTIONS[name])
        for field, schema in contract_properties(name).items():
            if refers(schema):
                continue
            assert schema.get("enum") == theirs.get(field, {}).get("enum"), field
            assert schema.get("type") == theirs.get(field, {}).get("type"), field


@pytest.mark.unit
@pytest.mark.parametrize(("name", "field", "bound", "value"), bound_cases())
def test_values_at_a_bound(name: str, field: str, bound: str, value: float) -> None:
    """A value at the bound and one past it: the contract decides as the model does."""
    model, schema = SECTIONS[name], contract_properties(name)[field]
    validator = Draft202012Validator(schema)
    integer = "integer" in (
        schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    )
    for stored in (value, beyond(bound, value, integer)):
        assert validator.is_valid(stored) == model_accepts(model, field, stored), stored
