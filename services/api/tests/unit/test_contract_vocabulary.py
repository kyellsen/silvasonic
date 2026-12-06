"""Every key of the contracts' objects belongs to the OpenAPI 3.1 vocabulary.

Both contracts are read: the Station API's and the fleet server's.

An unquoted comma in a YAML flow mapping ends the value before it: in
``{type: number, description: Seconds, deleted audio included}`` the
description is cut after ``Seconds`` and ``deleted audio included`` becomes a
key with the value ``null``.  The YAML stays valid, the generated types
mirror it, and validating against the OpenAPI meta-schema does not help: a
JSON Schema may carry keywords it does not know.  So this test walks the
document and refuses any key outside the vocabulary of the object it sits
in; ``x-`` extensions are allowed everywhere.
"""

from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml

API_DIR = Path(__file__).resolve().parents[4] / "docs" / "api"
#: The Station API's contract and the fleet server's, which refers to it.
CONTRACTS = ("openapi.yaml", "fleet-openapi.yaml")

#: JSON Schema 2020-12 (core, applicator, unevaluated, validation, meta-data,
#: format, content) plus the Schema Object's OpenAPI keywords.
SCHEMA_KEYS = frozenset(
    {
        "$schema", "$id", "$ref", "$anchor", "$dynamicRef", "$dynamicAnchor",
        "$vocabulary", "$comment", "$defs",
        "allOf", "anyOf", "oneOf", "not", "if", "then", "else", "dependentSchemas",
        "prefixItems", "items", "contains", "properties", "patternProperties",
        "additionalProperties", "propertyNames", "unevaluatedItems", "unevaluatedProperties",
        "type", "enum", "const", "multipleOf", "maximum", "exclusiveMaximum", "minimum",
        "exclusiveMinimum", "maxLength", "minLength", "pattern", "maxItems", "minItems",
        "uniqueItems", "maxContains", "minContains", "maxProperties", "minProperties",
        "required", "dependentRequired",
        "title", "description", "default", "deprecated", "readOnly", "writeOnly", "examples",
        "format", "contentEncoding", "contentMediaType", "contentSchema",
        "discriminator", "xml", "externalDocs", "example",
    }
)  # fmt: skip
#: Keywords whose value is one schema, a list of schemas, or a map of them.
ONE_SCHEMA = (
    "not", "if", "then", "else", "items", "contains", "additionalProperties",
    "propertyNames", "unevaluatedItems", "unevaluatedProperties", "contentSchema",
)  # fmt: skip
SCHEMA_LISTS = ("allOf", "anyOf", "oneOf", "prefixItems")
SCHEMA_MAPS = ("properties", "patternProperties", "$defs", "dependentSchemas")

