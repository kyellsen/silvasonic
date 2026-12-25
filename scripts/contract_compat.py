"""Backward-compatibility checker for JSON Schema contracts and OpenAPI specs (R3, ADR-0032).

Compares every contract in ``contracts/<name>/schema.json`` against the previous
release's baseline ``contracts/<name>/schema.prev.json`` and compares both
OpenAPI 3.1 documents (``docs/api/openapi.yaml`` and
``docs/api/fleet-openapi.yaml``) against their ``*.prev.yaml`` baselines.

Within the same major version, a contract change is breaking when:
- a declared property disappears,
- a property becomes required (existing optional or newly added required),
- a type, nullability, ``additionalProperties``, ``propertyNames``, or numeric /
  length / pattern / format constraint narrows, or
- an allowed ``enum`` / ``const`` value disappears.

OpenAPI rules follow ADR-0032:
- Before ``v1.0.0``, ``POST /reports`` in ``fleet-openapi.yaml`` fails strictly
  while other OpenAPI breaking changes are reported as advisory.
- From ``v1.0.0`` onward, breaking changes in either OpenAPI document fail unless
  the operation was marked ``deprecated: true`` in the previous release or the
  API opens a new major version (e.g. ``/api/v2``).

Usage:
    uv run python scripts/contract_compat.py --check
    uv run python scripts/contract_compat.py --refresh-baseline
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: HTTP methods inspected in OpenAPI path items.
HTTP_METHODS: tuple[str, ...] = ("get", "post", "put", "patch", "delete", "head", "options")

#: Operations that enforce strict compatibility even before v1.0.0 (ADR-0032).
FLEET_STRICT_OPERATIONS: frozenset[tuple[str, str]] = frozenset({("POST", "/reports")})

#: Named, version-pinned exceptions for one-time typing of previously untyped
#: ``dict[str, Any]`` objects whose ``v0.9.6`` runtime writers already emitted
#: conforming shapes (R1, R2, M2).  Keyed by ``(contract_name, prev_version,
#: location)`` so every entry automatically expires once ``schema.prev.json``
#: is refreshed beyond ``1.0.0``.
ACCEPTED_CONTRACT_NARROWINGS: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("service-status", "1.0.0", "properties.health.properties.status"),
        ("service-status", "1.0.0", "properties.health.properties.live"),
        ("service-status", "1.0.0", "properties.health.properties.components"),
        ("service-status", "1.0.0", "properties.meta.properties.analysis"),
    }
)

#: All primitive JSON Schema types.
ALL_JSON_TYPES: frozenset[str] = frozenset(
    {"null", "boolean", "integer", "number", "string", "array", "object"}
)

_SERVER_MAJOR_RE = re.compile(r"/v(\d+)(?:/|$)")
_LEADING_INT_RE = re.compile(r"^v?(\d+)")

SchemaDirection = Literal["contract", "request", "response"]


@dataclass(frozen=True)
class BreakingChange:
    """One detected backward-incompatible change between a baseline and current schema."""

    location: str
    kind: str
    detail: str
    advisory: bool = False


@dataclass(frozen=True)
class OpenApiCompatResult:
    """Result of comparing an OpenAPI document against its previous-release baseline."""

    blocking: list[BreakingChange]
    advisory: list[BreakingChange]


class _RefResolver:
    """Lightweight JSON Pointer and sibling-document ``$ref`` resolver."""

    def __init__(
        self,
        doc: dict[str, Any],
        *,
        doc_name: str = "<root>",
        external_docs: Mapping[str, dict[str, Any]] | None = None,
    ) -> None:
        self.doc = doc
        self.doc_name = doc_name
        self.external_docs: Mapping[str, dict[str, Any]] = external_docs or {}

    def resolve_ref(self, ref: str) -> tuple[dict[str, Any], _RefResolver, str]:
        """Resolve a local or external ``$ref`` string to ``(target, resolver, canonical_key)``."""
        if ref.startswith("#"):
            target_doc = self.doc
            target_name = self.doc_name
            pointer = ref[1:]
            next_resolver = self
        else:
            file_part, _, pointer = ref.partition("#")
            if file_part not in self.external_docs:
                msg = f"Cannot resolve external $ref {ref!r} (known: {sorted(self.external_docs)})"
                raise KeyError(msg)
            target_doc = self.external_docs[file_part]
            target_name = file_part
            next_resolver = _RefResolver(
                target_doc,
                doc_name=file_part,
                external_docs=self.external_docs,
            )

        node: Any = target_doc
        if pointer:
            if not pointer.startswith("/"):
                msg = f"Unsupported JSON pointer {ref!r}"
                raise KeyError(msg)
            for raw_token in pointer[1:].split("/"):
                token = raw_token.replace("~1", "/").replace("~0", "~")
                if not isinstance(node, dict) or token not in node:
                    msg = f"Unresolved JSON pointer {ref!r} at token {token!r}"
                    raise KeyError(msg)
                node = node[token]
        if not isinstance(node, dict):
            msg = f"Resolved $ref {ref!r} is not an object schema"
            raise TypeError(msg)
        return node, next_resolver, f"{target_name}#{pointer}"

    def deref(self, schema: dict[str, Any]) -> tuple[dict[str, Any], _RefResolver, str | None]:
        """Follow ``$ref`` chains, overlaying Draft 2020-12 sibling keywords if present."""
        current = schema
        resolver = self
        last_key: str | None = None
        seen: set[str] = set()
        while "$ref" in current and isinstance(current["$ref"], str):
            ref = current["$ref"]
            target, next_resolver, key = resolver.resolve_ref(ref)
            if key in seen:
                break
            seen.add(key)
            siblings = {k: v for k, v in current.items() if k != "$ref"}
            current = {**target, **siblings} if siblings else target
            resolver = next_resolver
            last_key = key
        return current, resolver, last_key


def _parse_major_version(version_str: str) -> int:
    match = _LEADING_INT_RE.match(version_str.strip())
    if match is None:
        msg = f"Cannot parse major version from {version_str!r}"
        raise ValueError(msg)
    return int(match.group(1))


def _is_v1_or_higher(release_version: str) -> bool:
    return _parse_major_version(release_version) >= 1


def _contract_major(schema: dict[str, Any]) -> int:
    version = schema.get("x-contract-version")
    if isinstance(version, str):
        return _parse_major_version(version)
    schema_id = schema.get("$id")
    if isinstance(schema_id, str):
        match = _SERVER_MAJOR_RE.search(schema_id)
        if match is not None:
            return int(match.group(1))
    return 1


def _openapi_major(doc: dict[str, Any]) -> int:
    servers = doc.get("servers")
    if isinstance(servers, list):
        for entry in servers:
            if isinstance(entry, dict) and isinstance(entry.get("url"), str):
                match = _SERVER_MAJOR_RE.search(entry["url"])
                if match is not None:
                    return int(match.group(1))
    info = doc.get("info")
    if isinstance(info, dict) and isinstance(info.get("version"), str):
        return _parse_major_version(info["version"])
    return 1


def _rebase_internal_refs(node: Any, doc_name: str) -> Any:
    """Prefix relative ``#/...`` ``$ref`` pointers with ``doc_name`` when merging across files."""
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str) and value.startswith("#"):
                out[key] = f"{doc_name}{value}"
            else:
                out[key] = _rebase_internal_refs(value, doc_name)
        return out
    if isinstance(node, list):
        return [_rebase_internal_refs(item, doc_name) for item in node]
    return node


