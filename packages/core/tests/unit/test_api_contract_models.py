"""The models mirror the contracts field by field (ADR-0032).

``docs/api/openapi.yaml`` and ``docs/api/fleet-openapi.yaml`` are kept by
hand and come first; ``silvasonic.core.schemas.api`` and
``silvasonic.core.schemas.fleet`` mirror them.  For every model named after a
contract schema, every ``*Page`` of one, and every model nested inline in
one, this test compares:

- the field names (the wire names, aliases resolved);
- which fields may be ``null`` on the wire, and for a response, that a field
  the contract requires is never left out;
- the values of every closed set (``Literal`` against ``enum``); a contract
  ``enum`` behind a plain ``str`` must say "open enum";
- the bounds: always for a request body, for a response where the model
  declares any;
- for a request body, which fields are required.

A field whose value is another named contract schema is compared where that
schema is, once; here only the model's name has to match.

Every difference is a finding.  The findings the code holds today are listed
in ``KNOWN``, each with the reason it stands; the test fails on a new one and
on a listed one that is gone, so a fix strikes its entry.
"""

import types
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Annotated, Any, Literal, Union, get_args, get_origin

import annotated_types
import pytest
import yaml
from pydantic import BaseModel
from pydantic.fields import FieldInfo
from silvasonic.core.archive import BudgetPhase
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas import fleet
from silvasonic.core.schemas.alerts import Severity
from silvasonic.core.schemas.analysis import ANALYZER_MODULES
from silvasonic.core.schemas.cloud_sync import CONFIG_SCHEMAS
from silvasonic.core.schemas.settings import SETTINGS_SECTIONS
from silvasonic.core.schemas.species import SPECIES_CATEGORIES

API_DIR = Path(__file__).resolve().parents[4] / "docs" / "api"
STATION_DOC = "openapi.yaml"
FLEET_DOC = "fleet-openapi.yaml"
MODULES = ((v1, STATION_DOC, ""), (fleet, FLEET_DOC, "fleet."))

#: Models with no contract schema of their own and not nested inline in one.
UNMAPPED: dict[str, str] = {
    "fleet.FleetStationHead": "the server's projection of a station row, never sent as such",
}

#: Models written with ``exclude_none``: a ``None`` field is left out, not ``null``.
DUMPED_WITHOUT_NONE: dict[type[BaseModel], str] = {
    v1.Problem: "services/api/src/silvasonic/api/problems.py dumps it with exclude_none",
}

#: Value sets the station keeps outside the response models, by the contract
#: schema (or ``Schema.property``) that lists them.
VOCABULARIES: dict[str, frozenset[str]] = {
    "SpeciesCategory": SPECIES_CATEGORIES,
    "Analyzer": frozenset(ANALYZER_MODULES),
    "Severity": frozenset(get_args(Severity.__value__)),
    # ``station`` is a stored section served by ``/station``, not ``/settings``.
    "SettingsSectionName": frozenset(SETTINGS_SECTIONS) - {"station"},
    "SyncTarget.type": frozenset(CONFIG_SCHEMAS),
    "SyncArchive.phase": frozenset(phase.value for phase in BudgetPhase),
}

#: Today's differences between contract and models, each with why it stands.
KNOWN: dict[str, str] = {
    "Info: fields only in the contract ['trusted_origins']": (
        "optional; the station has no sign-in yet and so no trusted origins to report"
    ),
    "RecordingActivity: fields only in the contract ['level_dbfs', 'since']": (
        "optional; the Recorder reports neither a level nor when its state began"
    ),
    "SettingsSectionName: values only in the contract ['notifications', 'weather'], "
    "only in core []": "planned modules; each brings its section and model with it",
    "MicrophoneProfile: fields only in the model ['schema_version']": (
        "the profile file's format version is served; to be decided in a contract wagon"
    ),
    "Module.activity: null allowed only in the model": (
        "every served module gets an activity, so no null is sent; contract wagon"
    ),
    "SpeciesCategory: values only in the contract [], "
    "only in core ['arachnid', 'fish', 'reptile']": "contract wagon",
    "StationStatus.sync.state: closed set in the model ['disabled', 'failing', 'idle', "
    "'unconfigured', 'uploading', 'waiting_for_window'], none in the contract": "contract wagon",
    "Storage.breakdown: fields only in the contract ['clips_bytes', 'other_bytes']": (
        "contract wagon"
    ),
    "SyncTarget.type: values only in the contract [], only in core ['drive']": "contract wagon",
}


# --- The contracts ------------------------------------------------------------


