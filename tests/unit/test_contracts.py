"""Unit tests for cross-language JSON Schema contracts (ADR-0042).

Verifies that:
1. Checked-in schemas under ``contracts/<name>/schema.json`` match
   ``scripts/export_contracts.py`` with zero drift and are valid Draft 2020-12
   JSON Schemas.
2. Every ``valid_*.json`` example passes both JSON Schema validation and its
   source Pydantic model, and every ``invalid_*.json`` example fails both.
3. The ``fleet-report`` contract schema agrees with the Station API's
   ``StationStatus`` Pydantic model and ``docs/api/openapi.yaml`` on their
   shared status structure.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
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
from silvasonic.api.station_status import service_component
from silvasonic.controller.device_scanner import DeviceInfo
from silvasonic.core.heartbeat import HeartbeatPublisher
from silvasonic.core.runtime_status import StatusFileWriter
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.fleet import FLEET_PROTOCOL_VERSION, StationReport
from silvasonic.core.schemas.recorder import AlsaDeviceSelector, RecorderConfig
from silvasonic.core.schemas.release import (
    SEMVER_PATTERN,
    ModelAsset,
    ReleaseArtifact,
    ReleaseManifest,
)
from silvasonic.core.schemas.status import HeartbeatPayload

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS_DIR = ROOT / "contracts"
STATION_OPENAPI = ROOT / "docs" / "api" / "openapi.yaml"
FLEET_OPENAPI = ROOT / "docs" / "api" / "fleet-openapi.yaml"
FLEET_WEB_SCHEMA = ROOT / "web" / "src" / "lib" / "api" / "fleet-schema.d.ts"

#: Minimum number of valid and invalid fixtures required per contract (ADR-0042).
MIN_EXAMPLES_PER_POLARITY = 2


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _example_cases() -> list[tuple[export_contracts.ContractSpec, Path, bool]]:
    cases: list[tuple[export_contracts.ContractSpec, Path, bool]] = []
    for spec in export_contracts.CONTRACTS:
        examples_dir = CONTRACTS_DIR / spec.name / "examples"
        for path in sorted(examples_dir.glob("*.json")):
            if path.name.startswith("valid_"):
                cases.append((spec, path, True))
            elif path.name.startswith("invalid_"):
                cases.append((spec, path, False))
            else:
                msg = f"Unexpected example filename (must start with valid_ or invalid_): {path}"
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

        frozen_dir = ROOT / "services" / "fleet" / "tests" / "fixtures" / "reports"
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

    def test_contracts_readme_mentions_web_api_type_regeneration(self) -> None:
        readme = (CONTRACTS_DIR / "README.md").read_text(encoding="utf-8")
        assert "pnpm run gen:api" in readme
        assert "web/src/lib/api/fleet-schema.d.ts" in readme


@pytest.mark.unit
class TestServiceStatusRuntimeAlignment:
    """service-status contract matches Station API, Recorder, and HeartbeatPublisher (F2, F4)."""

    def test_valid_recorder_example_matches_station_api_activity(self) -> None:
        raw = _load_json(
            CONTRACTS_DIR / "service-status" / "examples" / "valid_recorder_recording.json"
        )
        beat = HeartbeatPayload.model_validate(raw)

        activity = activity_from_beat(beat, last_segment_at=None)
        assert activity.state == "recording"
        assert activity.segment_count == 420
        assert activity.restart_count == 0
        assert activity.restart_limit == 5
        assert activity.failure_reason is None

        beats = Heartbeats(available=True, by_instance={beat.instance_id: beat})
        assert clock_synced(beats) is True

        assert beat.health["status"] in ("ok", "error")
        assert beat.health.get("live") is True
        for name, comp in beat.health.get("components", {}).items():
            assert isinstance(comp.get("required"), bool), (
                f"health.components.{name} must include boolean 'required' (HealthMonitor)"
            )

    def test_valid_controller_example_matches_station_api_status(self) -> None:
        raw = _load_json(
            CONTRACTS_DIR
            / "service-status"
            / "examples"
            / "valid_controller_with_host_resources.json"
        )
        beat = HeartbeatPayload.model_validate(raw)

        comp = service_component("controller", "controller", beat)
        assert comp.state == "running"
        assert comp.message is None

        assert beat.health["status"] in ("ok", "error")
        assert beat.health.get("live") is True
        for name, entry in beat.health.get("components", {}).items():
            assert isinstance(entry.get("required"), bool), (
                f"health.components.{name} must include boolean 'required' (HealthMonitor)"
            )

    def test_service_status_spec_and_schema_match_health_monitor_and_recorder_meta(self) -> None:
        spec_text = (ROOT / "docs" / "arch" / "contracts" / "service_status.md").read_text(
            encoding="utf-8"
        )
        for key in (
            "active",
            "segments_promoted",
            "watchdog_restarts",
            "watchdog_max_restarts",
            "watchdog_giving_up",
            "watchdog_last_failure",
            "clock_synchronized",
            "oom_score_adj",
        ):
            assert f"`{key}`" in spec_text, f"service_status.md missing meta.recording key `{key}`"

        assert '"degraded"' not in spec_text
        assert "`live`" in spec_text
        assert "`required`" in spec_text

        health_desc = HeartbeatPayload.model_fields["health"].description or ""
        assert "degraded" not in health_desc
        assert "live" in health_desc
        assert "required" in health_desc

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


@pytest.mark.unit
class TestContractHygieneAndValidation:
    """Formatting, strict date-time checks, single-fault fixtures, and regex bounds (F5, F8, F9)."""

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
            CONTRACTS_DIR / "segment-journal" / "examples" / "valid_processed_wav_with_gap.json"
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
        assert (
            CONTRACTS_DIR / "fleet-report" / "examples" / "invalid_zero_protocol_version.json"
        ).is_file()
        assert (
            CONTRACTS_DIR / "fleet-report" / "examples" / "invalid_negative_dropped_count.json"
        ).is_file()
        assert (
            CONTRACTS_DIR / "recorder-config" / "examples" / "invalid_zero_revision.json"
        ).is_file()
        assert (
            CONTRACTS_DIR / "recorder-config" / "examples" / "invalid_zero_sample_rate.json"
        ).is_file()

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

    def test_contract_docs_use_uv_run_for_exporter(self) -> None:
        for doc_path in (CONTRACTS_DIR / "README.md", ROOT / "scripts" / "export_contracts.py"):
            text = doc_path.read_text(encoding="utf-8")
            assert "uv run python scripts/export_contracts.py" in text
            bare = re.findall(r"(?<!uv run )python scripts/export_contracts\.py", text)
            assert bare == [], f"Found bare python invocation in {doc_path}: {bare}"


@pytest.mark.unit
class TestRound2SchemaInvariants:
    """Watchdog bounds / K-07 (F3) and ReleaseManifest regex portability / anchoring (F5)."""

    def test_recorder_config_rejects_segment_duration_above_watchdog_ceiling(self) -> None:
        schema = _load_json(CONTRACTS_DIR / "recorder-config" / "schema.json")
        payload = _load_json(
            CONTRACTS_DIR / "recorder-config" / "examples" / "valid_ultramic_384.json"
        )
        payload["stream"]["segment_duration_s"] = 120
        errors = list(_schema_validator(schema).iter_errors(payload))
        assert len(errors) == 1, f"Expected schema to reject segment_duration_s=120, got {errors}"
        with pytest.raises(ValidationError) as exc_info:
            RecorderConfig.model_validate(payload)
        assert exc_info.value.error_count() == 1

        fixture = (
            CONTRACTS_DIR / "recorder-config" / "examples" / "invalid_segment_exceeds_watchdog.json"
        )
        assert fixture.is_file(), "Missing invalid_segment_exceeds_watchdog.json fixture"

    def test_recorder_config_rejects_stall_timeout_above_systemd_watchdog(self) -> None:
        schema = _load_json(CONTRACTS_DIR / "recorder-config" / "schema.json")
        payload = _load_json(
            CONTRACTS_DIR / "recorder-config" / "examples" / "valid_ultramic_384.json"
        )
        payload["watchdog_stall_timeout_s"] = 180.0
        errors = list(_schema_validator(schema).iter_errors(payload))
        assert len(errors) == 1, f"Expected schema to reject 180s > WatchdogSec=90s, got {errors}"
        with pytest.raises(ValidationError) as exc_info:
            RecorderConfig.model_validate(payload)
        assert exc_info.value.error_count() == 1

    def test_recorder_config_enforces_k07_stall_timeout_covers_segment(self) -> None:
        payload = _load_json(
            CONTRACTS_DIR / "recorder-config" / "examples" / "valid_ultramic_384.json"
        )
        payload["stream"]["segment_duration_s"] = 60
        payload["watchdog_stall_timeout_s"] = 30.0
        with pytest.raises(ValidationError):
            RecorderConfig.model_validate(payload)

        payload["watchdog_stall_timeout_s"] = 70.0
        parsed = RecorderConfig.model_validate(payload)
        assert parsed.stream.segment_duration_s == 60
        assert parsed.watchdog_stall_timeout_s == 70.0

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
            path="birdnet/v2.4/model.onnx",
            source_url="https://example.invalid/models/v2.4/model.onnx?rev=1#sha",
            size_bytes=128,
            sha256="a" * 64,
            license="MIT",
        )
        assert asset.source_url.startswith("https://")