def _flatten_all_of(
    schema: dict[str, Any], resolver: _RefResolver
) -> tuple[dict[str, Any], _RefResolver]:
    """Merge ``allOf`` subschemas into a single combined schema dictionary."""
    if "allOf" not in schema or not isinstance(schema["allOf"], list):
        return schema, resolver

    merged: dict[str, Any] = {k: v for k, v in schema.items() if k != "allOf"}
    merged_props: dict[str, Any] = dict(merged.get("properties", {}))
    merged_required: set[str] = set(merged.get("required", ()))

    for sub in schema["allOf"]:
        if not isinstance(sub, dict):
            continue
        sub_resolved, sub_resolver, _ = resolver.deref(sub)
        sub_flat, sub_resolver = _flatten_all_of(sub_resolved, sub_resolver)
        if sub_resolver.doc_name != resolver.doc_name:
            sub_flat = _rebase_internal_refs(sub_flat, sub_resolver.doc_name)
        if "properties" in sub_flat and isinstance(sub_flat["properties"], dict):
            merged_props.update(sub_flat["properties"])
        if "required" in sub_flat and isinstance(sub_flat["required"], list):
            merged_required.update(sub_flat["required"])
        for key, value in sub_flat.items():
            if key in ("properties", "required"):
                continue
            merged.setdefault(key, value)

    if merged_props:
        merged["properties"] = merged_props
    if merged_required:
        merged["required"] = sorted(merged_required)
    return merged, resolver


def _expand_branches(
    schema: dict[str, Any], resolver: _RefResolver
) -> list[tuple[dict[str, Any], _RefResolver, str | None]]:
    """Expand ``anyOf``/``oneOf`` and multi-type ``type: [...]`` into atomic branches."""
    resolved, res, ref_key = resolver.deref(schema)
    flat, res = _flatten_all_of(resolved, res)

    for combinator in ("anyOf", "oneOf"):
        if combinator in flat and isinstance(flat[combinator], list):
            branches: list[tuple[dict[str, Any], _RefResolver, str | None]] = []
            for item in flat[combinator]:
                if isinstance(item, dict):
                    branches.extend(_expand_branches(item, res))
            if branches:
                return branches

    raw_type = flat.get("type")
    if isinstance(raw_type, list):
        branches = []
        for item_type in raw_type:
            if not isinstance(item_type, str):
                continue
            if item_type == "null":
                branches.append(({"type": "null"}, res, ref_key))
            else:
                branch = dict(flat)
                branch["type"] = item_type
                branches.append((branch, res, ref_key))
        if branches:
            return branches

    return [(flat, res, ref_key)]


def _json_value_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _allowed_types(schema: dict[str, Any]) -> frozenset[str]:
    raw_type = schema.get("type")
    if isinstance(raw_type, str):
        return frozenset({raw_type})
    if isinstance(raw_type, list):
        return frozenset(t for t in raw_type if isinstance(t, str))
    if "const" in schema:
        return frozenset({_json_value_type(schema["const"])})
    if "enum" in schema and isinstance(schema["enum"], list) and schema["enum"]:
        return frozenset(_json_value_type(v) for v in schema["enum"])
    if "properties" in schema or "required" in schema or "propertyNames" in schema:
        return frozenset({"object"})
    if "items" in schema or "prefixItems" in schema:
        return frozenset({"array"})
    return ALL_JSON_TYPES


def _types_accepted(prev_types: frozenset[str], curr_types: frozenset[str]) -> bool:
    for item in prev_types:
        if item in curr_types:
            continue
        if item == "integer" and "number" in curr_types:
            continue
        return False
    return True


