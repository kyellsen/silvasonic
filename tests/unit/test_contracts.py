"""Unit tests for cross-language JSON Schema contracts (ADR-0042).

Verifies that:
1. Checked-in schemas under ``contracts/<name>/schema.json`` match
   ``scripts/export_contracts.py`` with zero drift and are valid Draft 2020-12
   JSON Schemas.
2. Every ``valid_*.json`` example passes both JSON Schema validation and its
   source Pydantic model, and every ``invalid_*.json`` example fails both
   with a single isolated fault.
3. Every contract enforces B-2 tolerant reading (major version field, no
   ``additionalProperties: false`` outside the closed ``DeviceSelector`` union,
   and passing unknown top-level and nested field fixtures).
4. Shared vector files (``device_identity_vectors.json`` and
   ``segment_name_vectors.json``) match the actual Python implementations.
5. The ``fleet-report`` contract schema agrees with the Station API's
   ``StationStatus`` Pydantic model, ``docs/api/openapi.yaml``,
   ``docs/api/fleet-openapi.yaml``, and ``web/src/lib/api/fleet-schema.d.ts``.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args
from uuid import UUID

import export_contracts
import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012
from silvasonic.api.activity import activity_from_beat, clock_synced
from silvasonic.api.heartbeats import Heartbeats
from silvasonic.api.station_status import controller_component
from silvasonic.controller.device_scanner import DeviceInfo
from silvasonic.core.heartbeat import HeartbeatPublisher
from silvasonic.core.runtime_status import StatusFileWriter, status_dir_name
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.fleet import FLEET_PROTOCOL_VERSION, StationReport
from silvasonic.core.schemas.microphones import AudioConfig, ProcessingConfig, StreamConfig
from silvasonic.core.schemas.recorder import (
    INSTANCE_ID_PATTERN,
    AlsaDeviceSelector,
    RecorderAudioConfig,
    RecorderConfig,
    RecorderProcessingConfig,
    RecorderStreamConfig,
)
from silvasonic.core.schemas.release import (
    RELEASE_VERSION_PATTERN,
    SEMVER_PATTERN,
    ArtifactKind,
    ModelAsset,
    ReleaseArtifact,
    ReleaseManifest,
)
from silvasonic.core.schemas.segment_journal import (
    SEGMENT_FILENAME_PATTERN,
    SEGMENT_NAME_PATTERN,
    SegmentJournalEntry,
)
from silvasonic.core.schemas.status import (
    HeartbeatPayload,
    RecorderStatus,
    RecorderStatusReason,
)
from silvasonic.processor.indexer import is_clock_synced, parse_timestamp

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS_DIR = ROOT / "contracts"
STATION_OPENAPI = ROOT / "docs" / "api" / "openapi.yaml"
FLEET_OPENAPI = ROOT / "docs" / "api" / "fleet-openapi.yaml"
FLEET_WEB_SCHEMA = ROOT / "web" / "src" / "lib" / "api" / "fleet-schema.d.ts"

#: Minimum number of valid and invalid fixtures required per contract (ADR-0042).
MIN_EXAMPLES_PER_POLARITY = 2

#: Shared parser/formatter vector files permitted beside valid_/invalid_ examples.
KNOWN_VECTOR_FILES: frozenset[tuple[str, str]] = frozenset(
    {
        ("recorder-config", "device_identity_vectors.json"),
        ("segment-journal", "segment_name_vectors.json"),
        ("network-helper", "wire_vectors.json"),
        ("update-channel", "rollout_vectors.json"),
    }
)

#: Major version field name required per contract document (B-2).
CONTRACT_VERSION_FIELDS: dict[str, str] = {
    "recorder-config": "contract_version",
    "service-status": "contract_version",
    "segment-journal": "v",
    "release-manifest": "contract_version",
    "fleet-report": "protocol_version",
    "migration-journal": "contract_version",
    "slot-bundle": "contract_version",
    "network-helper": "v",
    "update-channel": "contract_version",
}

#: Only subschemas allowed to set ``additionalProperties: false`` (B-2 closed unions
#: and network-helper wire request models that refuse unknown arguments per ADR-0048).
ALLOWED_CLOSED_SUBSCHEMAS: dict[str, set[str]] = {
    "recorder-config": {
        "$defs.AlsaDeviceSelector",
        "$defs.UsbPortSelector",
        "$defs.UsbSerialSelector",
    },
    "network-helper": {
        "$defs.AddNetworkArgs",
        "$defs.AddNetworkRequest",
        "$defs.ConnectArgs",
        "$defs.ConnectRequest",
        "$defs.ListNetworksRequest",
        "$defs.NoArgs",
        "$defs.RemoveNetworkArgs",
        "$defs.RemoveNetworkRequest",
        "$defs.ScanRequest",
        "$defs.StatusRequest",
        "$defs.UpdateNetworkArgs",
        "$defs.UpdateNetworkRequest",
        "$defs.UpdateWifiArgs",
        "$defs.UpdateWifiRequest",
    },
}


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _example_cases() -> list[tuple[export_contracts.ContractSpec, Path, bool]]:
    cases: list[tuple[export_contracts.ContractSpec, Path, bool]] = []
    for spec in export_contracts.CONTRACTS:
        examples_dir = CONTRACTS_DIR / spec.name / "examples"
        for path in sorted(examples_dir.glob("*.json")):
            if (spec.name, path.name) in KNOWN_VECTOR_FILES:
                continue
            if path.name.startswith("valid_"):
                cases.append((spec, path, True))
            elif path.name.startswith("invalid_"):
                cases.append((spec, path, False))
            else:
                msg = (
                    "Unexpected example filename (must start with valid_, invalid_, "
                    f"or be registered in KNOWN_VECTOR_FILES): {path}"
                )
                raise AssertionError(msg)
    return cases


EXAMPLE_CASES = _example_cases()


_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})$"
)


def _build_format_checker() -> FormatChecker:
    """Build a Draft 2020-12 FormatChecker with explicit RFC 3339 date-time and UUID checks."""
    checker = FormatChecker()

    @checker.checks("date-time", ValueError)
    def _check_date_time(value: object) -> bool:
        if not isinstance(value, str):
            return True
        if not _RFC3339_RE.match(value):
            return False
        parsed = datetime.fromisoformat(value)
        return parsed.tzinfo is not None

    @checker.checks("uuid", ValueError)
    def _check_uuid(value: object) -> bool:
        if not isinstance(value, str):
            return True
        UUID(value)
        return True

    return checker


_FORMAT_CHECKER = _build_format_checker()


def _schema_validator(schema: dict[str, Any]) -> Any:
    return Draft202012Validator(schema, format_checker=_FORMAT_CHECKER)


def _find_forbidden_additional_properties(node: Any, prefix: str = "") -> list[str]:
    """Return dotted JSON paths where ``additionalProperties: false`` appears."""
    hits: list[str] = []
    if isinstance(node, dict):
        if node.get("additionalProperties") is False:
            hits.append(prefix or "<root>")
        for key, value in node.items():
            child = f"{prefix}.{key}" if prefix else key
            hits.extend(_find_forbidden_additional_properties(value, child))
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            hits.extend(_find_forbidden_additional_properties(item, f"{prefix}[{idx}]"))
    return hits


def _find_dropped_nested_keys(raw: Any, dumped: Any, prefix: str = "") -> list[str]:
    """Return dotted paths of nested keys present in ``raw`` but dropped from ``dumped``."""
    dropped: list[str] = []
    if isinstance(raw, dict) and isinstance(dumped, dict):
        for key, value in raw.items():
            child = f"{prefix}.{key}" if prefix else key
            if key not in dumped:
                if prefix:
                    dropped.append(child)
            else:
                dropped.extend(_find_dropped_nested_keys(value, dumped[key], child))
    elif isinstance(raw, list) and isinstance(dumped, list):
        for idx, (raw_item, dumped_item) in enumerate(zip(raw, dumped, strict=False)):
            dropped.extend(_find_dropped_nested_keys(raw_item, dumped_item, f"{prefix}[{idx}]"))
    return dropped


def _station_status_openapi_validator(station_openapi: dict[str, Any]) -> Any:
    registry = Registry().with_resource(
        "openapi.yaml",
        Resource.from_contents(station_openapi, default_specification=DRAFT202012),
    )
    return Draft202012Validator(
        {"$ref": "openapi.yaml#/components/schemas/StationStatus"},
        registry=registry,
        format_checker=_FORMAT_CHECKER,
    )


def _fleet_report_openapi_validator(station_openapi: dict[str, Any]) -> Any:
    fleet_openapi = yaml.safe_load(FLEET_OPENAPI.read_text(encoding="utf-8"))
    registry = (
        Registry()
        .with_resource(
            "openapi.yaml",
            Resource.from_contents(station_openapi, default_specification=DRAFT202012),
        )
        .with_resource(
            "fleet-openapi.yaml",
            Resource.from_contents(fleet_openapi, default_specification=DRAFT202012),
        )
    )
    return Draft202012Validator(
        {"$ref": "fleet-openapi.yaml#/components/schemas/StationReport"},
        registry=registry,
        format_checker=_FORMAT_CHECKER,
    )


@pytest.mark.unit
class TestContractExport:
    """Checked-in JSON Schemas stay in lockstep with packages/core Pydantic models."""

    def test_export_is_up_to_date(self) -> None:
        drifted = export_contracts.export_contracts(CONTRACTS_DIR, check=True)
        assert drifted == [], "Contract schemas drifted:\n" + "\n".join(drifted)

    def test_cli_check_passes_for_checked_in_contracts(self) -> None:
        assert export_contracts.main(["--check", "--contracts-dir", str(CONTRACTS_DIR)]) == 0

    def test_cli_detects_drift_and_regenerates(self, tmp_path: Path) -> None:
        assert export_contracts.main(["--contracts-dir", str(tmp_path)]) == 0
        assert export_contracts.main(["--check", "--contracts-dir", str(tmp_path)]) == 0

        first = export_contracts.CONTRACTS[0]
        target = export_contracts.schema_path(first, tmp_path)
        target.write_text('{"drifted": true}\n', encoding="utf-8")

        assert export_contracts.main(["--check", "--contracts-dir", str(tmp_path)]) == 1
        assert export_contracts.main(["--contracts-dir", str(tmp_path)]) == 0
        assert export_contracts.main(["--check", "--contracts-dir", str(tmp_path)]) == 0

    def test_no_unregistered_contract_directories(self) -> None:
        on_disk = sorted(
            path.parent.name for path in CONTRACTS_DIR.glob("*/schema.json") if path.is_file()
        )
        registered = sorted(spec.name for spec in export_contracts.CONTRACTS)
        assert on_disk == registered

    @pytest.mark.parametrize("spec", export_contracts.CONTRACTS, ids=lambda s: s.name)
    def test_schema_is_valid_draft_2020_12_and_has_docs_and_examples(
        self, spec: export_contracts.ContractSpec
    ) -> None:
        path = export_contracts.schema_path(spec, CONTRACTS_DIR)
        schema = _load_json(path)
        Draft202012Validator.check_schema(schema)
        assert schema["$schema"] == export_contracts.JSON_SCHEMA_DRAFT
        assert schema["x-contract-name"] == spec.name
        assert schema["x-contract-version"] == spec.version
        assert (ROOT / spec.prose_doc).is_file(), f"Missing prose spec: {spec.prose_doc}"

        examples_dir = CONTRACTS_DIR / spec.name / "examples"
        valids = sorted(examples_dir.glob("valid_*.json"))
        invalids = sorted(examples_dir.glob("invalid_*.json"))
        assert len(valids) >= MIN_EXAMPLES_PER_POLARITY
        assert len(invalids) >= MIN_EXAMPLES_PER_POLARITY


@pytest.mark.unit
class TestContractExamples:
    """Every example validates or fails consistently across JSON Schema and Pydantic."""

    @pytest.mark.parametrize(
        ("spec", "example_path", "expected_valid"),
        EXAMPLE_CASES,
        ids=lambda item: item.name if isinstance(item, Path) else str(item),
    )
    def test_example_matches_schema_and_model(
        self,
        spec: export_contracts.ContractSpec,
        example_path: Path,
        expected_valid: bool,
    ) -> None:
        schema = _load_json(export_contracts.schema_path(spec, CONTRACTS_DIR))
        payload = _load_json(example_path)
        errors = list(_schema_validator(schema).iter_errors(payload))

        if expected_valid:
            assert errors == [], (
                f"{example_path} should be valid against {spec.name}/schema.json, "
                f"got: {[e.message for e in errors]}"
            )
            spec.model.model_validate(payload)
        else:
            assert errors != [], (
                f"{example_path} should fail validation against {spec.name}/schema.json"
            )
            with pytest.raises(ValidationError):
                spec.model.model_validate(payload)


@pytest.mark.unit
class TestTolerantReadingAndVersioning:
    """Ruling B-2: major version field, tolerant unknown fields, no forbidden extras."""

    @pytest.mark.parametrize("spec", export_contracts.CONTRACTS, ids=lambda s: s.name)
    def test_contract_has_major_version_field_with_default_one(
        self, spec: export_contracts.ContractSpec
    ) -> None:
        schema = _load_json(export_contracts.schema_path(spec, CONTRACTS_DIR))
        field_name = CONTRACT_VERSION_FIELDS[spec.name]
        prop = schema["properties"][field_name]
        assert prop["type"] == "integer"
        assert prop["minimum"] == 1
        assert prop["default"] == 1
        assert field_name not in schema.get("required", [])

    @pytest.mark.parametrize("spec", export_contracts.CONTRACTS, ids=lambda s: s.name)
    def test_no_forbidden_extras_outside_device_selector_union(
        self, spec: export_contracts.ContractSpec
    ) -> None:
        schema = _load_json(export_contracts.schema_path(spec, CONTRACTS_DIR))
        found = set(_find_forbidden_additional_properties(schema))
        allowed = ALLOWED_CLOSED_SUBSCHEMAS.get(spec.name, set())
        assert found == allowed, (
            f"{spec.name} unexpected additionalProperties:false at {found} (allowed: {allowed})"
        )

    @pytest.mark.parametrize("spec", export_contracts.CONTRACTS, ids=lambda s: s.name)
    def test_unknown_top_level_and_nested_examples_pass_schema_and_model(
        self, spec: export_contracts.ContractSpec
    ) -> None:
        schema = _load_json(export_contracts.schema_path(spec, CONTRACTS_DIR))
        validator = _schema_validator(schema)
        top_props = set(schema["properties"])

        top_fixture = CONTRACTS_DIR / spec.name / "examples" / "valid_unknown_top_level_field.json"
        assert top_fixture.is_file(), f"Missing B-2 fixture: {top_fixture}"
        top_payload = _load_json(top_fixture)
        assert list(validator.iter_errors(top_payload)) == [], (
            f"{top_fixture} must be accepted by {spec.name}/schema.json"
        )
        top_model = spec.model.model_validate(top_payload)
        top_dumped = top_model.model_dump(mode="json")
        unknown_top = set(top_payload) - top_props
        assert unknown_top, (
            f"{top_fixture.name} must contain at least one key absent from schema['properties']"
        )
        assert unknown_top.isdisjoint(top_dumped), (
            f"{top_fixture.name} unknown top-level keys {unknown_top} were not ignored by Pydantic"
        )

        nested_fixture = CONTRACTS_DIR / spec.name / "examples" / "valid_unknown_nested_field.json"
        assert nested_fixture.is_file(), f"Missing B-2 fixture: {nested_fixture}"
        nested_payload = _load_json(nested_fixture)
        assert list(validator.iter_errors(nested_payload)) == [], (
            f"{nested_fixture} must be accepted by {spec.name}/schema.json"
        )
        nested_model = spec.model.model_validate(nested_payload)
        nested_dumped = nested_model.model_dump(mode="json")
        assert set(nested_payload) <= top_props, (
            f"{nested_fixture.name} should isolate nested unknown keys (no unknown top-level keys)"
        )
        dropped_nested = _find_dropped_nested_keys(nested_payload, nested_dumped)
        assert dropped_nested, (
            f"{nested_fixture.name} must contain at least one nested key dropped by Pydantic"
        )

    def test_dropped_nested_key_detector_reports_empty_for_clean_payload(self) -> None:
        clean = _load_json(
            CONTRACTS_DIR / "recorder-config" / "examples" / "valid_minimal_alsa.json"
        )
        dumped = RecorderConfig.model_validate(clean).model_dump(mode="json")
        assert _find_dropped_nested_keys(clean, dumped) == []


@pytest.fixture(scope="module")
def fleet_schema() -> dict[str, Any]:
    loaded: dict[str, Any] = _load_json(CONTRACTS_DIR / "fleet-report" / "schema.json")
    return loaded


@pytest.fixture(scope="module")
def station_openapi() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(STATION_OPENAPI.read_text(encoding="utf-8"))
    return loaded


@pytest.mark.unit
class TestFleetReportSharesStationApiStatus:
    """The fleet-report contract reuses the Station API status schema verbatim."""

    def test_station_status_definition_matches_station_api_model(
        self, fleet_schema: dict[str, Any]
    ) -> None:
        api_status_schema = v1.StationStatus.model_json_schema(mode="validation")
        fleet_defs = fleet_schema["$defs"]
        fleet_status = fleet_defs["StationStatus"]

        assert fleet_status["properties"] == api_status_schema["properties"]
        assert fleet_status["required"] == api_status_schema["required"]

        for def_name, api_def in api_status_schema.get("$defs", {}).items():
            assert def_name in fleet_defs, f"Missing shared $def {def_name} in fleet-report"
            assert fleet_defs[def_name] == api_def

    @pytest.mark.parametrize(
        ("def_name", "api_model"),
        [
            ("Station", v1.Station),
            ("StationStatus", v1.StationStatus),
            ("Microphone", v1.Microphone),
            ("Storage", v1.Storage),
            ("DetectionTimeline", v1.DetectionTimeline),
            ("Alert", v1.Alert),
        ],
    )
    def test_all_embedded_station_models_match_station_api(
        self,
        fleet_schema: dict[str, Any],
        def_name: str,
        api_model: type[BaseModel],
    ) -> None:
        api_schema = api_model.model_json_schema(mode="validation")
        fleet_def = fleet_schema["$defs"][def_name]
        assert fleet_def["properties"] == api_schema["properties"]
        assert fleet_def["required"] == api_schema["required"]

    def test_station_status_matches_station_openapi_contract(
        self, fleet_schema: dict[str, Any], station_openapi: dict[str, Any]
    ) -> None:
        fleet_status = fleet_schema["$defs"]["StationStatus"]
        openapi_status = station_openapi["components"]["schemas"]["StationStatus"]
        assert set(fleet_status["properties"]) == set(openapi_status["properties"])
        # StationStatus is a response schema whose Pydantic model always emits
        # optional ``sync``; every field required by OpenAPI must be required here.
        assert set(openapi_status["required"]) <= set(fleet_status["required"])

    def test_fleet_example_status_validates_against_station_api_and_openapi(
        self, station_openapi: dict[str, Any]
    ) -> None:
        openapi_validator = _station_status_openapi_validator(station_openapi)

        checked_any = False
        for path in sorted((CONTRACTS_DIR / "fleet-report" / "examples").glob("valid_*.json")):
            payload = _load_json(path)
            if payload.get("status") is not None:
                checked_any = True
                status = payload["status"]
                v1.StationStatus.model_validate(status)
                assert list(openapi_validator.iter_errors(status)) == []
        assert checked_any, "Expected at least one valid fleet-report example with non-null status"

    def test_fleet_examples_and_frozen_fixtures_match_fleet_openapi_contract(
        self, fleet_schema: dict[str, Any], station_openapi: dict[str, Any]
    ) -> None:
        openapi_validator = _fleet_report_openapi_validator(station_openapi)
        examples_dir = CONTRACTS_DIR / "fleet-report" / "examples"
        for path in sorted(examples_dir.glob("valid_*.json")):
            errors = list(openapi_validator.iter_errors(_load_json(path)))
            assert errors == [], (
                f"{path.name} failed docs/api/fleet-openapi.yaml StationReport: "
                f"{[e.message for e in errors]}"
            )
        for path in sorted(examples_dir.glob("invalid_*.json")):
            errors = list(openapi_validator.iter_errors(_load_json(path)))
            assert len(errors) == 1, (
                f"{path.name} expected 1 fleet-openapi.yaml error, got {len(errors)}: "
                f"{[e.message for e in errors]}"
            )

        frozen_dir = ROOT / "central" / "fleet" / "tests" / "fixtures" / "reports"
        frozen_files = sorted(frozen_dir.glob("*.json"))
        assert frozen_files, f"Expected frozen fleet report fixtures under {frozen_dir}"
        contract_validator = _schema_validator(fleet_schema)
        for fixture in frozen_files:
            payload = _load_json(fixture)
            assert list(contract_validator.iter_errors(payload)) == [], (
                f"Frozen report fixture {fixture.name} failed fleet-report contract"
            )
            StationReport.model_validate(payload)

    def test_omitted_protocol_version_defaults_to_current_v1(self) -> None:
        legacy = _load_json(
            CONTRACTS_DIR
            / "fleet-report"
            / "examples"
            / "valid_legacy_omitted_protocol_version.json"
        )
        assert "protocol_version" not in legacy
        parsed = StationReport.model_validate(legacy)
        assert parsed.protocol_version == FLEET_PROTOCOL_VERSION


@pytest.mark.unit
class TestFleetOpenApiWebTypesSync:
    """Generated web TypeScript types stay aligned with docs/api/fleet-openapi.yaml (F1)."""

    def test_optional_station_report_properties_omit_openapi_default(self) -> None:
        fleet_openapi = yaml.safe_load(FLEET_OPENAPI.read_text(encoding="utf-8"))
        report_schema = fleet_openapi["components"]["schemas"]["StationReport"]
        openapi_props: dict[str, Any] = report_schema["properties"]
        openapi_required = set(report_schema.get("required", ()))

        # Optional properties in OpenAPI must not carry `default` because
        # openapi-typescript@7.13.0 (defaultNonNullable: true) emits them as
        # non-optional TypeScript fields, breaking callers such as web/e2e/fleet.ts.
        for name, prop in openapi_props.items():
            if name not in openapi_required:
                assert "default" not in prop, (
                    f"Optional StationReport.{name} in fleet-openapi.yaml must omit `default` "
                    "so openapi-typescript keeps the generated TypeScript property optional"
                )

    def test_fleet_schema_d_ts_matches_station_report_properties(self) -> None:
        fleet_openapi = yaml.safe_load(FLEET_OPENAPI.read_text(encoding="utf-8"))
        report_schema = fleet_openapi["components"]["schemas"]["StationReport"]
        openapi_props: dict[str, Any] = report_schema["properties"]
        openapi_required = set(report_schema.get("required", ()))

        ts_text = FLEET_WEB_SCHEMA.read_text(encoding="utf-8")
        match = re.search(
            r"(?ms)^ {8}StationReport: \{\n(?P<body>.*?)\n {8}\};",
            ts_text,
        )
        assert match is not None, "StationReport interface block not found in fleet-schema.d.ts"
        body = match.group("body")

        ts_props: list[tuple[str, bool, str]] = []
        for line in body.splitlines():
            prop_match = re.match(r"^ {12}([a-z_]+)(\??):\s+(.+);$", line)
            if prop_match is not None:
                ts_props.append(
                    (prop_match.group(1), prop_match.group(2) == "?", prop_match.group(3))
                )

        assert [name for name, _, _ in ts_props] == list(openapi_props), (
            "StationReport properties in web/src/lib/api/fleet-schema.d.ts drifted from "
            "docs/api/fleet-openapi.yaml"
        )
        for name, is_optional, _ts_type in ts_props:
            assert is_optional == (name not in openapi_required), (
                f"StationReport.{name} optionality mismatch in fleet-schema.d.ts"
            )

        proto_desc = openapi_props["protocol_version"]["description"]
        expected_block = (
            f"            /** @description {proto_desc} */\n            protocol_version?: number;"
        )
        assert expected_block in body


@pytest.mark.unit
class TestServiceStatusRuntimeAlignment:
    """service-status contract: typed RecorderStatus (B-5) and legacy runtime compatibility."""

    def test_typed_recorder_status_schema_and_examples(self) -> None:
        schema = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")
        assert "RecorderStatus" in schema["$defs"]
        rec_props = schema["$defs"]["RecorderStatus"]["properties"]
        for forbidden in (
            "watchdog_restarts",
            "watchdog_max_restarts",
            "watchdog_giving_up",
            "watchdog_last_failure",
            "oom_score_adj",
        ):
            assert forbidden not in rec_props
            assert forbidden not in RecorderStatus.model_fields

        required_reasons = {
            "no_config",
            "config_rejected",
            "device_missing",
            "device_busy",
            "capture_failed",
            "stall",
            "config_changed",
            "signal",
            "crashed",
        }
        assert required_reasons <= set(get_args(RecorderStatusReason))

        recording_raw = _load_json(
            CONTRACTS_DIR / "service-status" / "examples" / "valid_recorder_recording.json"
        )
        beat = HeartbeatPayload.model_validate(recording_raw)
        assert beat.version == "0.13.0+01234567"
        assert beat.recorder is not None
        assert beat.recorder.state == "recording"
        assert beat.recorder.start_count == 1
        assert beat.recorder.segments_promoted == 420
        assert beat.recorder.clock_synchronized is True
        assert beat.health["status"] == "ok"
        assert beat.health.get("live") is True

        stopped_raw = _load_json(
            CONTRACTS_DIR / "service-status" / "examples" / "valid_recorder_stopped.json"
        )
        stopped_beat = HeartbeatPayload.model_validate(stopped_raw)
        assert stopped_beat.recorder is not None
        assert stopped_beat.recorder.state == "stopped"
        assert stopped_beat.recorder.reason == "signal"

        for reason in ("no_config", "config_rejected", "device_missing", "device_busy"):
            standby_path = (
                CONTRACTS_DIR
                / "service-status"
                / "examples"
                / f"valid_recorder_standby_{reason}.json"
            )
            assert standby_path.is_file(), f"Missing standby example for reason {reason}"
            standby_beat = HeartbeatPayload.model_validate(_load_json(standby_path))
            assert standby_beat.recorder is not None
            assert standby_beat.recorder.state == "standby"
            assert standby_beat.recorder.reason == reason

    def test_recorder_status_versions_match_b5a_release_identifier_and_dev_format(self) -> None:
        semver_re = re.compile(SEMVER_PATTERN)
        manifest_dir = CONTRACTS_DIR / "release-manifest" / "examples"
        for manifest_path in sorted(manifest_dir.glob("valid_*.json")):
            manifest = _load_json(manifest_path)
            assert "+" not in manifest["version"], (
                f"{manifest_path.name} version must omit '+build' metadata so "
                "'<version>+<short_sha>' forms valid SemVer (B-5a)"
            )
            release_id = f"{manifest['version']}+{manifest['commit'][:8]}"
            assert semver_re.fullmatch(release_id) is not None, manifest_path.name

        aarch64_manifest = _load_json(manifest_dir / "valid_aarch64_release.json")
        expected_release_version = f"{aarch64_manifest['version']}+{aarch64_manifest['commit'][:8]}"

        status_dir = CONTRACTS_DIR / "service-status" / "examples"
        status_schema = _load_json(CONTRACTS_DIR / "service-status" / "schema.json")
        status_validator = _schema_validator(status_schema)

        recorder_examples = sorted(status_dir.glob("valid_recorder_*.json"))
        assert recorder_examples
        for path in recorder_examples:
            payload = _load_json(path)
            assert payload.get("version") == expected_release_version, (
                f"{path.name} version {payload.get('version')!r} must match canonical B-5a "
                f"release identifier {expected_release_version!r}"
            )

        # B-5a: local builds without SILVASONIC_RELEASE_VERSION report '<crate>-dev'.
        dev_payload = _load_json(status_dir / "valid_recorder_standby_no_config.json")
        dev_payload["version"] = "0.13.0-dev"
        assert semver_re.fullmatch(dev_payload["version"]) is not None
        assert list(status_validator.iter_errors(dev_payload)) == []
        assert HeartbeatPayload.model_validate(dev_payload).version == "0.13.0-dev"

    def test_legacy_python_recorder_heartbeat_without_typed_block_is_not_recording(self) -> None:
        legacy_beat = HeartbeatPayload(
            service="recorder",
            instance_id="0869-0389-00000000CAFE",
            timestamp=1798785000.0,
            health={"status": "ok", "live": True, "components": {}},
            activity="recording",
            meta={
                "recording": {
                    "active": True,
                    "segments_promoted": 42,
                    "watchdog_restarts": 1,
                    "watchdog_max_restarts": 5,
                    "clock_synchronized": True,
                }
            },
        )
        activity = activity_from_beat(legacy_beat, last_segment_at=None)
        assert activity.state == "failed"
        assert activity.segment_count is None
        assert activity.restart_count is None
        assert activity.failure_reason == "no_heartbeat"
        beats = Heartbeats(available=True, by_instance={legacy_beat.instance_id: legacy_beat})
        assert clock_synced(beats) is None

    def test_valid_controller_example_matches_station_api_status(self) -> None:
        raw = _load_json(
            CONTRACTS_DIR
            / "service-status"
            / "examples"
            / "valid_controller_with_host_resources.json"
        )
        beat = HeartbeatPayload.model_validate(raw)

        beats = Heartbeats(available=True, by_instance={beat.instance_id: beat})
        comp = controller_component(beats, datetime.now(UTC))
        assert comp.kind == "orchestration"
        assert comp.state == "running"
        assert comp.message == "running"

        assert beat.health["status"] in ("ok", "error")
        assert beat.health.get("live") is True
        for name, entry in beat.health.get("components", {}).items():
            assert isinstance(entry.get("required"), bool), (
                f"health.components.{name} must include boolean 'required' (HealthMonitor)"
            )

    def test_heartbeat_payload_accepts_unsanitized_usb_serial_device_id(
        self, tmp_path: Path
    ) -> None:
        device = DeviceInfo(
            alsa_card_index=1,
            alsa_name="UltraMic",
            alsa_device="hw:1,0",
            usb_vendor_id="0869",
            usb_product_id="0389",
            usb_serial="SN:00 12",
        )
        assert StatusFileWriter.for_instance(tmp_path, device.stable_device_id) is None

        publisher = HeartbeatPublisher(None, "recorder", instance_id=device.stable_device_id)
        payload = publisher._build_payload({})
        assert payload.instance_id == "0869-0389-SN:00 12"

    @pytest.mark.parametrize("bad_float", [float("nan"), float("inf"), float("-inf")])
    @pytest.mark.parametrize("field_name", ["timestamp", "interval_s"])
    def test_heartbeat_payload_rejects_non_finite_floats(
        self, field_name: str, bad_float: float
    ) -> None:
        payload: dict[str, Any] = {
            "service": "recorder",
            "instance_id": "0869-0389-00000000CAFE",
            "timestamp": 1798785000.0,
            "health": {"status": "ok", "live": True, "components": {}},
            "activity": "recording",
            "meta": {},
            "interval_s": 10.0,
        }
        payload[field_name] = bad_float
        with pytest.raises(ValidationError):
            HeartbeatPayload.model_validate(payload)


@pytest.mark.unit
class TestContractVectors:
    """Shared device-identity (B-4) and segment-name (B-7) vectors match Python code."""

    def test_device_identity_vectors_match_scanner_and_pattern(self) -> None:
        vectors_doc = _load_json(
            CONTRACTS_DIR / "recorder-config" / "examples" / "device_identity_vectors.json"
        )
        assert vectors_doc["instance_id_pattern"] == INSTANCE_ID_PATTERN
        pattern = re.compile(INSTANCE_ID_PATTERN)
        vectors = vectors_doc["vectors"]
        assert len(vectors) >= 5

        has_serial_fails_alone_candidate_passes = False
        has_serial_passes_alone_candidate_fails = False

        for case in vectors:
            serial = case["usb_serial"] or None
            vendor = case["usb_vendor_id"]
            product = case["usb_product_id"]
            bus_path = case["usb_bus_path"]

            if case["expected_accepted"]:
                assert vendor and product
                info = DeviceInfo(
                    alsa_card_index=0,
                    alsa_name="Synthetic",
                    alsa_device="hw:0,0",
                    usb_vendor_id=vendor,
                    usb_product_id=product,
                    usb_serial=serial,
                    usb_bus_path=bus_path,
                )
                instance_id = info.stable_device_id
                assert instance_id == case["expected_instance_id"], case["name"]
                assert pattern.fullmatch(instance_id) is not None, case["name"]
                assert status_dir_name(instance_id) == instance_id, case["name"]
                if serial is not None and pattern.fullmatch(serial) is None:
                    has_serial_fails_alone_candidate_passes = True
            else:
                assert case["expected_instance_id"] is None, case["name"]
                if vendor and product and serial:
                    candidate = f"{vendor}-{product}-{serial}"
                    assert pattern.fullmatch(candidate) is None, case["name"]
                    assert status_dir_name(candidate) is None, case["name"]
                    if pattern.fullmatch(serial) is not None:
                        has_serial_passes_alone_candidate_fails = True
                else:
                    assert not (vendor and product), case["name"]

        assert has_serial_fails_alone_candidate_passes, (
            "device_identity_vectors.json must include an accepted vector whose serial alone "
            "fails INSTANCE_ID_PATTERN (e.g. leading punctuation) while the full candidate passes"
        )
        assert has_serial_passes_alone_candidate_fails, (
            "device_identity_vectors.json must include a rejected vector whose serial alone "
            "matches INSTANCE_ID_PATTERN while the full candidate exceeds 128 chars"
        )

    def test_segment_name_vectors_match_contract_and_python_parsers(self) -> None:
        vectors_doc = _load_json(
            CONTRACTS_DIR / "segment-journal" / "examples" / "segment_name_vectors.json"
        )
        assert vectors_doc["segment_pattern"] == SEGMENT_NAME_PATTERN
        assert vectors_doc["filename_pattern"] == SEGMENT_FILENAME_PATTERN

        seg_re = re.compile(SEGMENT_NAME_PATTERN)
        file_re = re.compile(SEGMENT_FILENAME_PATTERN)

        for case in vectors_doc["valid"]:
            segment = case["segment"]
            filename = case["filename"]
            assert seg_re.fullmatch(segment) is not None, case["name"]
            assert file_re.fullmatch(filename) is not None, case["name"]

            # Reconstruct canonical segment stem and filename from parsed fields.
            dt = datetime.fromisoformat(case["started_at"]).astimezone(UTC)
            ts = dt.strftime("%Y-%m-%dT%H-%M-%SZ")
            marker = "" if case["clock_synced"] else "_unsynced"
            built_segment = (
                f"{ts}_{case['duration_s']}s_{case['run_id']}_{case['sequence']:08d}{marker}"
            )
            assert built_segment == segment, case["name"]
            assert f"{built_segment}.{case['extension']}" == filename, case["name"]

            # Verify .flac and .wav vectors directly against the live Indexer parser.
            if case["extension"] in {"flac", "wav"}:
                assert parse_timestamp(filename) == dt, case["name"]
                assert is_clock_synced(filename) is case["clock_synced"], case["name"]

        for case in vectors_doc["invalid"]:
            assert seg_re.fullmatch(case["segment"]) is None, case["name"]
            assert file_re.fullmatch(case["filename"]) is None, case["name"]


@pytest.mark.unit
class TestContractHygieneAndValidation:
    """Formatting, strict date-time checks, single-fault fixtures, and regex bounds."""

    def test_contract_python_files_pass_ruff_format(self) -> None:
        ruff_bin = Path(sys.executable).parent / "ruff"
        ruff = str(ruff_bin) if ruff_bin.is_file() else shutil.which("ruff")
        assert ruff is not None, "ruff executable must be installed in the test environment"
        result = subprocess.run(
            [
                ruff,
                "format",
                "--check",
                str(ROOT / "packages/core/src/silvasonic/core/schemas"),
                str(ROOT / "scripts/export_contracts.py"),
                str(ROOT / "tests/unit/test_contracts.py"),
                str(ROOT / "tests/unit/test_adr_0042_docs.py"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, (
            f"ruff format --check failed:\n{result.stdout}{result.stderr}"
        )

    def test_schema_validator_rejects_invalid_date_time(self) -> None:
        schema = _load_json(CONTRACTS_DIR / "segment-journal" / "schema.json")
        payload = _load_json(
            CONTRACTS_DIR
            / "segment-journal"
            / "examples"
            / "valid_dual_stream_flac_first_segment.json"
        )
        payload["started_at"] = "not-a-valid-timestamp"
        errors = list(_schema_validator(schema).iter_errors(payload))
        assert errors != [], "JSON Schema validator silently accepted invalid date-time"

        bad_ts_fixture = (
            CONTRACTS_DIR / "segment-journal" / "examples" / "invalid_bad_timestamp.json"
        )
        assert bad_ts_fixture.is_file(), "Missing invalid_bad_timestamp.json fixture"

    def test_openapi_validator_rejects_invalid_date_time(
        self, station_openapi: dict[str, Any]
    ) -> None:
        validator = _station_status_openapi_validator(station_openapi)
        payload = _load_json(
            CONTRACTS_DIR / "fleet-report" / "examples" / "valid_full_two_mics.json"
        )
        status = payload["status"]
        assert isinstance(status, dict)
        status["time"] = "not-a-valid-timestamp"
        errors = list(validator.iter_errors(status))
        assert errors != [], "OpenAPI StationStatus validator silently accepted invalid date-time"

    def test_invalid_examples_are_single_fault_and_split(self) -> None:
        for spec, example_path, expected_valid in _example_cases():
            if expected_valid:
                continue
            schema = _load_json(export_contracts.schema_path(spec, CONTRACTS_DIR))
            payload = _load_json(example_path)
            errors = list(_schema_validator(schema).iter_errors(payload))
            assert len(errors) == 1, (
                f"{example_path.name} must isolate a single schema fault, got {len(errors)}: "
                f"{[e.message for e in errors]}"
            )
            with pytest.raises(ValidationError) as exc_info:
                spec.model.model_validate(payload)
            assert exc_info.value.error_count() == 1, (
                f"{example_path.name} must isolate a single Pydantic fault, "
                f"got {exc_info.value.error_count()}: {exc_info.value.errors()}"
            )

    @pytest.mark.parametrize(
        "valid_path",
        [
            "birdnet/BirdNET+_V3.0/model.onnx",
            "lib/libstdc++.so.6",
            "web/+page.js",
            ".well-known/meta.json",
            "a/..hidden/file",
        ],
    )
    def test_release_paths_accept_plus_and_dot_prefixed_names(self, valid_path: str) -> None:
        sha = "a" * 64
        artifact = ReleaseArtifact(
            path=valid_path,
            kind="other",
            size_bytes=128,
            sha256=sha,
        )
        assert artifact.path == valid_path
        model = ModelAsset(
            id="model-test",
            path=valid_path,
            source_url="https://example.invalid/model.onnx",
            size_bytes=128,
            sha256=sha,
            license="MIT",
        )
        assert model.path == valid_path

    @pytest.mark.parametrize(
        "bad_path",
        [
            "/etc/passwd",
            ".",
            "..",
            "a/../b",
            "a/./b",
            "a//b",
            "a/",
            "./file",
            "../etc/passwd",
        ],
    )
    def test_release_paths_reject_traversal_and_absolute(self, bad_path: str) -> None:
        with pytest.raises(ValidationError):
            ReleaseArtifact(
                path=bad_path,
                kind="other",
                size_bytes=128,
                sha256="a" * 64,
            )

    @pytest.mark.parametrize(
        "valid_device",
        [
            "hw:0,0",
            "hw:CARD=r0,DEV=0",
            "plughw:1,0",
            "plughw:CARD=UltraMic,DEV=0",
            "dsnoop:CARD=USB,DEV=0",
            "sysdefault:CARD=UltraMic",
            "default",
        ],
    )
    def test_alsa_device_selector_accepts_named_cards_and_plugins(self, valid_device: str) -> None:
        sel = AlsaDeviceSelector(kind="alsa", alsa_device=valid_device)
        assert sel.alsa_device == valid_device

    @pytest.mark.parametrize("bad_device", ["", "hw:0,0;rm -rf /", "hw:0 0", "bogus:0,0"])
    def test_alsa_device_selector_rejects_malformed_strings(self, bad_device: str) -> None:
        with pytest.raises(ValidationError):
            AlsaDeviceSelector(kind="alsa", alsa_device=bad_device)


@pytest.mark.unit
class TestSchemaBoundaryInvariants:
    """Contract invariants for B-1, B-4, B-7, B-8, and A-1/A-7."""

    def test_recorder_config_is_standalone_and_requires_output_format(self) -> None:
        assert RecorderConfig.model_fields["audio"].annotation is RecorderAudioConfig
        assert RecorderConfig.model_fields["processing"].annotation is RecorderProcessingConfig
        assert RecorderConfig.model_fields["stream"].annotation is RecorderStreamConfig
        assert RecorderAudioConfig is not AudioConfig
        assert RecorderProcessingConfig is not ProcessingConfig
        assert RecorderStreamConfig is not StreamConfig

        assert "match" not in RecorderAudioConfig.model_fields
        assert "live_stream_enabled" not in RecorderStreamConfig.model_fields
        assert "chunk_frames" not in RecorderProcessingConfig.model_fields
        assert "highpass_filter_hz" not in RecorderProcessingConfig.model_fields
        for removed in ("watchdog_stall_timeout_s", "log_startup_s", "log_summary_interval_s"):
            assert removed not in RecorderConfig.model_fields

        # B-1: output_format is required and carries no default.
        assert RecorderConfig.model_fields["output_format"].is_required()
        schema = _load_json(CONTRACTS_DIR / "recorder-config" / "schema.json")
        assert "output_format" in schema["required"]
        assert "default" not in schema["properties"]["output_format"]

    def test_recorder_config_stall_timeout_bounds_and_default(self) -> None:
        schema = _load_json(CONTRACTS_DIR / "recorder-config" / "schema.json")
        base = _load_json(
            CONTRACTS_DIR / "recorder-config" / "examples" / "valid_minimal_alsa.json"
        )
        assert "stall_timeout_s" not in base
        assert RecorderConfig.model_validate(base).stall_timeout_s == 10.0

        for ok_timeout in (5.0, 10.0, 30.0):
            payload = {**base, "stall_timeout_s": ok_timeout}
            assert list(_schema_validator(schema).iter_errors(payload)) == []
            assert RecorderConfig.model_validate(payload).stall_timeout_s == ok_timeout

        for bad_timeout in (4.9, 31.0, 60.0):
            payload = {**base, "stall_timeout_s": bad_timeout}
            errors = list(_schema_validator(schema).iter_errors(payload))
            assert len(errors) == 1, f"Expected schema to reject stall_timeout_s={bad_timeout}"
            with pytest.raises(ValidationError) as exc_info:
                RecorderConfig.model_validate(payload)
            assert exc_info.value.error_count() == 1

    def test_recorder_config_rejects_raw_disabled(self) -> None:
        schema = _load_json(CONTRACTS_DIR / "recorder-config" / "schema.json")
        base = _load_json(
            CONTRACTS_DIR / "recorder-config" / "examples" / "valid_minimal_alsa.json"
        )
        payload = {**base, "stream": {"raw_enabled": False}}
        errors = list(_schema_validator(schema).iter_errors(payload))
        assert len(errors) == 1, (
            "recorder-config schema must reject stream.raw_enabled=false because ADR-0011 "
            "and segment-journal require files.raw"
        )
        with pytest.raises(ValidationError) as exc_info:
            RecorderConfig.model_validate(payload)
        assert exc_info.value.error_count() == 1

        invalid_fixture = (
            CONTRACTS_DIR / "recorder-config" / "examples" / "invalid_raw_disabled.json"
        )
        assert invalid_fixture.is_file(), "Missing invalid_raw_disabled.json fixture"

    @pytest.mark.parametrize("duration_s", [60, 120, 600])
    def test_recorder_config_has_no_segment_duration_cap(self, duration_s: int) -> None:
        schema = _load_json(CONTRACTS_DIR / "recorder-config" / "schema.json")
        base = _load_json(
            CONTRACTS_DIR / "recorder-config" / "examples" / "valid_minimal_alsa.json"
        )
        payload = {**base, "stream": {"segment_duration_s": duration_s}}
        assert list(_schema_validator(schema).iter_errors(payload)) == []
        parsed = RecorderConfig.model_validate(payload)
        assert parsed.stream.segment_duration_s == duration_s
        assert parsed.stall_timeout_s == 10.0

    def test_segment_journal_omits_duration_s_and_float_gap(self) -> None:
        assert "duration_s" not in SegmentJournalEntry.model_fields
        assert "gap_before_s" not in SegmentJournalEntry.model_fields
        assert "frames_lost_before" in SegmentJournalEntry.model_fields
        assert "files" in SegmentJournalEntry.model_fields

    def test_release_manifest_optional_min_schema_and_no_polkit_rule(self) -> None:
        assert "polkit_rule" not in get_args(ArtifactKind)
        assert not ReleaseManifest.model_fields["min_schema_version"].is_required()
        stage1 = _load_json(
            CONTRACTS_DIR / "release-manifest" / "examples" / "valid_x86_64_rc.json"
        )
        assert "min_schema_version" not in stage1
        parsed = ReleaseManifest.model_validate(stage1)
        assert parsed.min_schema_version is None

    def test_release_manifest_rejects_unicode_digits_in_semver(self) -> None:
        assert r"\d" not in SEMVER_PATTERN, "Use ASCII [0-9] for cross-language regex parity"
        schema = _load_json(CONTRACTS_DIR / "release-manifest" / "schema.json")
        payload = _load_json(
            CONTRACTS_DIR / "release-manifest" / "examples" / "valid_aarch64_release.json"
        )
        payload["version"] = "\u0660.\u0661.\u0662"
        errors = list(_schema_validator(schema).iter_errors(payload))
        assert errors != [], "JSON Schema validator accepted Unicode digits in semver"
        with pytest.raises(ValidationError):
            ReleaseManifest.model_validate(payload)

    @pytest.mark.parametrize(
        "version_with_build",
        [
            "0.13.0+20261213",
            "0.13.0-rc.1+20261213",
            "0.13.0+01234567",
            "1.2.3-beta.1+exp.sha.5114f85",
        ],
    )
    def test_release_manifest_version_rejects_build_metadata(self, version_with_build: str) -> None:
        schema = _load_json(CONTRACTS_DIR / "release-manifest" / "schema.json")
        payload = _load_json(
            CONTRACTS_DIR / "release-manifest" / "examples" / "valid_aarch64_release.json"
        )
        payload["version"] = version_with_build

        errors = list(_schema_validator(schema).iter_errors(payload))
        assert len(errors) == 1, (
            f"release-manifest schema must reject '+build' metadata on version "
            f"{version_with_build!r} so '<version>+<short_sha>' remains valid SemVer (F1, B-5a)"
        )
        with pytest.raises(ValidationError) as exc_info:
            ReleaseManifest.model_validate(payload)
        assert exc_info.value.error_count() == 1

    def test_release_manifest_has_invalid_build_metadata_fixture(self) -> None:
        invalid_fixture = (
            CONTRACTS_DIR
            / "release-manifest"
            / "examples"
            / "invalid_version_with_build_metadata.json"
        )
        assert invalid_fixture.is_file(), (
            "Missing invalid_version_with_build_metadata.json single-fault fixture (F1)"
        )

    @pytest.mark.parametrize(
        "clean_version",
        ["0.13.0", "0.13.0-rc.1", "1.0.0", "2.1.0-alpha.0"],
    )
    def test_release_manifest_version_accepts_clean_semver_and_forms_valid_release_id(
        self, clean_version: str
    ) -> None:
        schema = _load_json(CONTRACTS_DIR / "release-manifest" / "schema.json")
        payload = _load_json(
            CONTRACTS_DIR / "release-manifest" / "examples" / "valid_aarch64_release.json"
        )
        payload["version"] = clean_version
        assert list(_schema_validator(schema).iter_errors(payload)) == []
        parsed = ReleaseManifest.model_validate(payload)
        release_id = f"{parsed.version}+{parsed.commit[:8]}"
        assert re.fullmatch(SEMVER_PATTERN, release_id) is not None

    @pytest.mark.parametrize(
        "bad_semver",
        [
            "01.0.0",
            "0.01.0",
            "0.13.00",
            "0.13.0-..",
            "0.13.0-01",
            "0.13.0-",
            "0.13.0-rc..1",
            "0.13.0+",
            "0.13.0+a..b",
        ],
    )
    def test_semver_and_release_version_patterns_reject_invalid_semver_2_0_0(
        self, bad_semver: str
    ) -> None:
        assert re.fullmatch(SEMVER_PATTERN, bad_semver) is None
        assert re.fullmatch(RELEASE_VERSION_PATTERN, bad_semver) is None

        schema = _load_json(CONTRACTS_DIR / "release-manifest" / "schema.json")
        validator = _schema_validator(schema)
        base = _load_json(
            CONTRACTS_DIR / "release-manifest" / "examples" / "valid_aarch64_release.json"
        )

        bad_ver_payload = {**base, "version": bad_semver}
        assert len(list(validator.iter_errors(bad_ver_payload))) == 1
        with pytest.raises(ValidationError) as ver_exc:
            ReleaseManifest.model_validate(bad_ver_payload)
        assert ver_exc.value.error_count() == 1

        bad_contract_payload = {
            **base,
            "contracts": {**base["contracts"], "recorder-config": bad_semver},
        }
        assert len(list(validator.iter_errors(bad_contract_payload))) == 1
        with pytest.raises(ValidationError) as contract_exc:
            ReleaseManifest.model_validate(bad_contract_payload)
        assert contract_exc.value.error_count() == 1

    @pytest.mark.parametrize(
        "valid_semver",
        [
            "0.0.0",
            "0.13.0-0",
            "0.13.0-0a",
            "0.13.0-0-1",
            "0.13.0+01234567",
            "0.13.0-rc.1+01234567",
        ],
    )
    def test_semver_pattern_accepts_valid_semver_2_0_0_edge_cases(self, valid_semver: str) -> None:
        assert re.fullmatch(SEMVER_PATTERN, valid_semver) is not None
        if "+" not in valid_semver:
            assert re.fullmatch(RELEASE_VERSION_PATTERN, valid_semver) is not None

    @pytest.mark.parametrize(
        "bad_url",
        [
            "https://example.invalid/model.onnx\nINJECTED_LINE",
            "https://example.invalid/model.onnx extra",
            "https://example.invalid/model.onnx\tfoo",
        ],
    )
    def test_model_asset_source_url_rejects_newlines_and_whitespace(self, bad_url: str) -> None:
        schema = _load_json(CONTRACTS_DIR / "release-manifest" / "schema.json")
        payload = _load_json(
            CONTRACTS_DIR / "release-manifest" / "examples" / "valid_aarch64_release.json"
        )
        payload["models"][0]["source_url"] = bad_url
        errors = list(_schema_validator(schema).iter_errors(payload))
        assert errors != [], f"JSON Schema validator accepted bad source_url: {bad_url!r}"
        with pytest.raises(ValidationError):
            ReleaseManifest.model_validate(payload)

    def test_model_asset_source_url_accepts_standard_https_url(self) -> None:
        asset = ModelAsset(
            id="model-test",
            path="birdnet/v3.0/model.onnx",
            source_url="https://example.invalid/models/v3.0/model.onnx?rev=1#sha",
            size_bytes=128,
            sha256="a" * 64,
            license="MIT",
        )
        assert asset.source_url.startswith("https://")


@pytest.mark.unit
class TestReleaseManifestV11ModelAsset:
    """release-manifest v1.1.0: additive ModelAsset archive fields and optional size_bytes."""

    def test_release_manifest_version_is_1_1_0_across_schema_and_docs(self) -> None:
        schema = _load_json(CONTRACTS_DIR / "release-manifest" / "schema.json")
        assert schema["x-contract-version"] == "1.1.0"
        assert schema["$id"].endswith("/release-manifest/v1.schema.json")

        contracts_readme = (CONTRACTS_DIR / "README.md").read_text(encoding="utf-8")
        manifest_row = next(
            line for line in contracts_readme.splitlines() if "`release-manifest`" in line
        )
        assert "`1.1.0`" in manifest_row

        prose_spec = (ROOT / "docs" / "arch" / "contracts" / "release_manifest.md").read_text(
            encoding="utf-8"
        )
        assert "**Version:** `1.1.0`" in prose_spec

    def test_model_asset_keeps_source_url_required_and_optional_size_and_archive_fields(
        self,
    ) -> None:
        schema = _load_json(CONTRACTS_DIR / "release-manifest" / "schema.json")
        model_schema = schema["$defs"]["ModelAsset"]
        required = set(model_schema["required"])
        props = set(model_schema["properties"])

        # B-2 additive compatibility: source_url and sha256 stay strictly required.
        assert "source_url" in required
        assert "sha256" in required
        assert "size_bytes" not in required
        assert {"archive_url", "archive_sha256", "archive_member"} <= props
        assert {"archive_url", "archive_sha256", "archive_member"}.isdisjoint(required)

        assert ModelAsset.model_fields["source_url"].is_required()
        assert not ModelAsset.model_fields["size_bytes"].is_required()

    def test_model_asset_accepts_archive_extracted_and_optional_size_bytes(self) -> None:
        schema = _load_json(CONTRACTS_DIR / "release-manifest" / "schema.json")
        validator = _schema_validator(schema)
        base = _load_json(
            CONTRACTS_DIR / "release-manifest" / "examples" / "valid_aarch64_release.json"
        )

        archive_url = "https://example.invalid/archives/birdnet-v3.zip"
        payload = {
            **base,
            "models": [
                {
                    "id": "birdnet-v3-license",
                    "path": "birdnet/MODEL_LICENSE.txt",
                    "source_url": "https://example.invalid/models/MODEL_LICENSE.txt",
                    "sha256": "1" * 64,
                    "license": "Apache-2.0",
                },
                {
                    "id": "birdnet-v3-labels",
                    "path": "birdnet/BirdNET+_V3.0_Global_12K_Labels.csv",
                    "source_url": "https://example.invalid/models/Labels.csv",
                    "size_bytes": None,
                    "sha256": "2" * 64,
                    "license": "Apache-2.0",
                },
                {
                    "id": "birdnet-v3-geomodel",
                    "path": "birdnet/BirdNET+_Geomodel_V3.0.5_Global_14K_FP32.onnx",
                    "source_url": archive_url,
                    "size_bytes": 15280275,
                    "sha256": "3" * 64,
                    "license": "Apache-2.0",
                    "archive_url": archive_url,
                    "archive_sha256": "4" * 64,
                    "archive_member": (
                        "BirdNET+_Geomodel_V3.0.5_Global_14K/"
                        "BirdNET+_Geomodel_V3.0.5_Global_14K_FP32.onnx"
                    ),
                },
                {
                    "id": "birdnet-v3-archive-no-sha",
                    "path": "birdnet/BirdNET+_Geomodel_V3.0.5_Global_14K_Labels.csv",
                    "source_url": archive_url,
                    "sha256": "5" * 64,
                    "license": "Apache-2.0",
                    "archive_url": archive_url,
                    "archive_member": (
                        "BirdNET+_Geomodel_V3.0.5_Global_14K/"
                        "BirdNET+_Geomodel_V3.0.5_Global_14K_Labels.csv"
                    ),
                },
            ],
        }

        assert list(validator.iter_errors(payload)) == []
        parsed = ReleaseManifest.model_validate(payload)
        assert parsed.models[0].size_bytes is None
        assert parsed.models[1].size_bytes is None
        assert parsed.models[2].archive_url == archive_url
        assert parsed.models[2].archive_sha256 == "4" * 64
        assert parsed.models[3].archive_sha256 is None

        valid_fixture = (
            CONTRACTS_DIR
            / "release-manifest"
            / "examples"
            / "valid_archive_and_optional_size_models.json"
        )
        assert valid_fixture.is_file(), "Missing v1.1.0 valid archive/optional-size example"

    @pytest.mark.parametrize(
        "extra_fields",
        [
            {"archive_url": "https://example.invalid/archive.zip"},
            {"archive_url": "https://example.invalid/archive.zip", "archive_member": None},
            {
                "archive_url": "https://example.invalid/archive.zip",
                "archive_sha256": "4" * 64,
            },
            {"archive_member": "sub/model.onnx"},
            {"archive_url": None, "archive_member": "sub/model.onnx"},
            {"archive_sha256": "4" * 64},
        ],
        ids=[
            "url_without_member",
            "url_with_null_member",
            "url_and_sha_without_member",
            "member_without_url",
            "null_url_with_member",
            "sha_without_url_or_member",
        ],
    )
    def test_model_asset_rejects_unpaired_archive_fields_in_schema_and_model(
        self, extra_fields: dict[str, Any]
    ) -> None:
        schema = _load_json(CONTRACTS_DIR / "release-manifest" / "schema.json")
        validator = _schema_validator(schema)
        base = _load_json(
            CONTRACTS_DIR / "release-manifest" / "examples" / "valid_aarch64_release.json"
        )
        model_entry: dict[str, Any] = {
            "id": "birdnet-archive-broken",
            "path": "birdnet/model.onnx",
            "source_url": "https://example.invalid/archive.zip",
            "size_bytes": 128,
            "sha256": "1" * 64,
            "license": "Apache-2.0",
            **extra_fields,
        }
        payload = {**base, "models": [model_entry]}

        errors = list(validator.iter_errors(payload))
        assert len(errors) == 1, (
            f"Expected 1 JSON Schema error for {extra_fields}, got {len(errors)}: "
            f"{[e.message for e in errors]}"
        )
        with pytest.raises(ValidationError) as exc_info:
            ModelAsset.model_validate(model_entry)
        assert exc_info.value.error_count() == 1

        with pytest.raises(ValidationError) as manifest_exc:
            ReleaseManifest.model_validate(payload)
        assert manifest_exc.value.error_count() == 1

    @pytest.mark.parametrize(
        "fixture_name",
        [
            "invalid_model_archive_url_without_member.json",
            "invalid_model_archive_url_with_null_member.json",
            "invalid_model_archive_member_without_url.json",
            "invalid_model_archive_member_traversal.json",
        ],
    )
    def test_v1_1_invalid_archive_fixtures_fail_both_schema_and_model_asset(
        self, fixture_name: str
    ) -> None:
        schema = _load_json(CONTRACTS_DIR / "release-manifest" / "schema.json")
        fixture = CONTRACTS_DIR / "release-manifest" / "examples" / fixture_name
        assert fixture.is_file(), f"Missing v1.1.0 invalid fixture: {fixture_name}"
        payload = _load_json(fixture)

        errors = list(_schema_validator(schema).iter_errors(payload))
        assert len(errors) == 1
        with pytest.raises(ValidationError) as exc_info:
            ModelAsset.model_validate(payload["models"][0])
        assert exc_info.value.error_count() == 1

    @pytest.mark.parametrize(
        "bad_member",
        [
            "../escape.onnx",
            "/etc/passwd",
            "dir/../escape.onnx",
            "dir/./file.onnx",
            "dir//file.onnx",
        ],
    )
    def test_model_asset_archive_member_rejects_traversal_and_absolute_paths(
        self, bad_member: str
    ) -> None:
        schema = _load_json(CONTRACTS_DIR / "release-manifest" / "schema.json")
        base = _load_json(
            CONTRACTS_DIR / "release-manifest" / "examples" / "valid_aarch64_release.json"
        )
        model_entry = {
            "id": "birdnet-bad-member",
            "path": "birdnet/model.onnx",
            "source_url": "https://example.invalid/archive.zip",
            "size_bytes": 128,
            "sha256": "1" * 64,
            "license": "Apache-2.0",
            "archive_url": "https://example.invalid/archive.zip",
            "archive_member": bad_member,
        }
        payload = {**base, "models": [model_entry]}
        assert len(list(_schema_validator(schema).iter_errors(payload))) == 1
        with pytest.raises(ValidationError) as exc_info:
            ModelAsset.model_validate(model_entry)
        assert exc_info.value.error_count() == 1


@pytest.mark.unit
class TestSegmentJournalV11ClockReanchor:
    """segment-journal v1.1.0 additive optional clock_reanchor field (rc5 R1)."""

    def test_segment_journal_version_is_1_1_0_across_schema_and_docs(self) -> None:
        schema = _load_json(CONTRACTS_DIR / "segment-journal" / "schema.json")
        assert schema["x-contract-version"] == "1.1.0"
        assert schema["$id"].endswith("/segment-journal/v1.schema.json")

        contracts_readme = (CONTRACTS_DIR / "README.md").read_text(encoding="utf-8")
        journal_row = next(
            line for line in contracts_readme.splitlines() if "`segment-journal`" in line
        )
        assert "`1.1.0`" in journal_row

        prose_spec = (ROOT / "docs" / "arch" / "contracts" / "segment_journal.md").read_text(
            encoding="utf-8"
        )
        assert "**Version:** `1.1.0`" in prose_spec

    def test_clock_reanchor_is_optional_and_tolerates_absence(self) -> None:
        schema = _load_json(CONTRACTS_DIR / "segment-journal" / "schema.json")
        assert "clock_reanchor" in schema["properties"]
        assert "clock_reanchor" not in schema["required"]
        assert "ClockReanchor" in schema["$defs"]
        assert not SegmentJournalEntry.model_fields["clock_reanchor"].is_required()

        old_payload = _load_json(
            CONTRACTS_DIR
            / "segment-journal"
            / "examples"
            / "valid_dual_stream_flac_first_segment.json"
        )
        assert "clock_reanchor" not in old_payload
        parsed = SegmentJournalEntry.model_validate(old_payload)
        assert parsed.clock_reanchor is None

    def test_valid_clock_reanchor_example_passes_schema_and_model(self) -> None:
        schema = _load_json(CONTRACTS_DIR / "segment-journal" / "schema.json")
        fixture = CONTRACTS_DIR / "segment-journal" / "examples" / "valid_clock_reanchor.json"
        assert fixture.is_file(), "Missing v1.1.0 valid_clock_reanchor.json example"
        payload = _load_json(fixture)
        assert list(_schema_validator(schema).iter_errors(payload)) == []
        parsed = SegmentJournalEntry.model_validate(payload)
        assert parsed.clock_reanchor is not None
        assert parsed.clock_reanchor.run_id == parsed.run_id
        assert parsed.clock_reanchor.at_sequence == parsed.sequence
        assert parsed.clock_reanchor.offset_s == pytest.approx(167.876)

    @pytest.mark.parametrize(
        "fixture_name",
        [
            "invalid_clock_reanchor_zero_sequence.json",
            "invalid_clock_reanchor_bad_run_id.json",
        ],
    )
    def test_invalid_clock_reanchor_examples_fail_schema_and_model(self, fixture_name: str) -> None:
        schema = _load_json(CONTRACTS_DIR / "segment-journal" / "schema.json")
        fixture = CONTRACTS_DIR / "segment-journal" / "examples" / fixture_name
        assert fixture.is_file(), f"Missing v1.1.0 invalid fixture: {fixture_name}"
        payload = _load_json(fixture)
        assert len(list(_schema_validator(schema).iter_errors(payload))) == 1
        with pytest.raises(ValidationError) as exc_info:
            SegmentJournalEntry.model_validate(payload)
        assert exc_info.value.error_count() == 1

    @pytest.mark.parametrize(
        ("patch", "match"),
        [
            (
                {
                    "segment": "2027-01-01T06-30-30Z_10s_1a2b3c4d_00000003_unsynced",
                    "clock_synced": False,
                    "files": {
                        "raw": {
                            "name": "2027-01-01T06-30-30Z_10s_1a2b3c4d_00000003_unsynced.flac",
                            "sample_rate_hz": 384000,
                            "channels": 1,
                            "frames": 3840000,
                            "size_bytes": 3921024,
                            "sha256": "0123456789abcdef" * 4,
                        }
                    },
                    "clock_reanchor": {
                        "run_id": "1a2b3c4d",
                        "at_sequence": 3,
                        "offset_s": 167.876,
                    },
                },
                "clock_synced",
            ),
            (
                {
                    "clock_reanchor": {
                        "run_id": "deadbeef",
                        "at_sequence": 3,
                        "offset_s": 167.876,
                    }
                },
                "run_id",
            ),
            (
                {
                    "clock_reanchor": {
                        "run_id": "1a2b3c4d",
                        "at_sequence": 2,
                        "offset_s": 167.876,
                    }
                },
                "at_sequence",
            ),
            (
                {
                    "clock_reanchor": {
                        "run_id": "1a2b3c4d",
                        "at_sequence": 3,
                        "offset_s": float("nan"),
                    }
                },
                "finite",
            ),
        ],
        ids=["unsynced_entry", "run_id_mismatch", "sequence_mismatch", "nan_offset"],
    )
    def test_clock_reanchor_cross_field_rules_rejected(
        self, patch: dict[str, Any], match: str
    ) -> None:
        base = {
            "v": 1,
            "segment": "2027-01-01T06-30-30Z_10s_1a2b3c4d_00000003",
            "run_id": "1a2b3c4d",
            "sequence": 3,
            "started_at": "2027-01-01T06:30:30.000000Z",
            "clock_synced": True,
            "frames_lost_before": 0,
            "files": {
                "raw": {
                    "name": "2027-01-01T06-30-30Z_10s_1a2b3c4d_00000003.flac",
                    "sample_rate_hz": 384000,
                    "channels": 1,
                    "frames": 3840000,
                    "size_bytes": 3921024,
                    "sha256": "0123456789abcdef" * 4,
                }
            },
            **patch,
        }
        with pytest.raises(ValidationError, match=match):
            SegmentJournalEntry.model_validate(base)


@pytest.mark.unit
class TestMigrationJournalContract:
    """migration-journal v1.0.0 contract (ADR-0056 §2.3, §2.4, P1 R1)."""

    def test_migration_journal_is_registered_and_documented(self) -> None:
        names = {spec.name for spec in export_contracts.CONTRACTS}
        assert "migration-journal" in names

        schema = _load_json(CONTRACTS_DIR / "migration-journal" / "schema.json")
        assert schema["x-contract-version"] == "1.0.0"
        assert schema["$id"].endswith("/migration-journal/v1.schema.json")

        contracts_readme = (CONTRACTS_DIR / "README.md").read_text(encoding="utf-8")
        journal_row = next(
            line for line in contracts_readme.splitlines() if "`migration-journal`" in line
        )
        assert "`1.0.0`" in journal_row

        prose_spec = (ROOT / "docs" / "arch" / "contracts" / "migration_journal.md").read_text(
            encoding="utf-8"
        )
        assert "**Version:** `1.0.0`" in prose_spec

        contracts_index = (ROOT / "docs" / "arch" / "contracts" / "index.md").read_text(
            encoding="utf-8"
        )
        assert "`migration-journal`" in contracts_index

        mkdocs_text = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
        assert "arch/contracts/migration_journal.md" in mkdocs_text

    def test_schema_models_validate_lifecycle_and_pruned_spends_seq(self) -> None:
        from silvasonic.core import schemas
        from silvasonic.core.schemas.migration_journal import (
            MigrationJournal,
            MigrationJournalMigrationEntry,
            MigrationJournalRestoreEntry,
        )

        assert schemas.MigrationJournal is MigrationJournal
        assert schemas.MigrationJournalMigrationEntry is MigrationJournalMigrationEntry
        assert schemas.MigrationJournalRestoreEntry is MigrationJournalRestoreEntry

        # A restore entry whose spent migration entry was later pruned stays valid.
        payload = {
            "entries": [
                {
                    "seq": 2,
                    "kind": "restore",
                    "spends_seq": 1,
                    "from_version": 8,
                    "to_version": 7,
                    "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                    "set_aside": "silvasonic.db.rollback-20261221T100500Z",
                    "release": "0.14.0+11111111",
                    "recorded_at": "2026-12-21T10:05:00Z",
                },
                {
                    "seq": 3,
                    "kind": "migration",
                    "state": "intent",
                    "from_version": 7,
                    "to_version": 8,
                    "backup": "silvasonic.db.pre-migration-20261220T090000Z",
                    "release": "0.15.0+22222222",
                    "recorded_at": "2026-12-20T09:00:00Z",
                },
                {
                    "seq": 4,
                    "kind": "migration",
                    "state": "applied",
                    "from_version": 8,
                    "to_version": 9,
                    "backup": "silvasonic.db.pre-migration-20261221T110000Z",
                    "release": "0.16.0+33333333",
                    "recorded_at": "2026-12-21T11:00:00Z",
                    "applied_at": "2026-12-21T11:00:02Z",
                    "hold": True,
                },
            ]
        }
        parsed = MigrationJournal.model_validate(payload)
        assert parsed.contract_version == 1
        assert len(parsed.entries) == 3
        assert isinstance(parsed.entries[0], MigrationJournalRestoreEntry)
        assert isinstance(parsed.entries[1], MigrationJournalMigrationEntry)
        assert parsed.entries[1].hold is False
        assert isinstance(parsed.entries[2], MigrationJournalMigrationEntry)
        assert parsed.entries[2].hold is True

    @pytest.mark.parametrize(
        ("entries", "match"),
        [
            (
                [
                    {
                        "seq": 1,
                        "kind": "migration",
                        "state": "applied",
                        "from_version": 7,
                        "to_version": 7,
                        "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                        "recorded_at": "2026-12-21T10:00:00Z",
                    }
                ],
                "to_version",
            ),
            (
                [
                    {
                        "seq": 1,
                        "kind": "migration",
                        "state": "applied",
                        "from_version": 8,
                        "to_version": 7,
                        "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                        "recorded_at": "2026-12-21T10:00:00Z",
                    }
                ],
                "to_version",
            ),
            (
                [
                    {
                        "seq": 2,
                        "kind": "restore",
                        "spends_seq": 2,
                        "from_version": 8,
                        "to_version": 7,
                        "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                        "set_aside": "silvasonic.db.rollback-20261221T100500Z",
                        "recorded_at": "2026-12-21T10:05:00Z",
                    }
                ],
                "spends_seq",
            ),
            (
                [
                    {
                        "seq": 2,
                        "kind": "restore",
                        "spends_seq": 1,
                        "from_version": 7,
                        "to_version": 8,
                        "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                        "set_aside": "silvasonic.db.rollback-20261221T100500Z",
                        "recorded_at": "2026-12-21T10:05:00Z",
                    }
                ],
                "to_version",
            ),
            (
                [
                    {
                        "seq": 2,
                        "kind": "migration",
                        "state": "applied",
                        "from_version": 7,
                        "to_version": 8,
                        "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                        "recorded_at": "2026-12-21T10:00:00Z",
                    },
                    {
                        "seq": 2,
                        "kind": "migration",
                        "state": "applied",
                        "from_version": 8,
                        "to_version": 9,
                        "backup": "silvasonic.db.pre-migration-20261221T100100Z",
                        "recorded_at": "2026-12-21T10:01:00Z",
                    },
                ],
                "strictly increasing",
            ),
            (
                [
                    {
                        "seq": 2,
                        "kind": "restore",
                        "spends_seq": 1,
                        "from_version": 8,
                        "to_version": 7,
                        "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                        "set_aside": "silvasonic.db.rollback-20261221T100500Z",
                        "recorded_at": "2026-12-21T10:05:00Z",
                    },
                    {
                        "seq": 3,
                        "kind": "restore",
                        "spends_seq": 2,
                        "from_version": 8,
                        "to_version": 7,
                        "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                        "set_aside": "silvasonic.db.rollback-20261221T100600Z",
                        "recorded_at": "2026-12-21T10:06:00Z",
                    },
                ],
                "migration entry",
            ),
        ],
        ids=[
            "migration_same_version",
            "migration_downgrade",
            "restore_spends_self",
            "restore_upgrades",
            "duplicate_seq",
            "restore_spends_restore",
        ],
    )
    def test_cross_field_rules_rejected(self, entries: list[dict[str, Any]], match: str) -> None:
        from silvasonic.core.schemas.migration_journal import MigrationJournal

        with pytest.raises(ValidationError, match=match):
            MigrationJournal.model_validate({"contract_version": 1, "entries": entries})

    @pytest.mark.parametrize(
        "bad_name",
        ["../other.db", "sub/backup.db", "/abs/backup.db", ".", "..", ""],
    )
    def test_bare_filename_rejects_paths_and_traversal(self, bad_name: str) -> None:
        from silvasonic.core.schemas.migration_journal import MigrationJournalMigrationEntry

        with pytest.raises(ValidationError):
            MigrationJournalMigrationEntry.model_validate(
                {
                    "seq": 1,
                    "kind": "migration",
                    "state": "intent",
                    "from_version": 7,
                    "to_version": 8,
                    "backup": bad_name,
                    "recorded_at": "2026-12-21T10:00:00Z",
                }
            )

    @pytest.mark.parametrize(
        "payload",
        [
            {"contract_version": "1", "entries": []},
            {"contract_version": True, "entries": []},
            {
                "contract_version": 1,
                "entries": [
                    {
                        "seq": "1",
                        "kind": "migration",
                        "state": "intent",
                        "from_version": 7,
                        "to_version": 8,
                        "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                        "recorded_at": "2026-12-21T10:00:00Z",
                    }
                ],
            },
            {
                "contract_version": 1,
                "entries": [
                    {
                        "seq": 1,
                        "kind": "migration",
                        "state": "applied",
                        "from_version": 7,
                        "to_version": 8,
                        "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                        "recorded_at": "2026-12-21T10:00:00Z",
                        "hold": "yes",
                    }
                ],
            },
            {
                "contract_version": 1,
                "entries": [
                    {
                        "seq": 1,
                        "kind": "migration",
                        "state": "applied",
                        "from_version": 7,
                        "to_version": 8,
                        "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                        "recorded_at": "2026-12-21T10:00:00Z",
                        "hold": 1,
                    }
                ],
            },
            {
                "contract_version": 1,
                "entries": [
                    {
                        "seq": 1,
                        "kind": "migration",
                        "state": "intent",
                        "from_version": 7,
                        "to_version": 8,
                        "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                        "recorded_at": 1700000000,
                    }
                ],
            },
            {
                "contract_version": 1,
                "entries": [
                    {
                        "seq": 1,
                        "kind": "migration",
                        "state": "applied",
                        "from_version": 7,
                        "to_version": 8,
                        "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                        "recorded_at": "2026-12-21T10:00:00Z",
                        "applied_at": 1700000000,
                    }
                ],
            },
            {
                "contract_version": 1,
                "entries": [
                    {
                        "seq": 2,
                        "kind": "restore",
                        "spends_seq": "1",
                        "from_version": 8,
                        "to_version": 7,
                        "backup": "silvasonic.db.pre-migration-20261221T100000Z",
                        "set_aside": "silvasonic.db.rollback-20261221T100500Z",
                        "recorded_at": "2026-12-21T10:05:00Z",
                    }
                ],
            },
        ],
        ids=[
            "contract_version_str",
            "contract_version_bool",
            "seq_str",
            "hold_str",
            "hold_int",
            "recorded_at_unix_int",
            "applied_at_unix_int",
            "restore_spends_seq_str",
        ],
    )
    def test_r2_l5_rejects_coerced_wrong_json_types(self, payload: dict[str, Any]) -> None:
        """Review 2 L5: Pydantic model must reject wrong JSON types like JSON Schema does."""
        from silvasonic.core.schemas.migration_journal import MigrationJournal

        with pytest.raises(ValidationError):
            MigrationJournal.model_validate(payload)


@pytest.mark.unit
class TestSlotBundleContract:
    """slot-bundle v1.1.0 contract (ADR-0044 §5.4, §6 D3)."""

    def test_slot_bundle_is_registered_and_documented(self) -> None:
        names = {spec.name for spec in export_contracts.CONTRACTS}
        assert "slot-bundle" in names

        schema = _load_json(CONTRACTS_DIR / "slot-bundle" / "schema.json")
        assert schema["x-contract-version"] == "1.1.0"
        assert schema["$id"].endswith("/slot-bundle/v1.schema.json")

        contracts_readme = (CONTRACTS_DIR / "README.md").read_text(encoding="utf-8")
        bundle_row = next(line for line in contracts_readme.splitlines() if "`slot-bundle`" in line)
        assert "`1.1.0`" in bundle_row

        prose_spec = (ROOT / "docs" / "arch" / "contracts" / "slot_bundle.md").read_text(
            encoding="utf-8"
        )
        assert "**Version:** `1.1.0`" in prose_spec

        contracts_index = (ROOT / "docs" / "arch" / "contracts" / "index.md").read_text(
            encoding="utf-8"
        )
        assert "`slot-bundle`" in contracts_index

        mkdocs_text = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
        assert "arch/contracts/slot_bundle.md" in mkdocs_text

    def test_schema_models_exported_and_validate_manifest(self) -> None:
        from silvasonic.core import schemas
        from silvasonic.core.schemas.slot_bundle import (
            SLOT_BUNDLE_CONTRACT_VERSION,
            SlotBundleManifest,
            SlotBundleModelRef,
            SlotImageSpec,
        )

        assert SLOT_BUNDLE_CONTRACT_VERSION == 1
        assert schemas.SlotBundleManifest is SlotBundleManifest
        assert schemas.SlotBundleModelRef is SlotBundleModelRef
        assert schemas.SlotImageSpec is SlotImageSpec

        payload = {
            "release": "0.14.0+a1b2c3d4",
            "platform": "rpi5-arm64",
            "built_at": "2026-12-23T01:00:00Z",
            "schema_head": 9,
            "boot": {
                "size_bytes": 67108864,
                "sha256": "a" * 64,
            },
            "root": {
                "size_bytes": 2147483648,
                "sha256": "b" * 64,
            },
            "models": [
                {
                    "id": "birdnet-v3.0-10k-bnl-fp16",
                    "path": "birdnet/BirdNET+_V3.0_Global_10K_FP16_BNL.onnx",
                    "sha256": "c" * 64,
                    "size_bytes": 12345678,
                }
            ],
        }
        parsed = SlotBundleManifest.model_validate(payload)
        assert parsed.contract_version == 1
        assert parsed.release == "0.14.0+a1b2c3d4"
        assert parsed.platform == "rpi5-arm64"
        assert parsed.schema_head == 9
        assert parsed.boot.size_bytes == 67108864
        assert parsed.root.size_bytes == 2147483648
        assert len(parsed.models) == 1

    @pytest.mark.parametrize(
        ("models", "match"),
        [
            (
                [
                    {"id": "dup", "path": "a/model.bin", "sha256": "a" * 64},
                    {"id": "dup", "path": "b/model.bin", "sha256": "b" * 64},
                ],
                "duplicate model id",
            ),
            (
                [
                    {"id": "m1", "path": "same/model.bin", "sha256": "a" * 64},
                    {"id": "m2", "path": "same/model.bin", "sha256": "b" * 64},
                ],
                "duplicate model path",
            ),
        ],
    )
    def test_rejects_duplicate_model_ids_or_paths(
        self, models: list[dict[str, Any]], match: str
    ) -> None:
        from silvasonic.core.schemas.slot_bundle import SlotBundleManifest

        payload = {
            "contract_version": 1,
            "release": "0.14.0+a1b2c3d4",
            "platform": "rpi5-arm64",
            "built_at": "2026-12-23T01:00:00Z",
            "schema_head": 9,
            "boot": {"size_bytes": 1024, "sha256": "a" * 64},
            "root": {"size_bytes": 2048, "sha256": "b" * 64},
            "models": models,
        }
        with pytest.raises(ValidationError, match=match):
            SlotBundleManifest.model_validate(payload)

    @pytest.mark.parametrize(
        "payload",
        [
            {
                "contract_version": "1",
                "release": "0.14.0+a1b2c3d4",
                "platform": "rpi5-arm64",
                "built_at": "2026-12-23T01:00:00Z",
                "schema_head": 9,
                "boot": {"size_bytes": 1024, "sha256": "a" * 64},
                "root": {"size_bytes": 2048, "sha256": "b" * 64},
            },
            {
                "contract_version": 1,
                "release": "0.14.0+a1b2c3d4",
                "platform": "rpi5-arm64",
                "built_at": 1700000000,
                "schema_head": 9,
                "boot": {"size_bytes": 1024, "sha256": "a" * 64},
                "root": {"size_bytes": 2048, "sha256": "b" * 64},
            },
            {
                "contract_version": 1,
                "release": "0.14.0+a1b2c3d4",
                "platform": "rpi5-arm64",
                "built_at": "2026-12-23T01:00:00Z",
                "schema_head": "9",
                "boot": {"size_bytes": 1024, "sha256": "a" * 64},
                "root": {"size_bytes": 2048, "sha256": "b" * 64},
            },
            {
                "contract_version": 1,
                "release": "0.14.0+a1b2c3d4",
                "platform": "rpi5-arm64",
                "built_at": "2026-12-23T01:00:00Z",
                "schema_head": 9,
                "boot": {"size_bytes": True, "sha256": "a" * 64},
                "root": {"size_bytes": 2048, "sha256": "b" * 64},
            },
        ],
        ids=["contract_version_str", "built_at_unix_int", "schema_head_str", "boot_size_bool"],
    )
    def test_rejects_coerced_wrong_json_types(self, payload: dict[str, Any]) -> None:
        from silvasonic.core.schemas.slot_bundle import SlotBundleManifest

        with pytest.raises(ValidationError):
            SlotBundleManifest.model_validate(payload)


@pytest.mark.unit
class TestNetworkHelperContract:
    """network-helper v1.0.0 contract (ADR-0048, ADR-0059 §2.1, nhc1 R1-R3)."""

    def test_network_helper_is_registered_and_documented(self) -> None:
        names = {spec.name for spec in export_contracts.CONTRACTS}
        assert "network-helper" in names

        schema = _load_json(CONTRACTS_DIR / "network-helper" / "schema.json")
        assert schema["x-contract-version"] == "1.0.0"
        assert schema["$id"].endswith("/network-helper/v1.schema.json")

        contracts_readme = (CONTRACTS_DIR / "README.md").read_text(encoding="utf-8")
        row = next(line for line in contracts_readme.splitlines() if "`network-helper`" in line)
        assert "`1.0.0`" in row

        prose_spec = (ROOT / "docs" / "arch" / "contracts" / "network_helper.md").read_text(
            encoding="utf-8"
        )
        assert "**Version:** `1.0.0`" in prose_spec

        contracts_index = (ROOT / "docs" / "arch" / "contracts" / "index.md").read_text(
            encoding="utf-8"
        )
        assert "`network-helper`" in contracts_index

        mkdocs_text = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
        assert "arch/contracts/network_helper.md" in mkdocs_text

    def test_golden_messages_live_only_under_contracts_and_validate_against_schema(self) -> None:
        from silvasonic.core import schemas
        from silvasonic.core.schemas import network

        assert schemas.NetworkHelperContract is network.NetworkHelperContract
        legacy_dir = (
            ROOT
            / "packages"
            / "core"
            / "src"
            / "silvasonic"
            / "core"
            / "schemas"
            / "network_messages"
        )
        assert not legacy_dir.exists(), (
            f"Legacy golden messages directory must not coexist with contracts/: {legacy_dir}"
        )
        messages_dir = CONTRACTS_DIR / "network-helper" / "messages"
        assert messages_dir == network.MESSAGES_DIR

        golden_paths = sorted(messages_dir.glob("*.json"))
        assert len(golden_paths) == 32

        schema = _load_json(CONTRACTS_DIR / "network-helper" / "schema.json")
        validator = _schema_validator(schema)
        for path in golden_paths:
            msg = _load_json(path)
            op, kind_part = path.stem.split(".", 1)
            if kind_part.startswith("request"):
                envelope: dict[str, Any] = {"v": 1, "request": msg}
            elif kind_part.startswith("response"):
                envelope = {"v": 1, f"{op}_response": msg}
            elif kind_part.startswith("error"):
                envelope = {"v": 1, "error_response": msg}
            else:
                pytest.fail(f"Unexpected golden message filename: {path.name}")

            errors = list(validator.iter_errors(envelope))
            assert errors == [], (
                f"Golden message {path.name} failed network-helper/schema.json: "
                f"{[e.message for e in errors]}"
            )
            network.NetworkHelperContract.model_validate(envelope)

    def test_page_describes_every_recovery_scenario(self) -> None:
        """A scenario name in the case file says nothing without its row on the page."""
        vectors = json.loads(
            (ROOT / "contracts/network-helper/examples/wire_vectors.json").read_text("utf-8")
        )
        used = {
            case["recovery_scenario"]
            for case in vectors["operator_cases"]
            if "recovery_scenario" in case
        }
        page = (ROOT / "docs/arch/contracts/network_helper.md").read_text("utf-8")
        section = page.partition("#### Recovery scenarios")[2].partition("\n### ")[0]
        rows = [
            [cell.strip() for cell in line.strip("|").split("|")]
            for line in section.splitlines()
            if line.startswith("| `")
        ]
        assert {row[0].strip("`") for row in rows} == used
        assert all(len(row) == 4 and all(row) for row in rows)
        assert len({tuple(row[1:]) for row in rows}) == len(rows), "two scenarios read the same"

    def test_every_test_named_on_the_page_exists(self) -> None:
        """The page points at a test where no case holds a rule; that test has to be there."""
        page = (ROOT / "docs/arch/contracts/network_helper.md").read_text("utf-8")
        named = set(re.findall(r"`(?:[\w./]+::)*(test_\w+)`", page))
        assert named
        defined = {
            name
            for root in ("services/network-helper/tests", "services/api/tests", "tests/unit")
            for path in (ROOT / root).rglob("test_*.py")
            for name in re.findall(r"def (test_\w+)\(", path.read_text("utf-8"))
        }
        assert named - defined == set()

    def test_wire_vectors_cover_helper_operator_and_client_rules(self) -> None:
        vectors = _load_json(CONTRACTS_DIR / "network-helper" / "examples" / "wire_vectors.json")
        assert vectors["protocol_version"] == 1
        assert vectors["max_message_bytes"] == 65536
        assert len(vectors["helper_cases"]) >= 75
        assert len(vectors["operator_cases"]) >= 18
        assert len(vectors["client_cases"]) >= 25
        names = [
            case["name"]
            for section in ("helper_cases", "operator_cases", "client_cases")
            for case in vectors[section]
        ]
        assert len(names) == len(set(names)), "Duplicate case names in wire_vectors.json"

        prose_spec = (ROOT / "docs" / "arch" / "contracts" / "network_helper.md").read_text(
            encoding="utf-8"
        )
        vector_rules = {
            case["rule"]
            for section in ("helper_cases", "operator_cases", "client_cases")
            for case in vectors[section]
            if "rule" in case
        }

        # 1. Every top-level normative bullet in §2-§10 must carry a [rule: ...] tag,
        #    and every normative table row in §4, §6, and §9 must carry a Rule cell
        #    naming at least one rule ID from wire_vectors.json (F2, Decision 8).
        section_lines = prose_spec.splitlines()
        current_section = 0
        untagged_bullets: list[str] = []
        untagged_table_rows: list[str] = []
        cited_rules: set[str] = set()
        for line_no, line in enumerate(section_lines, start=1):
            heading = re.match(r"^## (\d+)\.\s", line)
            if heading is not None:
                current_section = int(heading.group(1))
                continue
            if 2 <= current_section <= 10 and re.match(r"^(?:\*   |\d+\.\s{2})", line):
                tag_match = re.search(r"\[rule:\s*([^\]]+)\]", line)
                if tag_match is None:
                    untagged_bullets.append(f"L{line_no}: {line[:80]}")
                else:
                    cited_rules.update(
                        re.findall(r"`([a-z0-9_]+\.[a-z0-9_]+)`", tag_match.group(1))
                    )
            if current_section in (4, 6, 9) and line.startswith("|"):
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if cells and not all(set(c) <= {"-", " ", ":"} for c in cells):
                    if cells[-1] == "Rule":
                        continue
                    row_rules = re.findall(r"`([a-z0-9_]+\.[a-z0-9_]+)`", cells[-1])
                    if not row_rules:
                        untagged_table_rows.append(f"L{line_no}: {line[:80]}")
                    else:
                        cited_rules.update(row_rules)
        assert not untagged_bullets, (
            "Normative bullets in network_helper.md §2-§10 without [rule: ...] tag:\n"
            + "\n".join(untagged_bullets)
        )
        assert not untagged_table_rows, (
            "Normative table rows in network_helper.md §4/§6/§9 without rule tag:\n"
            + "\n".join(untagged_table_rows)
        )
        assert cited_rules <= vector_rules, (
            f"Rules cited in §2-§10 missing from wire_vectors.json: "
            f"{sorted(cited_rules - vector_rules)}"
        )

        # 2. §12 Rule Coverage Index must match every rule ID in wire_vectors.json.
        sec12_start = prose_spec.index("## 12. Rule Coverage Index")
        sec13_start = prose_spec.index("## 13. Case File Vocabulary")
        sec12_text = prose_spec[sec12_start:sec13_start]
        indexed_rules = set(re.findall(r"^\|\s*`([a-z0-9_]+\.[a-z0-9_]+)`\s*\|", sec12_text, re.M))
        assert indexed_rules == vector_rules, (
            f"Mismatch between §12 index and wire_vectors.json: "
            f"missing_from_vectors={sorted(indexed_rules - vector_rules)}, "
            f"missing_from_index={sorted(vector_rules - indexed_rules)}"
        )

        # 3. Every key used anywhere in wire_vectors.json must be documented in §13 (F8).
        used_keys: set[str] = set(vectors.keys())
        for section_name in ("helper_cases", "operator_cases", "client_cases"):
            for case in vectors[section_name]:
                for key, val in case.items():
                    used_keys.add(f"{section_name}.{key}")
                    if key == "given" and isinstance(val, dict):
                        for gkey, gval in val.items():
                            used_keys.add(f"given.{gkey}")
                            if gkey in ("profiles", "access_points") and isinstance(gval, list):
                                for item in gval:
                                    for ikey in item:
                                        used_keys.add(f"given.{gkey}[].{ikey}")
                            elif gkey == "next_activation" and isinstance(gval, dict):
                                for nkey in gval:
                                    used_keys.add(f"given.next_activation.{nkey}")
                    elif key == "request_padded_json" and isinstance(val, dict):
                        for pkey in val:
                            used_keys.add(f"request_padded_json.{pkey}")
                    elif key == "response_shape" and isinstance(val, dict):
                        for skey, sval in val.items():
                            used_keys.add(f"response_shape.{skey}")
                            if skey == "error" and isinstance(sval, dict):
                                for ekey in sval:
                                    used_keys.add(f"response_shape.error.{ekey}")
                    elif key == "expect_trial_final" and isinstance(val, dict):
                        for tkey in val:
                            used_keys.add(f"expect_trial_final.{tkey}")
                    elif key == "refusal" and isinstance(val, dict):
                        for rkey in val:
                            used_keys.add(f"refusal.{rkey}")
                    elif key == "expected_field_errors" and isinstance(val, list):
                        for fe in val:
                            for fkey in fe:
                                used_keys.add(f"expected_field_errors[].{fkey}")

        sec13_start = prose_spec.index("## 13. Case File Vocabulary")
        sec13_text = prose_spec[sec13_start:]
        documented_keys = set(re.findall(r"^\|\s*`([^`]+)`\s*\|", sec13_text, re.M))
        undocumented = used_keys - documented_keys
        assert not undocumented, (
            f"wire_vectors.json keys missing from network_helper.md §13: {sorted(undocumented)}"
        )