@cache
def _document(name: str) -> Mapping[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((API_DIR / name).read_text(encoding="utf-8"))
    return loaded


def _resolve(schema: Mapping[str, Any], doc: str) -> tuple[Mapping[str, Any], str]:
    """Follow ``$ref`` (local or into the other file) and one-part ``allOf``."""
    while True:
        if "$ref" in schema:
            target, _, pointer = schema["$ref"].partition("#")
            doc = target or doc
            node: Any = _document(doc)
            for part in pointer.strip("/").split("/"):
                node = node[part]
            schema = node
        elif len(schema.get("allOf", ())) == 1 and "properties" not in schema:
            schema = schema["allOf"][0]
        else:
            return schema, doc


def _ref_name(schema: Mapping[str, Any]) -> str | None:
    ref = schema.get("$ref")
    return ref.rsplit("/", 1)[-1] if isinstance(ref, str) else None


def _named(schema: Mapping[str, Any]) -> str | None:
    """The schema name a value refers to, through a ``null`` alternative or ``allOf``."""
    if (name := _ref_name(schema)) is not None:
        return name
    for key in ("anyOf", "oneOf", "allOf"):
        names = [_ref_name(branch) for branch in schema.get(key, ())]
        refs = [name for name in names if name is not None]
        if len(refs) == 1:
            return refs[0]
    return None


def _object(
    schema: Mapping[str, Any], doc: str
) -> tuple[dict[str, tuple[Mapping[str, Any], str]], set[str]]:
    """Properties (each with the file it lives in) and required names, ``allOf`` merged."""
    schema, doc = _resolve(schema, doc)
    properties: dict[str, tuple[Mapping[str, Any], str]] = {}
    required: set[str] = set(schema.get("required", ()))
    for part in schema.get("allOf", ()):
        part_properties, part_required = _object(part, doc)
        properties.update(part_properties)
        required |= part_required
    for name, prop in schema.get("properties", {}).items():
        properties[name] = (prop, doc)
    return properties, required


def _non_null(schema: Mapping[str, Any], doc: str) -> tuple[Mapping[str, Any], str, bool]:
    """The schema without its ``null`` alternative, and whether it had one."""
    schema, doc = _resolve(schema, doc)
    for key in ("anyOf", "oneOf"):
        if key in schema:
            branches = [_resolve(branch, doc) for branch in schema[key]]
            rest = [(branch, where) for branch, where in branches if branch.get("type") != "null"]
            if len(rest) == 1 and len(rest) < len(branches):
                inner, inner_doc, _ = _non_null(*rest[0])
                return inner, inner_doc, True
    kind = schema.get("type")
    nullable = (isinstance(kind, list) and "null" in kind) or None in schema.get("enum", ())
    return schema, doc, nullable


def _operation_refs(part: str) -> set[str]:
    """Schema names the request bodies (``requestBody``) or answers (``responses``) use."""
    names: set[str] = set()
    for doc in (STATION_DOC, FLEET_DOC):
        for path in _document(doc)["paths"].values():
            for operation in path.values():
                if not isinstance(operation, dict):
                    continue
                containers = (
                    [operation.get("requestBody", {})]
                    if part == "requestBody"
                    else list(operation.get("responses", {}).values())
                )
                for container in containers:
                    for media in container.get("content", {}).values():
                        if (name := _named(media.get("schema", {}))) is not None:
                            names.add(name)
    return names


@cache
def _request_only() -> frozenset[str]:
    """Schemas only a request body carries; one an answer also carries is a response."""
    return frozenset(_operation_refs("requestBody") - _operation_refs("responses"))


# --- The models ---------------------------------------------------------------


def _strip(annotation: Any) -> tuple[Any, bool, list[Any]]:
    """The annotation without ``Annotated`` and ``None``; whether it took ``None``."""
    metadata: list[Any] = []
    nullable = False
    while True:
        origin = get_origin(annotation)
        if origin is Annotated:
            annotation, *extra = get_args(annotation)
            metadata.extend(extra)
        elif origin in (Union, types.UnionType):
            args = [arg for arg in get_args(annotation) if arg is not type(None)]
            nullable = nullable or len(args) < len(get_args(annotation))
            if len(args) != 1:
                return annotation, nullable, metadata
            annotation = args[0]
        else:
            return annotation, nullable, metadata


def _literal(annotation: Any) -> set[Any] | None:
    if get_origin(annotation) is Literal:
        return {value for value in get_args(annotation) if value is not None}
    return None


def _model(annotation: Any) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return None


def _wire_name(name: str, field: FieldInfo) -> str:
    return field.serialization_alias or field.alias or name


_BOUNDS = {
    annotated_types.Ge: ("ge", "minimum"),
    annotated_types.Le: ("le", "maximum"),
    annotated_types.Gt: ("gt", "exclusiveMinimum"),
    annotated_types.Lt: ("lt", "exclusiveMaximum"),
    annotated_types.MinLen: ("min_length", "minLength"),
    annotated_types.MaxLen: ("max_length", "maxLength"),
}


def _integral(bounds: dict[str, Any]) -> dict[str, Any]:
    """Exclusive bounds of an integer as the inclusive ones: ``> 0`` is ``>= 1``."""
    result = dict(bounds)
    if isinstance(value := result.pop("exclusiveMinimum", None), int):
        result["minimum"] = value + 1
    if isinstance(value := result.pop("exclusiveMaximum", None), int):
        result["maximum"] = value - 1
    return result


def _model_bounds(annotation: Any, metadata: list[Any]) -> dict[str, Any]:
    bounds: dict[str, Any] = {}
    for item in metadata:
        for kind, (attribute, keyword) in _BOUNDS.items():
            if isinstance(item, kind):
                bounds[keyword] = getattr(item, attribute)
        pattern = getattr(item, "pattern", None)
        if isinstance(pattern, str):
            bounds["pattern"] = pattern
    return _integral(bounds) if annotation is int else bounds


def _contract_bounds(schema: Mapping[str, Any]) -> dict[str, Any]:
    keywords = [keyword for _, keyword in _BOUNDS.values()] + ["pattern"]
    bounds = {keyword: schema[keyword] for keyword in keywords if keyword in schema}
    return _integral(bounds) if schema.get("type") == "integer" else bounds


# --- The comparison -----------------------------------------------------------


@dataclass(frozen=True)
class _Side:
    """What a comparison has to know about where it is."""

    where: str
    request: bool
    drop_none: bool
    seen: frozenset[type[BaseModel]]

    def at(self, suffix: str) -> _Side:
        return replace(self, where=f"{self.where}{suffix}")


@cache
def _paired() -> frozenset[str]:
    return frozenset(name for name, _, _ in _pairs())


def _compare_value(
    side: _Side, annotation: Any, metadata: list[Any], raw: Mapping[str, Any], doc: str
) -> Iterator[str]:
    """Findings for one value: closed set, bounds, nested object or array items."""
    schema, doc, _ = _non_null(raw, doc)
    literal = _literal(annotation)
    enum = {value for value in schema.get("enum", ()) if value is not None} or None
    if literal is not None and enum is not None and literal != enum:
        yield (
            f"{side.where}: values only in the contract {sorted(enum - literal)}, "
            f"only in the model {sorted(literal - enum)}"
        )
    elif literal is not None and enum is None and len(literal) > 1:
        yield f"{side.where}: closed set in the model {sorted(literal)}, none in the contract"
    elif (
        literal is None
        and enum is not None
        and annotation is str
        and "open enum" not in str(schema.get("description", "")).lower()
    ):
        yield f"{side.where}: closed enum in the contract, plain str in the model"
    model_bounds, contract_bounds = _model_bounds(annotation, metadata), _contract_bounds(schema)
    if (side.request or model_bounds) and model_bounds != contract_bounds:
        yield f"{side.where}: bounds contract {contract_bounds}, model {model_bounds}"
    nested = _model(annotation)
    named = _named(raw)
    if nested is not None and named is not None and named in _paired():
        if nested.__name__ != named:
            yield f"{side.where}: model {nested.__name__} where the contract names {named}"
    elif nested is not None and nested not in side.seen:
        inner = replace(side, seen=side.seen | {nested})
        yield from _compare_model(inner, nested, schema, doc)
    if get_origin(annotation) is list and schema.get("type") == "array" and "items" in schema:
        item, item_nullable, item_metadata = _strip(get_args(annotation)[0])
        _, _, schema_nullable = _non_null(schema["items"], doc)
        if item_nullable != schema_nullable:
            owner = "model" if item_nullable else "contract"
            yield f"{side.where}[]: null allowed only in the {owner}"
        items = schema["items"]
        if "description" not in items and "description" in schema:
            items = {**items, "description": schema["description"]}
        yield from _compare_value(side.at("[]"), item, item_metadata, items, doc)


def _compare_model(
    side: _Side, model: type[BaseModel], schema: Mapping[str, Any], doc: str
) -> Iterator[str]:
    """Findings for one model against one object schema."""
    _COVERED.add(model)
    side = replace(side, drop_none=side.drop_none or model in DUMPED_WITHOUT_NONE)
    properties, required = _object(schema, doc)
    fields = {_wire_name(name, field): field for name, field in model.model_fields.items()}
    if only_contract := sorted(set(properties) - set(fields)):
        yield f"{side.where}: fields only in the contract {only_contract}"
    if only_model := sorted(set(fields) - set(properties)):
        yield f"{side.where}: fields only in the model {only_model}"
    for name in sorted(set(fields) & set(properties)):
        field, here = fields[name], side.at(f".{name}")
        annotation, nullable, metadata = _strip(field.annotation)
        metadata = [*field.metadata, *metadata]
        prop, prop_doc = properties[name]
        _, _, prop_nullable = _non_null(prop, prop_doc)
        dropped = side.drop_none or field.exclude_if is not None
        if side.request:
            if field.is_required() != (name in required):
                owner = "model" if field.is_required() else "contract"
                yield f"{here.where}: required only in the {owner}"
        else:
            if name in required and dropped and nullable:
                yield f"{here.where}: required in the contract, left out while None"
            if nullable and not dropped and not prop_nullable:
                yield f"{here.where}: null allowed only in the model"
        if prop_nullable and not nullable:
            yield f"{here.where}: null allowed only in the contract"
        yield from _compare_value(here, annotation, metadata, prop, prop_doc)


_COVERED: set[type[BaseModel]] = set()


def _page_of(model: type[BaseModel]) -> type[BaseModel]:
    """``Page[model]``, built at run time."""
    page: Any = v1.Page
    built: type[BaseModel] = page[model]
    return built


def _pairs() -> Iterator[tuple[str, type[BaseModel], str]]:
    """``(name, model, document)``: every model named after a schema, and every Page."""
    for module, doc, _ in MODULES:
        schemas = _document(doc)["components"]["schemas"]
        for name, value in vars(module).items():
            model = _model(value)
            if model is not None and model.__module__ == module.__name__ and name in schemas:
                yield name, model, doc
        for name, schema in schemas.items():
            target = _ref_name(schema.get("properties", {}).get("items", {}).get("items", {}))
            model = _model(getattr(module, target, None)) if target else None
            if name.endswith("Page") and model is not None:
                yield name, _page_of(model), doc


def _findings() -> list[str]:
    _COVERED.clear()
    found: list[str] = []
    prefixes = {doc: prefix for _, doc, prefix in MODULES}
    for name, model, doc in _pairs():
        side = _Side(
            where=f"{prefixes[doc]}{name}",
            request=name in _request_only(),
            drop_none=False,
            seen=frozenset({model}),
        )
        found.extend(_compare_model(side, model, {"$ref": f"#/components/schemas/{name}"}, doc))
    for module, _, prefix in MODULES:
        for name, value in vars(module).items():
            model = _model(value)
            if model is None or model.__module__ != module.__name__ or model is v1.Page:
                continue
            if model not in _COVERED and f"{prefix}{name}" not in UNMAPPED:
                found.append(f"{prefix}{name}: no contract schema and not nested in one")
    found.extend(_vocabulary_findings())
    return sorted(set(found))


def _vocabulary_findings() -> Iterator[str]:
    schemas = _document(STATION_DOC)["components"]["schemas"]
    for where, values in VOCABULARIES.items():
        name, _, prop = where.partition(".")
        schema, _ = _resolve(schemas[name], STATION_DOC)
        if prop:
            schema, _, _ = _non_null(schema["properties"][prop], STATION_DOC)
        enum = {value for value in schema["enum"] if value is not None}
        if enum != values:
            yield (
                f"{where}: values only in the contract {sorted(enum - values)}, "
                f"only in core {sorted(values - enum)}"
            )


@pytest.mark.unit
class TestContractModels:
    """Contract and models agree, apart from the listed exceptions."""

    def test_no_new_difference(self) -> None:
        """A difference not in ``KNOWN`` fails until one side follows the other."""
        new = [finding for finding in _findings() if finding not in KNOWN]
        assert new == [], "\n".join(new)

    def test_no_stale_exception(self) -> None:
        """An exception that no longer occurs is struck from ``KNOWN``."""
        stale = sorted(set(KNOWN) - set(_findings()))
        assert stale == [], "\n".join(stale)

    def test_the_comparison_sees_the_models(self) -> None:
        """The pairing finds the station's and the fleet's models, Pages included."""
        names = {name for name, _, _ in _pairs()}
        assert {"Station", "StationUpdate", "Storage", "Alert", "RecordingPage"} <= names
        assert {"StationReport", "FleetAlert", "FleetStationPage"} <= names
        assert "StationUpdate" in _request_only()
        assert "MicrophoneProfile" not in _request_only()