def _allowed_enum_values(schema: dict[str, Any]) -> list[Any] | None:
    if "const" in schema:
        return [schema["const"]]
    if "enum" in schema and isinstance(schema["enum"], list):
        return list(schema["enum"])
    return None


def _is_null_branch(schema: dict[str, Any]) -> bool:
    return _allowed_types(schema) == frozenset({"null"})


def _check_numeric_and_length_bounds(
    prev: dict[str, Any],
    curr: dict[str, Any],
    location: str,
) -> list[BreakingChange]:
    findings: list[BreakingChange] = []

    # Lower bounds (tightening = adding a bound or increasing it).
    for key in ("minimum", "exclusiveMinimum", "minLength", "minItems", "minProperties"):
        p_val = prev.get(key)
        c_val = curr.get(key)
        if c_val is None:
            continue
        if p_val is None:
            if key in ("minLength", "minItems", "minProperties") and c_val == 0:
                continue
            findings.append(
                BreakingChange(
                    location=location,
                    kind="constraint_narrowed",
                    detail=f"added lower bound {key}={c_val}",
                )
            )
        elif c_val > p_val:
            findings.append(
                BreakingChange(
                    location=location,
                    kind="constraint_narrowed",
                    detail=f"{key} tightened from {p_val} to {c_val}",
                )
            )

    # Upper bounds (tightening = adding a bound or decreasing it).
    for key in ("maximum", "exclusiveMaximum", "maxLength", "maxItems", "maxProperties"):
        p_val = prev.get(key)
        c_val = curr.get(key)
        if c_val is None:
            continue
        if p_val is None:
            findings.append(
                BreakingChange(
                    location=location,
                    kind="constraint_narrowed",
                    detail=f"added upper bound {key}={c_val}",
                )
            )
        elif c_val < p_val:
            findings.append(
                BreakingChange(
                    location=location,
                    kind="constraint_narrowed",
                    detail=f"{key} tightened from {p_val} to {c_val}",
                )
            )

    if curr.get("uniqueItems") is True and prev.get("uniqueItems") is not True:
        findings.append(
            BreakingChange(
                location=location,
                kind="constraint_narrowed",
                detail="uniqueItems tightened to true",
            )
        )

    for key in ("pattern", "format"):
        p_val = prev.get(key)
        c_val = curr.get(key)
        if c_val is not None and c_val != p_val:
            findings.append(
                BreakingChange(
                    location=location,
                    kind="constraint_narrowed",
                    detail=f"{key} changed from {p_val!r} to {c_val!r}",
                )
            )

    p_mult = prev.get("multipleOf")
    c_mult = curr.get("multipleOf")
    if isinstance(c_mult, (int, float)) and not isinstance(c_mult, bool) and c_mult > 0:
        if not isinstance(p_mult, (int, float)) or isinstance(p_mult, bool) or p_mult <= 0:
            findings.append(
                BreakingChange(
                    location=location,
                    kind="constraint_narrowed",
                    detail=f"added multipleOf={c_mult}",
                )
            )
        else:
            ratio = p_mult / c_mult
            if abs(ratio - round(ratio)) > 1e-9:
                findings.append(
                    BreakingChange(
                        location=location,
                        kind="constraint_narrowed",
                        detail=f"multipleOf changed from {p_mult} to {c_mult}",
                    )
                )

    return findings


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _compare_single(
    prev: dict[str, Any],
    prev_res: _RefResolver,
    curr: dict[str, Any],
    curr_res: _RefResolver,
    location: str,
    direction: SchemaDirection,
    visited: frozenset[tuple[str, str]],
) -> list[BreakingChange]:
    findings: list[BreakingChange] = []

    prev_types = _allowed_types(prev)
    curr_types = _allowed_types(curr)
    if not _types_accepted(prev_types, curr_types):
        findings.append(
            BreakingChange(
                location=location,
                kind="type_narrowed",
                detail=f"type changed from {sorted(prev_types)} to {sorted(curr_types)}",
            )
        )
        return findings

    prev_enum = _allowed_enum_values(prev)
    curr_enum = _allowed_enum_values(curr)
    if prev_enum is not None:
        if curr_enum is not None:
            removed = [v for v in prev_enum if v not in curr_enum]
            if removed:
                findings.append(
                    BreakingChange(
                        location=location,
                        kind="enum_value_removed",
                        detail=f"removed allowed value(s): {removed!r}",
                    )
                )
    elif curr_enum is not None:
        findings.append(
            BreakingChange(
                location=location,
                kind="type_narrowed",
                detail=f"unconstrained type narrowed to enum {curr_enum!r}",
            )
        )

    if direction != "response":
        findings.extend(_check_numeric_and_length_bounds(prev, curr, location))

    # Object properties & required fields.
    prev_props = _as_dict(prev.get("properties"))
    curr_props = _as_dict(curr.get("properties"))
    for prop_name, prev_prop_schema in prev_props.items():
        prop_loc = f"{location}.properties.{prop_name}" if location else f"properties.{prop_name}"
        if prop_name not in curr_props:
            findings.append(
                BreakingChange(
                    location=prop_loc,
                    kind="property_removed",
                    detail=f"property {prop_name!r} disappeared",
                )
            )
            continue
        if isinstance(prev_prop_schema, dict) and isinstance(curr_props[prop_name], dict):
            findings.extend(
                _compare_schemas(
                    prev_prop_schema,
                    prev_res,
                    curr_props[prop_name],
                    curr_res,
                    prop_loc,
                    direction,
                    visited,
                )
            )

    # M2: When prev explicitly left an object open (``additionalProperties: true``
    # or a schema dict), typing a newly declared key under it narrows what was
    # previously unconstrained (or governed by prev's additionalProperties schema).
    raw_prev_ap = prev.get("additionalProperties")
    if direction != "response" and (raw_prev_ap is True or isinstance(raw_prev_ap, dict)):
        prev_key_schema: dict[str, Any] = {} if raw_prev_ap is True else raw_prev_ap
        for prop_name, curr_prop_schema in curr_props.items():
            if prop_name in prev_props or not isinstance(curr_prop_schema, dict):
                continue
            prop_loc = (
                f"{location}.properties.{prop_name}" if location else f"properties.{prop_name}"
            )
            findings.extend(
                _compare_schemas(
                    prev_key_schema,
                    prev_res,
                    curr_prop_schema,
                    curr_res,
                    prop_loc,
                    direction,
                    visited,
                )
            )

    if direction != "response":
        prev_pp = _as_dict(prev.get("patternProperties"))
        curr_pp = _as_dict(curr.get("patternProperties"))
        for pat, curr_pat_schema in curr_pp.items():
            if pat not in prev_pp:
                findings.append(
                    BreakingChange(
                        location=location or "<root>",
                        kind="constraint_narrowed",
                        detail=f"added patternProperties restriction for {pat!r}",
                    )
                )
            elif isinstance(prev_pp[pat], dict) and isinstance(curr_pat_schema, dict):
                pp_loc = (
                    f"{location}.patternProperties[{pat}]"
                    if location
                    else f"patternProperties[{pat}]"
                )
                findings.extend(
                    _compare_schemas(
                        prev_pp[pat],
                        prev_res,
                        curr_pat_schema,
                        curr_res,
                        pp_loc,
                        direction,
                        visited,
                    )
                )

        prev_dep = _as_dict(prev.get("dependentRequired"))
        curr_dep = _as_dict(curr.get("dependentRequired"))
        for trigger, curr_deps_raw in curr_dep.items():
            curr_deps = set(_as_str_list(curr_deps_raw))
            prev_deps = set(_as_str_list(prev_dep.get(trigger)))
            added_deps = sorted(curr_deps - prev_deps)
            if added_deps:
                findings.append(
                    BreakingChange(
                        location=location or "<root>",
                        kind="constraint_narrowed",
                        detail=f"dependentRequired for {trigger!r} added {added_deps!r}",
                    )
                )

    prev_req = set(_as_str_list(prev.get("required")))
    curr_req = set(_as_str_list(curr.get("required")))
    if direction == "response":
        for prop_name in sorted(prev_req - curr_req):
            if prop_name in curr_props:
                prop_loc = (
                    f"{location}.properties.{prop_name}" if location else f"properties.{prop_name}"
                )
                findings.append(
                    BreakingChange(
                        location=prop_loc,
                        kind="property_optional",
                        detail=f"required response property {prop_name!r} became optional",
                    )
                )
    else:
        for prop_name in sorted(curr_req - prev_req):
            prop_loc = (
                f"{location}.properties.{prop_name}" if location else f"properties.{prop_name}"
            )
            findings.append(
                BreakingChange(
                    location=prop_loc,
                    kind="property_required",
                    detail=f"property {prop_name!r} became required",
                )
            )

    # additionalProperties checks (on contract/request schemas and map value schemas).
    prev_ap = prev.get("additionalProperties", True)
    curr_ap = curr.get("additionalProperties", True)
    if direction != "response":
        if prev_ap is True or prev_ap == {}:
            if curr_ap is False:
                findings.append(
                    BreakingChange(
                        location=location or "<root>",
                        kind="additional_properties_narrowed",
                        detail="additionalProperties narrowed from open to false",
                    )
                )
            elif isinstance(curr_ap, dict) and curr_ap:
                findings.append(
                    BreakingChange(
                        location=location or "<root>",
                        kind="additional_properties_narrowed",
                        detail="additionalProperties narrowed from open to schema",
                    )
                )
        elif isinstance(prev_ap, dict):
            if curr_ap is False:
                findings.append(
                    BreakingChange(
                        location=location or "<root>",
                        kind="additional_properties_narrowed",
                        detail="additionalProperties narrowed from schema to false",
                    )
                )
            elif isinstance(curr_ap, dict):
                ap_loc = f"{location}.additionalProperties" if location else "additionalProperties"
                findings.extend(
                    _compare_schemas(
                        prev_ap, prev_res, curr_ap, curr_res, ap_loc, direction, visited
                    )
                )
    elif isinstance(prev_ap, dict) and isinstance(curr_ap, dict):
        ap_loc = f"{location}.additionalProperties" if location else "additionalProperties"
        findings.extend(
            _compare_schemas(prev_ap, prev_res, curr_ap, curr_res, ap_loc, direction, visited)
        )

    # propertyNames checks (e.g. HealthComponent map keys).
    prev_pn = prev.get("propertyNames")
    curr_pn = curr.get("propertyNames")
    if isinstance(prev_pn, dict):
        if isinstance(curr_pn, dict):
            pn_loc = f"{location}.propertyNames" if location else "propertyNames"
            findings.extend(
                _compare_schemas(prev_pn, prev_res, curr_pn, curr_res, pn_loc, direction, visited)
            )
    elif isinstance(curr_pn, dict) and direction != "response":
        findings.append(
            BreakingChange(
                location=location or "<root>",
                kind="constraint_narrowed",
                detail="added propertyNames restriction",
            )
        )

    # Array items checks.
    prev_items = prev.get("items")
    curr_items = curr.get("items")
    if isinstance(prev_items, dict) and isinstance(curr_items, dict):
        items_loc = f"{location}.items" if location else "items"
        findings.extend(
            _compare_schemas(
                prev_items, prev_res, curr_items, curr_res, items_loc, direction, visited
            )
        )
    elif (
        prev_items is None
        and isinstance(curr_items, dict)
        and curr_items
        and direction != "response"
    ):
        findings.append(
            BreakingChange(
                location=f"{location}.items" if location else "items",
                kind="type_narrowed",
                detail="added array items schema where previously unconstrained",
            )
        )

    return findings