REFERENCE_KEYS = frozenset({"$ref", "summary", "description"})
PARAMETER_KEYS = frozenset(
    {
        "name", "in", "description", "required", "deprecated", "allowEmptyValue",
        "style", "explode", "allowReserved", "schema", "example", "examples", "content",
    }
)  # fmt: skip
HEADER_KEYS = PARAMETER_KEYS - {"name", "in"}
PATH_ITEM_KEYS = frozenset(
    {"$ref", "summary", "description", "servers", "parameters"}
    | {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
)
METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
OPERATION_KEYS = frozenset(
    {
        "tags", "summary", "description", "externalDocs", "operationId", "parameters",
        "requestBody", "responses", "callbacks", "deprecated", "security", "servers",
    }
)  # fmt: skip
REQUEST_BODY_KEYS = frozenset({"description", "content", "required"})
RESPONSE_KEYS = frozenset({"description", "headers", "content", "links"})
MEDIA_TYPE_KEYS = frozenset({"schema", "example", "examples", "encoding"})

type Finding = str


@cache
def contract(name: str) -> dict[str, Any]:
    """The contract ``name`` in ``docs/api`` as YAML reads it."""
    return yaml.safe_load((API_DIR / name).read_text(encoding="utf-8"))


def stray(node: dict[str, Any], allowed: frozenset[str], where: str) -> Iterator[Finding]:
    """The keys of ``node`` outside ``allowed`` and the ``x-`` extensions."""
    for key in node:
        if not (isinstance(key, str) and (key in allowed or key.startswith("x-"))):
            yield f"{where}: {key!r} = {node[key]!r}"


def is_reference(node: dict[str, Any]) -> bool:
    """Whether ``node`` is a Reference Object rather than the object itself."""
    return "$ref" in node


def schema(node: Any, where: str) -> Iterator[Finding]:
    """A Schema Object and every schema inside it."""
    if isinstance(node, bool):
        return  # true and false are schemas too
    if not isinstance(node, dict):
        yield f"{where}: not a schema: {node!r}"
        return
    yield from stray(node, SCHEMA_KEYS, where)
    for key in ONE_SCHEMA:
        if key in node:
            yield from schema(node[key], f"{where}/{key}")
    for key in SCHEMA_LISTS:
        for index, item in enumerate(node.get(key) or ()):
            yield from schema(item, f"{where}/{key}/{index}")
    for key in SCHEMA_MAPS:
        for name, item in (node.get(key) or {}).items():
            yield from schema(item, f"{where}/{key}/{name}")


def content(node: dict[str, Any], where: str) -> Iterator[Finding]:
    """A ``content`` map: Media Type Objects by media type."""
    for media_type, item in node.items():
        here = f"{where}/{media_type}"
        yield from stray(item, MEDIA_TYPE_KEYS, here)
        if "schema" in item:
            yield from schema(item["schema"], f"{here}/schema")


def parameter(node: dict[str, Any], where: str, allowed: frozenset[str]) -> Iterator[Finding]:
    """A Parameter or Header Object, or a reference to one."""
    if is_reference(node):
        yield from stray(node, REFERENCE_KEYS, where)
        return
    yield from stray(node, allowed, where)
    if "schema" in node:
        yield from schema(node["schema"], f"{where}/schema")
    if "content" in node:
        yield from content(node["content"], f"{where}/content")


def response(node: dict[str, Any], where: str) -> Iterator[Finding]:
    """A Response Object, or a reference to one."""
    if is_reference(node):
        yield from stray(node, REFERENCE_KEYS, where)
        return
    yield from stray(node, RESPONSE_KEYS, where)
    for name, header in (node.get("headers") or {}).items():
        yield from parameter(header, f"{where}/headers/{name}", HEADER_KEYS)
    if "content" in node:
        yield from content(node["content"], f"{where}/content")


def request_body(node: dict[str, Any], where: str) -> Iterator[Finding]:
    """A Request Body Object, or a reference to one."""
    if is_reference(node):
        yield from stray(node, REFERENCE_KEYS, where)
        return
    yield from stray(node, REQUEST_BODY_KEYS, where)
    if "content" in node:
        yield from content(node["content"], f"{where}/content")


def operation(node: dict[str, Any], where: str) -> Iterator[Finding]:
    """An Operation Object."""
    yield from stray(node, OPERATION_KEYS, where)
    for index, item in enumerate(node.get("parameters") or ()):
        yield from parameter(item, f"{where}/parameters/{index}", PARAMETER_KEYS)
    if "requestBody" in node:
        yield from request_body(node["requestBody"], f"{where}/requestBody")
    for status, item in (node.get("responses") or {}).items():
        yield from response(item, f"{where}/responses/{status}")


def findings(document: dict[str, Any]) -> list[Finding]:
    """Every key of the document that is not in its object's vocabulary."""
    found: list[Finding] = []
    for path, item in (document.get("paths") or {}).items():
        here = f"/paths/{path}"
        found += stray(item, PATH_ITEM_KEYS, here)
        for index, param in enumerate(item.get("parameters") or ()):
            found += parameter(param, f"{here}/parameters/{index}", PARAMETER_KEYS)
        for method in METHODS:
            if method in item:
                found += operation(item[method], f"{here}/{method}")
    components = document.get("components") or {}
    for name, item in (components.get("schemas") or {}).items():
        found += schema(item, f"/components/schemas/{name}")
    for name, item in (components.get("parameters") or {}).items():
        found += parameter(item, f"/components/parameters/{name}", PARAMETER_KEYS)
    for name, item in (components.get("headers") or {}).items():
        found += parameter(item, f"/components/headers/{name}", HEADER_KEYS)
    for name, item in (components.get("responses") or {}).items():
        found += response(item, f"/components/responses/{name}")
    for name, item in (components.get("requestBodies") or {}).items():
        found += request_body(item, f"/components/requestBodies/{name}")
    return found


@pytest.mark.unit
class TestContractVocabulary:
    """Keys the OpenAPI vocabulary does not know are refused."""

    @pytest.mark.parametrize("name", CONTRACTS)
    def test_the_contract_uses_only_known_keys(self, name: str) -> None:
        """No stray key anywhere: a cut description shows up here."""
        assert findings(contract(name)) == []

    @pytest.mark.parametrize(
        ("snippet", "key"),
        [
            # The two cut descriptions this test was written for.
            (
                "{type: number, description: Seconds of the bucket, deleted audio included}",
                "deleted audio included",
            ),
            ("{type: number, description: Lower bound, inclusive}", "inclusive"),
            # And the two in the fleet server's contract (2026-12-06).
            ("{type: object, description: The last report, as received}", "as received"),
        ],
    )
    def test_an_unquoted_comma_is_caught(self, snippet: str, key: str) -> None:
        """A comma inside an unquoted description leaves a key that is refused."""
        document = {
            "paths": {},
            "components": {
                "schemas": {
                    "Band": {"type": "object", "properties": {"x": yaml.safe_load(snippet)}}
                },
                "parameters": {
                    "q": {"name": "q", "in": "query", "schema": yaml.safe_load(snippet)}
                },
            },
        }
        found = findings(document)
        assert any(f"/components/schemas/Band/properties/x: {key!r}" in item for item in found)
        assert any(f"/components/parameters/q/schema: {key!r}" in item for item in found)

    def test_extensions_and_property_names_are_free(self) -> None:
        """``x-`` keys pass, and a property may have any name."""
        document = {
            "paths": {"/a": {"get": {"x-maturity": "core", "responses": {}}}},
            "components": {
                "schemas": {"S": {"properties": {"type": {"type": "string"}}, "x-note": 1}}
            },
        }
        assert findings(document) == []
