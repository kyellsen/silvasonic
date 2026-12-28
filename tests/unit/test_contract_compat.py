"""Unit tests for cross-release contract and OpenAPI backward compatibility (R3, ADR-0032).

Ensures that:
1. Every contract in ``contracts/`` ships ``schema.prev.json`` (the schema of
   the last release) beside ``schema.json``, and no breaking change lands
   within the same major version.
2. Seeded breaking changes (removed property, newly required property, narrowed
   type or bound, removed enum/const value, closed additionalProperties) fail
   at the same major version and pass when the major version increments.
3. Both OpenAPI documents (``docs/api/openapi.yaml`` and
   ``docs/api/fleet-openapi.yaml``) ship their last-release baselines beside
   them and enforce ADR-0032:
   - ``POST /reports`` in ``fleet-openapi.yaml`` fails immediately even before
     ``v1.0.0``.
   - Other operations report breaking changes as advisory before ``v1.0.0`` and
     fail from ``v1.0.0`` onward unless previously marked ``deprecated: true``
     or moved to ``/api/v2``.
4. ``docs/development/release_checklist.md`` names who refreshes the baseline
   copies and ``contracts/README.md`` documents ``schema.prev.json``.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import contract_compat
import export_contracts
import pytest
import yaml
from silvasonic.core import __version__ as release_version

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS_DIR = ROOT / "contracts"
DOCS_API_DIR = ROOT / "docs" / "api"
RELEASE_CHECKLIST = ROOT / "docs" / "development" / "release_checklist.md"
CONTRACTS_README = CONTRACTS_DIR / "README.md"

#: The reviewed shape of what service-status 1.1.0 typed below its accepted narrowings.
ACCEPTED_SHAPE_DIGEST = "0c26cc13ea57156a82a4fceef348d8446195dedff2f031314aff48fb0dce1742"


def _load_json(path: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def _accepted_shape_digest(schema: dict[str, Any]) -> str:
    """Hash the definitions below the accepted narrowings of service-status."""
    names = (
        "AnalysisMeta",
        "ComponentHealth",
        "ComponentHealthState",
        "HealthComponent",
        "ServiceHealth",
    )
    shapes = {name: schema["$defs"][name] for name in names}
    return hashlib.sha256(json.dumps(shapes, sort_keys=True).encode()).hexdigest()


def _load_yaml(path: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return loaded


def _bump_contract_major(schema: dict[str, Any], new_major: int = 2) -> dict[str, Any]:
    bumped = copy.deepcopy(schema)
    bumped["x-contract-version"] = f"{new_major}.0.0"
    if "$id" in bumped and isinstance(bumped["$id"], str):
        bumped["$id"] = bumped["$id"].replace("/v1.schema.json", f"/v{new_major}.schema.json")
    return bumped


@pytest.mark.unit
class TestContractBaselinesAndCompatibility:
    """Every contract in contracts/ carries schema.prev.json and stays compatible."""

    @pytest.mark.parametrize("spec", export_contracts.CONTRACTS, ids=lambda s: s.name)
    def test_previous_release_schema_exists_and_current_is_compatible(
        self, spec: export_contracts.ContractSpec
    ) -> None:
        curr_path = CONTRACTS_DIR / spec.name / "schema.json"
        prev_path = CONTRACTS_DIR / spec.name / "schema.prev.json"
        assert prev_path.is_file(), f"Missing last-release baseline: {prev_path}"

        prev = _load_json(prev_path)
        curr = _load_json(curr_path)
        findings = contract_compat.check_contract_compat(
            prev,
            curr,
            accepted_narrowings=contract_compat.ACCEPTED_CONTRACT_NARROWINGS,
        )
        assert findings == [], (
            f"Breaking changes in {spec.name} without a major version bump:\n"
            + "\n".join(f"  - [{f.kind}] {f.location}: {f.detail}" for f in findings)
        )

    def test_service_status_1_0_to_1_1_narrowings_are_detected_unless_explicitly_accepted(
        self,
    ) -> None:
        """Without the named v1.0.0->v1.1.0 exception list, typing health/meta is flagged (M2)."""
        curr = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")
        # Not schema.prev.json: a release refreshes it, and 1.0.0 is gone from there.
        prev = copy.deepcopy(curr)
        prev["x-contract-version"] = "1.0.0"
        for untyped in ("health", "meta"):
            prev["properties"][untyped] = {"additionalProperties": True, "type": "object"}
        raw_findings = contract_compat.check_contract_compat(prev, curr)
        locations = {f.location for f in raw_findings}
        assert "properties.health.properties.status" in locations
        assert "properties.health.properties.components" in locations
        assert "properties.meta.properties.analysis" in locations

        accepted = contract_compat.check_contract_compat(
            prev, curr, accepted_narrowings=contract_compat.ACCEPTED_CONTRACT_NARROWINGS
        )
        assert accepted == []

    def test_accepted_narrowings_cover_exactly_the_shapes_that_were_reviewed(self) -> None:
        """An accepted location mutes every later break below it, so its shape is pinned.

        The baseline 1.0.0 left these objects untyped: requiring one more member
        there is reported at the same, accepted location.  This ends by itself
        when the release refreshes ``schema.prev.json``.
        """
        prev = _load_json(CONTRACTS_DIR / "service-status" / "schema.prev.json")
        if prev["x-contract-version"] != "1.0.0":
            return
        assert {
            (name, version, location)
            for name, version, location in contract_compat.ACCEPTED_CONTRACT_NARROWINGS
        } == {
            ("service-status", "1.0.0", "properties.health.properties.status"),
            ("service-status", "1.0.0", "properties.health.properties.live"),
            ("service-status", "1.0.0", "properties.health.properties.components"),
            ("service-status", "1.0.0", "properties.meta.properties.analysis"),
        }

        schema = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")
        assert _accepted_shape_digest(schema) == ACCEPTED_SHAPE_DIGEST, (
            "The typed part of service-status changed while the gate cannot compare it with "
            "the last release. A new optional member or a new word is compatible: update "
            "ACCEPTED_SHAPE_DIGEST. Anything stricter needs a new major version."
        )

        stricter = copy.deepcopy(schema)
        stricter["$defs"]["ServiceHealth"]["required"] = ["components", "live", "status"]
        assert _accepted_shape_digest(stricter) != ACCEPTED_SHAPE_DIGEST

    def test_cli_check_passes_on_repository(self) -> None:
        assert contract_compat.main(["--check", "--root", str(ROOT)]) == 0

    def test_cli_refresh_baseline_copies_all_schemas(self, tmp_path: Path) -> None:
        # Prepare a miniature repo layout with one contract and both OpenAPI docs.
        c_dir = tmp_path / "contracts" / "service-status"
        c_dir.mkdir(parents=True)
        (c_dir / "schema.json").write_text('{"x-contract-version": "1.1.0"}\n', encoding="utf-8")
        api_dir = tmp_path / "docs" / "api"
        api_dir.mkdir(parents=True)
        (api_dir / "openapi.yaml").write_text("openapi: 3.1.0\n", encoding="utf-8")
        (api_dir / "fleet-openapi.yaml").write_text("openapi: 3.1.0\n", encoding="utf-8")

        refreshed = contract_compat.refresh_baselines(tmp_path)
        assert (c_dir / "schema.prev.json") in refreshed
        assert (api_dir / "openapi.prev.yaml") in refreshed
        assert (api_dir / "fleet-openapi.prev.yaml") in refreshed
        assert (c_dir / "schema.prev.json").read_text(encoding="utf-8") == (
            c_dir / "schema.json"
        ).read_text(encoding="utf-8")


@pytest.mark.unit
class TestSeededJsonSchemaBreakingChanges:
    """Seeded breaking faults fail at same major version and pass with a new major."""

    def test_removed_property_fails_without_major_bump_and_passes_with_v2(self) -> None:
        prev = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")
        curr = copy.deepcopy(prev)
        del curr["properties"]["version"]

        findings = contract_compat.check_contract_compat(prev, curr)
        assert any(f.kind == "property_removed" and "version" in f.location for f in findings), (
            findings
        )
        assert contract_compat.check_contract_compat(prev, _bump_contract_major(curr)) == []

    def test_nested_removed_property_fails_without_major_bump(self) -> None:
        prev = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")
        curr = copy.deepcopy(prev)
        del curr["$defs"]["AnalysisMeta"]["properties"]["total_errors"]

        findings = contract_compat.check_contract_compat(prev, curr)
        assert any(
            f.kind == "property_removed" and "total_errors" in f.location for f in findings
        ), findings

    def test_optional_property_becoming_required_fails_without_major_bump(self) -> None:
        prev = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")
        curr = copy.deepcopy(prev)
        curr["required"] = [*curr["required"], "version"]

        findings = contract_compat.check_contract_compat(prev, curr)
        assert any(f.kind == "property_required" and "version" in f.location for f in findings), (
            findings
        )
        assert contract_compat.check_contract_compat(prev, _bump_contract_major(curr)) == []

    def test_new_required_property_fails_while_new_optional_property_passes(self) -> None:
        prev = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")
        additive = copy.deepcopy(prev)
        additive["properties"]["extra_note"] = {"type": "string"}
        assert contract_compat.check_contract_compat(prev, additive) == []

        breaking = copy.deepcopy(additive)
        breaking["required"] = [*breaking["required"], "extra_note"]
        findings = contract_compat.check_contract_compat(prev, breaking)
        assert any(f.kind == "property_required" and "extra_note" in f.location for f in findings)

    def test_narrowed_nullable_type_fails_without_major_bump(self) -> None:
        prev = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")
        curr = copy.deepcopy(prev)
        # interval_s was anyOf: [{type: number, exclusiveMinimum: 0}, {type: null}]
        curr["properties"]["interval_s"] = {"type": "number", "exclusiveMinimum": 0}

        findings = contract_compat.check_contract_compat(prev, curr)
        assert any(f.kind == "type_narrowed" and "interval_s" in f.location for f in findings), (
            findings
        )
        assert contract_compat.check_contract_compat(prev, _bump_contract_major(curr)) == []

    def test_number_to_integer_fails_while_integer_to_number_passes(self) -> None:
        prev = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")
        narrowed = copy.deepcopy(prev)
        narrowed["properties"]["timestamp"] = {"type": "integer"}
        findings = contract_compat.check_contract_compat(prev, narrowed)
        assert any(f.kind == "type_narrowed" and "timestamp" in f.location for f in findings)

        widened = copy.deepcopy(prev)
        widened["properties"]["contract_version"] = {"type": "number", "minimum": 1, "default": 1}
        assert contract_compat.check_contract_compat(prev, widened) == []

    def test_tightened_numeric_bound_and_closed_additional_properties_fail(self) -> None:
        prev = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")
        tighter = copy.deepcopy(prev)
        tighter["$defs"]["RecorderStatus"]["properties"]["frames_dropped"]["minimum"] = 5
        findings = contract_compat.check_contract_compat(prev, tighter)
        assert any(
            f.kind == "constraint_narrowed" and "frames_dropped" in f.location for f in findings
        ), findings

        closed = copy.deepcopy(prev)
        closed["$defs"]["ServiceHealth"]["additionalProperties"] = False
        closed_findings = contract_compat.check_contract_compat(prev, closed)
        assert any(
            f.kind == "additional_properties_narrowed" and "health" in f.location
            for f in closed_findings
        ), closed_findings

    def test_removed_enum_value_fails_while_added_enum_value_passes(self) -> None:
        prev = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")

        # Removing a HealthComponent (referenced via propertyNames) must fail.
        removed_comp = copy.deepcopy(prev)
        removed_comp["$defs"]["HealthComponent"]["enum"].remove("birdnet")
        findings = contract_compat.check_contract_compat(prev, removed_comp)
        assert any(f.kind == "enum_value_removed" and "birdnet" in f.detail for f in findings), (
            findings
        )
        assert contract_compat.check_contract_compat(prev, _bump_contract_major(removed_comp)) == []

        # Removing a ComponentHealthState must fail.
        removed_state = copy.deepcopy(prev)
        removed_state["$defs"]["ComponentHealthState"]["enum"].remove("idle")
        state_findings = contract_compat.check_contract_compat(prev, removed_state)
        assert any(f.kind == "enum_value_removed" and "idle" in f.detail for f in state_findings), (
            state_findings
        )

        # Adding a new HealthComponent value stays compatible within v1.
        added_comp = copy.deepcopy(prev)
        added_comp["$defs"]["HealthComponent"]["enum"].append("future_worker")
        assert contract_compat.check_contract_compat(prev, added_comp) == []

    def test_major_version_downgrade_is_rejected(self) -> None:
        prev = _bump_contract_major(_load_json(CONTRACTS_DIR / "service-status" / "schema.json"), 2)
        curr = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")
        findings = contract_compat.check_contract_compat(prev, curr)
        assert any(f.kind == "version_downgraded" for f in findings)

    def test_typing_key_under_open_object_fails_without_major_bump(self) -> None:
        """M2: typing a previously unconstrained key under an open object is a narrowing."""
        prev = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")

        # Seed B: typing meta.resources with a required key under open ServiceMeta.
        seed_b = copy.deepcopy(prev)
        seed_b["$defs"]["ServiceMeta"]["properties"]["resources"] = {
            "type": "object",
            "required": ["cpu_percent"],
            "properties": {"cpu_percent": {"type": "number"}},
        }
        findings_b = contract_compat.check_contract_compat(prev, seed_b)
        assert any("resources" in f.location for f in findings_b), findings_b
        assert contract_compat.check_contract_compat(prev, _bump_contract_major(seed_b)) == []

        # Seed C: adding an enum-typed key under open ServiceHealth.
        seed_c = copy.deepcopy(prev)
        seed_c["$defs"]["ServiceHealth"]["properties"]["mode"] = {
            "type": "string",
            "enum": ["normal", "burst"],
        }
        findings_c = contract_compat.check_contract_compat(prev, seed_c)
        assert any("mode" in f.location for f in findings_c), findings_c
        assert contract_compat.check_contract_compat(prev, _bump_contract_major(seed_c)) == []

    def test_added_multiple_of_pattern_properties_and_dependent_required_fail(self) -> None:
        """M2 (D9-D11): newly added multipleOf, patternProperties, or dependentRequired fail."""
        prev = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")

        mult = copy.deepcopy(prev)
        mult["$defs"]["RecorderStatus"]["properties"]["frames_dropped"]["multipleOf"] = 2
        assert any(
            f.kind == "constraint_narrowed" and "frames_dropped" in f.location
            for f in contract_compat.check_contract_compat(prev, mult)
        )

        pat = copy.deepcopy(prev)
        pat["$defs"]["ServiceMeta"]["patternProperties"] = {"^x_": {"type": "integer"}}
        assert any(
            f.kind == "constraint_narrowed" and "meta" in f.location
            for f in contract_compat.check_contract_compat(prev, pat)
        )

        dep = copy.deepcopy(prev)
        dep["$defs"]["RecorderStatus"]["dependentRequired"] = {"detail": ["reason"]}
        assert any(
            f.kind == "constraint_narrowed" and "recorder" in f.location
            for f in contract_compat.check_contract_compat(prev, dep)
        )


@pytest.mark.unit
class TestOpenApiBaselinesAndAdr0032Rules:
    """OpenAPI baselines exist and honor ADR-0032 pre-v1.0.0 and >= v1.0.0 rules."""

    def test_repository_openapi_baselines_exist_and_pass_current_gate(self) -> None:
        station_prev_path = DOCS_API_DIR / "openapi.prev.yaml"
        station_curr_path = DOCS_API_DIR / "openapi.yaml"
        fleet_prev_path = DOCS_API_DIR / "fleet-openapi.prev.yaml"
        fleet_curr_path = DOCS_API_DIR / "fleet-openapi.yaml"

        assert station_prev_path.is_file(), f"Missing baseline: {station_prev_path}"
        assert fleet_prev_path.is_file(), f"Missing baseline: {fleet_prev_path}"

        station_prev = _load_yaml(station_prev_path)
        station_curr = _load_yaml(station_curr_path)
        fleet_prev = _load_yaml(fleet_prev_path)
        fleet_curr = _load_yaml(fleet_curr_path)

        station_result = contract_compat.check_openapi_compat(
            station_prev,
            station_curr,
            release_version=release_version,
        )
        assert station_result.blocking == [], station_result.blocking
        # ADR-0046 §6 (2026-12-28): pre-v1.0.0 declared narrowing removing
        # birdnet-2.4 from BirdnetSettings.model is advisory until the next
        # release refreshes openapi.prev.yaml.
        for finding in station_result.advisory:
            assert finding.kind == "enum_value_removed", finding
            assert "birdnet-2.4" in finding.detail, finding

        fleet_result = contract_compat.check_openapi_compat(
            fleet_prev,
            fleet_curr,
            release_version=release_version,
            strict_operations=contract_compat.FLEET_STRICT_OPERATIONS,
            prev_external_docs={"openapi.yaml": station_prev},
            curr_external_docs={"openapi.yaml": station_curr},
        )
        assert fleet_result.blocking == [], fleet_result.blocking

    def test_fleet_post_reports_breaks_immediately_even_pre_v1(self) -> None:
        station = _load_yaml(DOCS_API_DIR / "openapi.yaml")
        fleet_prev = _load_yaml(DOCS_API_DIR / "fleet-openapi.yaml")

        # 1) Removing a property from StationReport fails strictly pre-v1.0.0.
        removed_prop = copy.deepcopy(fleet_prev)
        del removed_prop["components"]["schemas"]["StationReport"]["properties"]["sent_at"]
        res = contract_compat.check_openapi_compat(
            fleet_prev,
            removed_prop,
            release_version="0.9.6",
            strict_operations=contract_compat.FLEET_STRICT_OPERATIONS,
            prev_external_docs={"openapi.yaml": station},
            curr_external_docs={"openapi.yaml": station},
        )
        assert any(f.kind == "property_removed" and "sent_at" in f.location for f in res.blocking)

        # 2) Making an optional field required on StationReport fails strictly pre-v1.0.0.
        req_prop = copy.deepcopy(fleet_prev)
        req_prop["components"]["schemas"]["StationReport"]["required"].append("protocol_version")
        res_req = contract_compat.check_openapi_compat(
            fleet_prev,
            req_prop,
            release_version="0.9.6",
            strict_operations=contract_compat.FLEET_STRICT_OPERATIONS,
            prev_external_docs={"openapi.yaml": station},
            curr_external_docs={"openapi.yaml": station},
        )
        assert any(
            f.kind == "property_required" and "protocol_version" in f.location
            for f in res_req.blocking
        )

        # 3) Removing an allowed enum value in an externally referenced schema used by POST /reports
        #    also fails strictly pre-v1.0.0!
        station_broken = copy.deepcopy(station)
        station_broken["components"]["schemas"]["StationSlot"]["properties"]["booted"]["enum"] = [
            "a"
        ]
        res_ext = contract_compat.check_openapi_compat(
            fleet_prev,
            fleet_prev,
            release_version="0.9.6",
            strict_operations=contract_compat.FLEET_STRICT_OPERATIONS,
            prev_external_docs={"openapi.yaml": station},
            curr_external_docs={"openapi.yaml": station_broken},
        )
        assert any(f.kind == "enum_value_removed" and "b" in f.detail for f in res_ext.blocking)

    def test_station_openapi_adr0032_pre_v1_advisory_vs_v1_blocking_and_exemptions(self) -> None:
        prev = _load_yaml(DOCS_API_DIR / "openapi.yaml")
        curr = copy.deepcopy(prev)
        # Seed a breaking change: remove an operation and remove a response property.
        del curr["paths"]["/info"]["get"]

        # Pre-v1.0.0: advisory only, nothing blocks.
        pre_v1 = contract_compat.check_openapi_compat(prev, curr, release_version="0.9.6")
        assert pre_v1.blocking == []
        assert any(f.kind == "operation_removed" and "/info" in f.location for f in pre_v1.advisory)

        # From v1.0.0 onward: blocks!
        at_v1 = contract_compat.check_openapi_compat(prev, curr, release_version="1.0.0")
        assert any(f.kind == "operation_removed" and "/info" in f.location for f in at_v1.blocking)

        # Exemption 1 (ADR-0032): operation was marked deprecated: true in previous release.
        prev_deprecated = copy.deepcopy(prev)
        prev_deprecated["paths"]["/info"]["get"]["deprecated"] = True
        dep_res = contract_compat.check_openapi_compat(
            prev_deprecated, curr, release_version="1.0.0"
        )
        assert dep_res.blocking == []

        # Exemption 2 (ADR-0032): API opens a new major version (/api/v2).
        curr_v2 = copy.deepcopy(curr)
        curr_v2["servers"] = [{"url": "/api/v2"}]
        v2_res = contract_compat.check_openapi_compat(prev, curr_v2, release_version="1.0.0")
        assert v2_res.blocking == []

    def test_openapi_security_tightening_is_detected(self) -> None:
        """L7: tightening security on an operation is advisory pre-v1 and blocking at v1.0.0."""
        prev = _load_yaml(DOCS_API_DIR / "openapi.yaml")
        curr = copy.deepcopy(prev)
        # GET /health was public (security: []); requiring bearer auth breaks existing clients.
        curr["paths"]["/health"]["get"]["security"] = [{"bearerToken": []}]

        pre_v1 = contract_compat.check_openapi_compat(prev, curr, release_version="0.9.6")
        assert pre_v1.blocking == []
        assert any(
            f.kind == "security_tightened" and "/health" in f.location for f in pre_v1.advisory
        )

        at_v1 = contract_compat.check_openapi_compat(prev, curr, release_version="1.0.0")
        assert any(
            f.kind == "security_tightened" and "/health" in f.location for f in at_v1.blocking
        )


@pytest.mark.unit
class TestReleaseChecklistAndDocsReferenceBaselines:
    """Release checklist names who refreshes baselines; contracts README documents them."""

    def test_release_checklist_names_baseline_refresh_owner_and_command(self) -> None:
        text = RELEASE_CHECKLIST.read_text(encoding="utf-8")
        assert "schema.prev.json" in text
        assert "openapi.prev.yaml" in text
        assert "fleet-openapi.prev.yaml" in text
        assert "contract_compat.py --refresh-baseline" in text

    def test_contracts_readme_documents_previous_release_baseline(self) -> None:
        text = CONTRACTS_README.read_text(encoding="utf-8")
        assert "schema.prev.json" in text