def _compare_schemas(
    prev: dict[str, Any],
    prev_res: _RefResolver,
    curr: dict[str, Any],
    curr_res: _RefResolver,
    location: str,
    direction: SchemaDirection,
    visited: frozenset[tuple[str, str]] = frozenset(),
) -> list[BreakingChange]:
    _, _, p_ref_key = prev_res.deref(prev)
    _, _, c_ref_key = curr_res.deref(curr)
    if p_ref_key is not None and c_ref_key is not None:
        pair = (p_ref_key, c_ref_key)
        if pair in visited:
            return []
        visited = visited | {pair}

    prev_branches = _expand_branches(prev, prev_res)
    curr_branches = _expand_branches(curr, curr_res)

    if len(prev_branches) == 1 and len(curr_branches) == 1:
        p_b, p_r, _ = prev_branches[0]
        c_b, c_r, _ = curr_branches[0]
        return _compare_single(p_b, p_r, c_b, c_r, location, direction, visited)

    findings: list[BreakingChange] = []

    if direction == "response":
        prev_nullable = any(_is_null_branch(b) for b, _, _ in prev_branches)
        curr_nullable = any(_is_null_branch(b) for b, _, _ in curr_branches)
        if curr_nullable and not prev_nullable:
            findings.append(
                BreakingChange(
                    location=location or "<root>",
                    kind="type_narrowed",
                    detail="response schema became nullable",
                )
            )
        prev_non_null = [(b, r) for b, r, _ in prev_branches if not _is_null_branch(b)]
        curr_non_null = [(b, r) for b, r, _ in curr_branches if not _is_null_branch(b)]
        for p_b, p_r in prev_non_null:
            branch_results = [
                _compare_single(p_b, p_r, c_b, c_r, location, direction, visited)
                for c_b, c_r in curr_non_null
            ]
            if any(res == [] for res in branch_results):
                continue
            if branch_results:
                best = min(branch_results, key=len)
                findings.extend(best)
            else:
                findings.append(
                    BreakingChange(
                        location=location or "<root>",
                        kind="type_narrowed",
                        detail="response lost non-null branch",
                    )
                )
        return findings

    # Contract / request mode: every prev branch must be satisfied by at least one curr branch.
    for p_b, p_r, _ in prev_branches:
        branch_results = [
            _compare_single(p_b, p_r, c_b, c_r, location, direction, visited)
            for c_b, c_r, _ in curr_branches
        ]
        if any(res == [] for res in branch_results):
            continue
        if _is_null_branch(p_b):
            findings.append(
                BreakingChange(
                    location=location or "<root>",
                    kind="type_narrowed",
                    detail="removed null from allowed types",
                )
            )
            continue
        p_types = _allowed_types(p_b)
        same_type = [
            res
            for (c_b, _, _), res in zip(curr_branches, branch_results, strict=True)
            if _types_accepted(p_types, _allowed_types(c_b))
        ]
        best = min(same_type or branch_results, key=len)
        findings.extend(best)

    return findings


def check_contract_compat(
    prev: dict[str, Any],
    curr: dict[str, Any],
    *,
    accepted_narrowings: frozenset[tuple[str, str, str]] = frozenset(),
) -> list[BreakingChange]:
    """Compare a JSON Schema contract against its previous-release baseline.

    Returns an empty list when ``curr`` increments the contract major version
    (``x-contract-version``) or when all changes are backward-compatible.
    """
    prev_major = _contract_major(prev)
    curr_major = _contract_major(curr)
    if curr_major < prev_major:
        return [
            BreakingChange(
                location="x-contract-version",
                kind="version_downgraded",
                detail=f"contract major version decreased from {prev_major} to {curr_major}",
            )
        ]
    if curr_major > prev_major:
        return []

    prev_res = _RefResolver(prev, doc_name="prev")
    curr_res = _RefResolver(curr, doc_name="curr")
    findings = _compare_schemas(prev, prev_res, curr, curr_res, "", "contract")

    # Also compare shared named enum $defs directly so removing a member from an
    # open-on-read enum (such as HealthComponent or ComponentHealthState) is
    # still caught even when the wire field tolerates unknown strings (M1 + R3).
    prev_defs = _as_dict(prev.get("$defs"))
    curr_defs = _as_dict(curr.get("$defs"))
    for def_name in sorted(set(prev_defs) & set(curr_defs)):
        p_def = prev_defs[def_name]
        c_def = curr_defs[def_name]
        if (
            isinstance(p_def, dict)
            and isinstance(c_def, dict)
            and ("enum" in p_def or "const" in p_def)
        ):
            findings.extend(
                _compare_schemas(p_def, prev_res, c_def, curr_res, f"$defs.{def_name}", "contract")
            )

    if accepted_narrowings:
        contract_name = str(curr.get("x-contract-name", prev.get("x-contract-name", "")))
        prev_version = str(prev.get("x-contract-version", ""))
        findings = [
            item
            for item in findings
            if (contract_name, prev_version, item.location) not in accepted_narrowings
        ]
    return findings


def _collect_parameters(
    path_item: dict[str, Any],
    operation: dict[str, Any],
    resolver: _RefResolver,
) -> dict[tuple[str, str], tuple[dict[str, Any], _RefResolver]]:
    params: dict[tuple[str, str], tuple[dict[str, Any], _RefResolver]] = {}
    for container in (path_item, operation):
        raw_params = container.get("parameters")
        if not isinstance(raw_params, list):
            continue
        for entry in raw_params:
            if not isinstance(entry, dict):
                continue
            resolved, next_res, _ = resolver.deref(entry)
            name = resolved.get("name")
            loc = resolved.get("in")
            if isinstance(name, str) and isinstance(loc, str):
                params[(name, loc)] = (resolved, next_res)
    return params


def _effective_security(doc: dict[str, Any], operation: dict[str, Any]) -> list[dict[str, Any]]:
    raw = operation["security"] if "security" in operation else doc.get("security", [])
    if not isinstance(raw, list) or not raw:
        return [{}]
    reqs = [entry for entry in raw if isinstance(entry, dict)]
    return reqs or [{}]


def _security_requirement_satisfied(prev_req: dict[str, Any], curr_req: dict[str, Any]) -> bool:
    """Return True if a client satisfying ``prev_req`` also satisfies ``curr_req``."""
    for scheme, curr_scopes in curr_req.items():
        if scheme not in prev_req:
            return False
        prev_set = set(_as_str_list(prev_req[scheme]))
        curr_set = set(_as_str_list(curr_scopes))
        if not curr_set <= prev_set:
            return False
    return True


def _check_security_compat(
    prev_doc: dict[str, Any],
    prev_op: dict[str, Any],
    curr_doc: dict[str, Any],
    curr_op: dict[str, Any],
    op_label: str,
) -> list[BreakingChange]:
    prev_reqs = _effective_security(prev_doc, prev_op)
    curr_reqs = _effective_security(curr_doc, curr_op)
    for prev_req in prev_reqs:
        if not any(_security_requirement_satisfied(prev_req, c_req) for c_req in curr_reqs):
            return [
                BreakingChange(
                    location=f"{op_label} security",
                    kind="security_tightened",
                    detail=(
                        f"security requirement {prev_req!r} is no longer satisfied by {curr_reqs!r}"
                    ),
                )
            ]
    return []


def check_openapi_compat(
    prev_doc: dict[str, Any],
    curr_doc: dict[str, Any],
    *,
    release_version: str,
    strict_operations: frozenset[tuple[str, str]] = frozenset(),
    prev_external_docs: Mapping[str, dict[str, Any]] | None = None,
    curr_external_docs: Mapping[str, dict[str, Any]] | None = None,
) -> OpenApiCompatResult:
    """Compare an OpenAPI 3.1 document against its previous-release baseline (ADR-0032)."""
    prev_major = _openapi_major(prev_doc)
    curr_major = _openapi_major(curr_doc)
    if curr_major < prev_major:
        return OpenApiCompatResult(
            blocking=[
                BreakingChange(
                    location="servers",
                    kind="version_downgraded",
                    detail=f"API major version decreased from v{prev_major} to v{curr_major}",
                )
            ],
            advisory=[],
        )
    if curr_major > prev_major:
        return OpenApiCompatResult(blocking=[], advisory=[])

    v1_or_higher = _is_v1_or_higher(release_version)
    prev_res = _RefResolver(prev_doc, doc_name="prev", external_docs=prev_external_docs)
    curr_res = _RefResolver(curr_doc, doc_name="curr", external_docs=curr_external_docs)

    blocking: list[BreakingChange] = []
    advisory: list[BreakingChange] = []

    prev_paths = _as_dict(prev_doc.get("paths"))
    curr_paths = _as_dict(curr_doc.get("paths"))

    for path, prev_path_item in prev_paths.items():
        if not isinstance(prev_path_item, dict):
            continue
        curr_path_item = curr_paths.get(path)
        for method in HTTP_METHODS:
            prev_op = prev_path_item.get(method)
            if not isinstance(prev_op, dict):
                continue
            # ADR-0032: an operation marked deprecated in the previous release may break/be removed.
            if prev_op.get("deprecated") is True:
                continue

            op_key = (method.upper(), path)
            op_label = f"{method.upper()} {path}"
            op_findings: list[BreakingChange] = []

            if not isinstance(curr_path_item, dict) or not isinstance(
                curr_path_item.get(method), dict
            ):
                op_findings.append(
                    BreakingChange(
                        location=op_label,
                        kind="operation_removed",
                        detail=f"operation {op_label} disappeared",
                    )
                )
            else:
                curr_op = curr_path_item[method]
                # 0. Security requirements (L7)
                op_findings.extend(
                    _check_security_compat(prev_doc, prev_op, curr_doc, curr_op, op_label)
                )
                # 1. Parameters
                prev_params = _collect_parameters(prev_path_item, prev_op, prev_res)
                curr_params = _collect_parameters(curr_path_item, curr_op, curr_res)
                for (name, loc), (p_param, p_param_res) in prev_params.items():
                    param_label = f"{op_label} param[{loc}:{name}]"
                    if (name, loc) not in curr_params:
                        op_findings.append(
                            BreakingChange(
                                location=param_label,
                                kind="parameter_removed",
                                detail=f"parameter {name!r} ({loc}) disappeared",
                            )
                        )
                        continue
                    c_param, c_param_res = curr_params[(name, loc)]
                    if c_param.get("required") is True and p_param.get("required") is not True:
                        op_findings.append(
                            BreakingChange(
                                location=param_label,
                                kind="parameter_required",
                                detail=f"parameter {name!r} ({loc}) became required",
                            )
                        )
                    p_schema = p_param.get("schema")
                    c_schema = c_param.get("schema")
                    if isinstance(p_schema, dict) and isinstance(c_schema, dict):
                        op_findings.extend(
                            _compare_schemas(
                                p_schema,
                                p_param_res,
                                c_schema,
                                c_param_res,
                                param_label,
                                "request",
                            )
                        )
                for (name, loc), (c_param, _) in curr_params.items():
                    if (name, loc) not in prev_params and c_param.get("required") is True:
                        op_findings.append(
                            BreakingChange(
                                location=f"{op_label} param[{loc}:{name}]",
                                kind="parameter_required",
                                detail=f"new required parameter {name!r} ({loc}) added",
                            )
                        )

                # 2. Request body
                prev_rb_raw = prev_op.get("requestBody")
                curr_rb_raw = curr_op.get("requestBody")
                if isinstance(curr_rb_raw, dict):
                    curr_rb, c_rb_res, _ = curr_res.deref(curr_rb_raw)
                else:
                    curr_rb, c_rb_res = None, curr_res

                if isinstance(prev_rb_raw, dict):
                    prev_rb, p_rb_res, _ = prev_res.deref(prev_rb_raw)
                    if curr_rb is None:
                        op_findings.append(
                            BreakingChange(
                                location=f"{op_label} requestBody",
                                kind="property_removed",
                                detail="requestBody disappeared",
                            )
                        )
                    else:
                        if curr_rb.get("required") is True and prev_rb.get("required") is not True:
                            op_findings.append(
                                BreakingChange(
                                    location=f"{op_label} requestBody",
                                    kind="property_required",
                                    detail="requestBody became required",
                                )
                            )
                        prev_content = _as_dict(prev_rb.get("content"))
                        curr_content = _as_dict(curr_rb.get("content"))
                        for media_type, p_mt in prev_content.items():
                            mt_label = f"{op_label} requestBody[{media_type}]"
                            if media_type not in curr_content:
                                op_findings.append(
                                    BreakingChange(
                                        location=mt_label,
                                        kind="media_type_removed",
                                        detail=f"request media type {media_type!r} disappeared",
                                    )
                                )
                                continue
                            c_mt = curr_content[media_type]
                            if (
                                isinstance(p_mt, dict)
                                and isinstance(c_mt, dict)
                                and isinstance(p_mt.get("schema"), dict)
                                and isinstance(c_mt.get("schema"), dict)
                            ):
                                op_findings.extend(
                                    _compare_schemas(
                                        p_mt["schema"],
                                        p_rb_res,
                                        c_mt["schema"],
                                        c_rb_res,
                                        mt_label,
                                        "request",
                                    )
                                )
                elif curr_rb is not None and curr_rb.get("required") is True:
                    op_findings.append(
                        BreakingChange(
                            location=f"{op_label} requestBody",
                            kind="property_required",
                            detail="new required requestBody added",
                        )
                    )

                # 3. Responses (2xx and default)
                prev_resps = _as_dict(prev_op.get("responses"))
                curr_resps = _as_dict(curr_op.get("responses"))
                for status_code, prev_resp_raw in prev_resps.items():
                    code_str = str(status_code)
                    if not (code_str.startswith("2") or code_str == "default"):
                        continue
                    resp_label = f"{op_label} response[{code_str}]"
                    if status_code not in curr_resps:
                        op_findings.append(
                            BreakingChange(
                                location=resp_label,
                                kind="response_removed",
                                detail=f"response {code_str!r} disappeared",
                            )
                        )
                        continue
                    curr_resp_raw = curr_resps[status_code]
                    if not isinstance(prev_resp_raw, dict) or not isinstance(curr_resp_raw, dict):
                        continue
                    p_resp, p_resp_res, _ = prev_res.deref(prev_resp_raw)
                    c_resp, c_resp_res, _ = curr_res.deref(curr_resp_raw)
                    p_content = _as_dict(p_resp.get("content"))
                    c_content = _as_dict(c_resp.get("content"))
                    for media_type, p_mt in p_content.items():
                        mt_label = f"{resp_label}[{media_type}]"
                        if media_type not in c_content:
                            op_findings.append(
                                BreakingChange(
                                    location=mt_label,
                                    kind="media_type_removed",
                                    detail=f"response media type {media_type!r} disappeared",
                                )
                            )
                            continue
                        c_mt = c_content[media_type]
                        if (
                            isinstance(p_mt, dict)
                            and isinstance(c_mt, dict)
                            and isinstance(p_mt.get("schema"), dict)
                            and isinstance(c_mt.get("schema"), dict)
                        ):
                            op_findings.extend(
                                _compare_schemas(
                                    p_mt["schema"],
                                    p_resp_res,
                                    c_mt["schema"],
                                    c_resp_res,
                                    mt_label,
                                    "response",
                                )
                            )

            is_blocking = v1_or_higher or op_key in strict_operations
            for finding in op_findings:
                if is_blocking:
                    blocking.append(finding)
                else:
                    advisory.append(
                        BreakingChange(
                            location=finding.location,
                            kind=finding.kind,
                            detail=finding.detail,
                            advisory=True,
                        )
                    )

    return OpenApiCompatResult(blocking=blocking, advisory=advisory)


def refresh_baselines(root: Path = PROJECT_ROOT) -> list[Path]:
    """Copy every current contract and OpenAPI schema to its ``*.prev.*`` baseline."""
    written: list[Path] = []
    contracts_dir = root / "contracts"
    for schema_file in sorted(contracts_dir.glob("*/schema.json")):
        baseline = schema_file.with_name("schema.prev.json")
        shutil.copyfile(schema_file, baseline)
        written.append(baseline)

    api_dir = root / "docs" / "api"
    for name in ("openapi", "fleet-openapi"):
        current = api_dir / f"{name}.yaml"
        if current.is_file():
            baseline = api_dir / f"{name}.prev.yaml"
            shutil.copyfile(current, baseline)
            written.append(baseline)

    return written


def _read_release_version(root: Path) -> str:
    init_path = root / "packages" / "core" / "src" / "silvasonic" / "core" / "__init__.py"
    if init_path.is_file():
        match = re.search(r'^__version__ = "([^"]+)"', init_path.read_text(encoding="utf-8"), re.M)
        if match is not None:
            return match.group(1)
    return "0.0.0"


def check_repository(root: Path = PROJECT_ROOT) -> tuple[list[str], list[str]]:
    """Run all contract and OpenAPI compatibility checks against ``root`` baselines.

    Returns ``(blocking_messages, advisory_messages)``.
    """
    blocking: list[str] = []
    advisory: list[str] = []

    contracts_dir = root / "contracts"
    for schema_file in sorted(contracts_dir.glob("*/schema.json")):
        name = schema_file.parent.name
        prev_file = schema_file.with_name("schema.prev.json")
        if not prev_file.is_file():
            blocking.append(f"contracts/{name}: missing baseline {prev_file.name}")
            continue
        prev = json.loads(prev_file.read_text(encoding="utf-8"))
        curr = json.loads(schema_file.read_text(encoding="utf-8"))
        for finding in check_contract_compat(
            prev, curr, accepted_narrowings=ACCEPTED_CONTRACT_NARROWINGS
        ):
            blocking.append(
                f"contracts/{name} [{finding.kind}] {finding.location}: {finding.detail}"
            )

    release_version = _read_release_version(root)
    api_dir = root / "docs" / "api"
    station_prev_path = api_dir / "openapi.prev.yaml"
    station_curr_path = api_dir / "openapi.yaml"
    fleet_prev_path = api_dir / "fleet-openapi.prev.yaml"
    fleet_curr_path = api_dir / "fleet-openapi.yaml"

    station_prev: dict[str, Any] | None = None
    station_curr: dict[str, Any] | None = None
    if station_curr_path.is_file():
        if not station_prev_path.is_file():
            blocking.append("docs/api/openapi.yaml: missing baseline openapi.prev.yaml")
        else:
            station_prev = yaml.safe_load(station_prev_path.read_text(encoding="utf-8"))
            station_curr = yaml.safe_load(station_curr_path.read_text(encoding="utf-8"))
            assert isinstance(station_prev, dict) and isinstance(station_curr, dict)
            res = check_openapi_compat(station_prev, station_curr, release_version=release_version)
            for finding in res.blocking:
                blocking.append(
                    f"docs/api/openapi.yaml [{finding.kind}] {finding.location}: {finding.detail}"
                )
            for finding in res.advisory:
                advisory.append(
                    f"docs/api/openapi.yaml [{finding.kind}] {finding.location}: {finding.detail}"
                )

    if fleet_curr_path.is_file():
        if not fleet_prev_path.is_file():
            blocking.append("docs/api/fleet-openapi.yaml: missing baseline fleet-openapi.prev.yaml")
        else:
            fleet_prev = yaml.safe_load(fleet_prev_path.read_text(encoding="utf-8"))
            fleet_curr = yaml.safe_load(fleet_curr_path.read_text(encoding="utf-8"))
            assert isinstance(fleet_prev, dict) and isinstance(fleet_curr, dict)
            prev_ext = {"openapi.yaml": station_prev} if station_prev is not None else None
            curr_ext = {"openapi.yaml": station_curr} if station_curr is not None else None
            res = check_openapi_compat(
                fleet_prev,
                fleet_curr,
                release_version=release_version,
                strict_operations=FLEET_STRICT_OPERATIONS,
                prev_external_docs=prev_ext,
                curr_external_docs=curr_ext,
            )
            for finding in res.blocking:
                blocking.append(
                    f"docs/api/fleet-openapi.yaml [{finding.kind}] {finding.location}: "
                    f"{finding.detail}"
                )
            for finding in res.advisory:
                advisory.append(
                    f"docs/api/fleet-openapi.yaml [{finding.kind}] {finding.location}: "
                    f"{finding.detail}"
                )

    return blocking, advisory


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for checking compatibility or refreshing release baselines."""
    parser = argparse.ArgumentParser(
        description="Check JSON Schema and OpenAPI backward compatibility against *.prev.*."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check",
        action="store_true",
        help="Verify all contracts and OpenAPI specs are compatible with their *.prev.* baselines.",
    )
    mode.add_argument(
        "--refresh-baseline",
        action="store_true",
        help="Copy current schemas into *.prev.* baselines (run by the release author in §1).",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=PROJECT_ROOT,
        help="Repository root directory (defaults to this checkout).",
    )
    args = parser.parse_args(argv)

    if args.refresh_baseline:
        written = refresh_baselines(args.root)
        print(f"Refreshed {len(written)} baseline schema files.")
        return 0

    blocking, advisory = check_repository(args.root)
    for note in advisory:
        print(f"ADVISORY (pre-v1.0.0, ADR-0032): {note}", file=sys.stderr)
    if blocking:
        for err in blocking:
            print(f"BREAKING: {err}", file=sys.stderr)
        return 1
    print("OK: all contracts and OpenAPI documents satisfy backward-compatibility rules.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
