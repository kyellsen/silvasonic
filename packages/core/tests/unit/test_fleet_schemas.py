"""The fleet shapes and the fleet contract say the same thing (ADR-0047).

``docs/api/fleet-openapi.yaml`` is the contract, ``silvasonic.core.schemas.fleet``
proposes its shapes.  These tests keep the two from drifting: the contract's
example report passes the model, what the model writes passes the contract,
and both name the same fields.
"""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas import fleet

API_DIR = Path(__file__).resolve().parents[4] / "docs" / "api"
FLEET_URI = "fleet-openapi.yaml"
STATION_URI = "openapi.yaml"

#: Model → the contract schema it implements.
MODELS: dict[type[BaseModel], str] = {
    fleet.StationReport: "StationReport",
    fleet.AlertCounts: "AlertCounts",
    fleet.FleetStation: "FleetStation",
    fleet.StationRegister: "StationRegister",
    fleet.StationLifecycleUpdate: "StationLifecycleUpdate",
    fleet.ReportSample: "ReportSample",
    fleet.StationToken: "StationToken",
    fleet.StationTokenCreate: "StationTokenCreate",
    fleet.StationTokenCreated: "StationTokenCreated",
    fleet.FleetAlert: "FleetAlert",
}


def _load(name: str) -> dict[str, Any]:
    return yaml.safe_load((API_DIR / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def documents() -> dict[str, dict[str, Any]]:
    """The fleet contract and the station contract it refers to."""
    return {FLEET_URI: _load(FLEET_URI), STATION_URI: _load(STATION_URI)}


@pytest.fixture(scope="module")
def registry(documents: dict[str, dict[str, Any]]) -> Registry:
    """Both documents under the names the fleet contract's ``$ref`` use."""
    return Registry().with_resources(
        (uri, Resource.from_contents(document, default_specification=DRAFT202012))
        for uri, document in documents.items()
    )


def _validator(registry: Registry, schema_name: str) -> Any:
    """A validator for one schema of the fleet contract.

    ``Any``: jsonschema builds its validator classes at runtime.
    """
    return Draft202012Validator(
        {"$ref": f"{FLEET_URI}#/components/schemas/{schema_name}"}, registry=registry
    )


def _resolve(documents: dict[str, dict[str, Any]], uri: str, node: dict[str, Any]) -> Any:
    """Follow ``$ref`` chains, within a document and into the station contract."""
    while "$ref" in node:
        target, _, pointer = node["$ref"].partition("#/")
        uri = target or uri
        resolved: Any = documents[uri]
        for part in pointer.split("/"):
            resolved = resolved[part]
        node = resolved
    return uri, node


def _properties(documents: dict[str, dict[str, Any]], schema_name: str) -> set[str]:
    """Every property the contract schema names, through ``allOf`` and ``$ref``."""
    names: set[str] = set()
    pending = [(FLEET_URI, documents[FLEET_URI]["components"]["schemas"][schema_name])]
    while pending:
        uri, node = _resolve(documents, *pending.pop())
        names.update(node.get("properties", {}))
        pending.extend((uri, part) for part in node.get("allOf", []))
    return names


def _example_report(documents: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return documents[FLEET_URI]["components"]["examples"]["StationReport"]["value"]


@pytest.mark.unit
class TestFleetContract:
    """The contract document holds together."""

    def test_every_reference_resolves(self, documents: dict[str, dict[str, Any]]) -> None:
        """No ``$ref`` of the fleet contract points at nothing, in either document."""

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                if "$ref" in node:
                    _resolve(documents, FLEET_URI, {"$ref": node["$ref"]})
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(documents[FLEET_URI])

    def test_station_documents_are_referenced_not_copied(
        self, documents: dict[str, dict[str, Any]]
    ) -> None:
        """The fleet contract defines no schema the station contract owns."""
        fleet_schemas = set(documents[FLEET_URI]["components"]["schemas"])
        station_schemas = set(documents[STATION_URI]["components"]["schemas"])
        assert fleet_schemas.isdisjoint(station_schemas)

    def test_every_operation_declares_maturity_and_role(
        self, documents: dict[str, dict[str, Any]]
    ) -> None:
        """Each operation says whether stage 1 builds it and who may call it."""
        methods = {"get", "post", "put", "patch", "delete"}
        for path, item in documents[FLEET_URI]["paths"].items():
            for method in methods & set(item):
                operation = item[method]
                assert operation["x-maturity"] in {"core", "planned"}, (path, method)
                assert operation["x-required-role"] in {"public", "station", "viewer", "admin"}

    def test_example_report_conforms_to_the_contract(
        self, documents: dict[str, dict[str, Any]], registry: Registry
    ) -> None:
        """The example a reader sees is a report the server would accept."""
        errors = list(_validator(registry, "StationReport").iter_errors(_example_report(documents)))
        assert errors == []

    def test_station_documents_are_checked_with_the_station_contract(
        self, documents: dict[str, dict[str, Any]], registry: Registry
    ) -> None:
        """A value the station contract forbids is refused inside a report too."""
        example = json.loads(json.dumps(_example_report(documents)))
        example["microphones"][0]["connection_state"] = "plugged"
        del example["storage"]["thresholds"]
        errors = list(_validator(registry, "StationReport").iter_errors(example))
        assert len(errors) == 2


@pytest.mark.unit
class TestFleetSchemas:
    """The proposed models implement the contract."""

    @pytest.mark.parametrize(("model", "schema_name"), MODELS.items())
    def test_model_and_contract_name_the_same_fields(
        self,
        documents: dict[str, dict[str, Any]],
        model: type[BaseModel],
        schema_name: str,
    ) -> None:
        """A field added on one side fails here until the other follows."""
        assert set(model.model_fields) == _properties(documents, schema_name)

    def test_example_report_passes_the_model(self, documents: dict[str, dict[str, Any]]) -> None:
        """The contract's example builds a ``StationReport`` with its station documents."""
        report = fleet.StationReport.model_validate(_example_report(documents))
        assert report.station.name == "Garten Nord"
        assert report.microphones is not None
        assert [microphone.recording.state for microphone in report.microphones] == [
            "recording",
            "recording",
        ]
        assert report.storage is not None
        assert report.storage.days_until_cleanup == pytest.approx(9.07)

    def test_what_the_model_writes_conforms_to_the_contract(
        self, documents: dict[str, dict[str, Any]], registry: Registry
    ) -> None:
        """A report that went through the model is still a report of the contract."""
        report = fleet.StationReport.model_validate(_example_report(documents))
        written = json.loads(report.model_dump_json())
        assert list(_validator(registry, "StationReport").iter_errors(written)) == []

    def test_a_station_wraps_its_report(
        self, documents: dict[str, dict[str, Any]], registry: Registry
    ) -> None:
        """``FleetStation`` as the server answers it conforms to the contract."""
        report = fleet.StationReport.model_validate(_example_report(documents))
        station = fleet.FleetStation(
            id=report.station.id,
            name=report.station.name,
            state="ok",
            first_report_at=report.sent_at,
            last_report_at=report.sent_at,
            silent_since=None,
            clock_offset_s=0.4,
            alerts=fleet.AlertCounts(critical_count=0, warning_count=0),
            report=report,
        )
        written = json.loads(station.model_dump_json())
        assert list(_validator(registry, "FleetStation").iter_errors(written)) == []

    def test_parts_the_station_could_not_produce_are_null(
        self, documents: dict[str, dict[str, Any]], registry: Registry
    ) -> None:
        """A report with only its identity is valid on both sides."""
        example = _example_report(documents) | {
            "status": None,
            "microphones": None,
            "storage": None,
            "detection_timeline": None,
        }
        assert list(_validator(registry, "StationReport").iter_errors(example)) == []
        report = fleet.StationReport.model_validate(example)
        assert report.status is None
        assert report.microphones is None

    def test_alerts_is_optional_and_defaults_to_none(
        self, documents: dict[str, dict[str, Any]], registry: Registry
    ) -> None:
        """A station predating Phase 6b omits ``alerts``; both sides accept it."""
        example = {k: v for k, v in _example_report(documents).items() if k != "alerts"}
        assert list(_validator(registry, "StationReport").iter_errors(example)) == []
        report = fleet.StationReport.model_validate(example)
        assert report.alerts is None

    def test_station_alerts_are_validated_against_the_station_contract(
        self, documents: dict[str, dict[str, Any]], registry: Registry
    ) -> None:
        """A report carrying station alerts validates on both sides; invalid ones are refused."""
        alert = {
            "id": "0193a000-0000-7000-8000-0000000000ff",
            "code": "storage.critical",
            "severity": "critical",
            "state": "active",
            "subject": None,
            "params": {"used_percent": 92.5},
            "raised_at": "2027-01-01T06:25:00Z",
            "acknowledged_at": None,
            "acknowledged_by": None,
            "resolved_at": None,
        }
        example = _example_report(documents) | {"alerts": [alert]}
        assert list(_validator(registry, "StationReport").iter_errors(example)) == []
        report = fleet.StationReport.model_validate(example)
        assert report.alerts is not None
        assert len(report.alerts) == 1
        assert report.alerts[0].code == "storage.critical"

        broken = _example_report(documents) | {"alerts": [alert | {"severity": "urgent"}]}
        assert list(_validator(registry, "StationReport").iter_errors(broken)) != []
        with pytest.raises(ValidationError):
            fleet.StationReport.model_validate(broken)

    def test_storage_from_a_station_before_held_bytes_is_read(
        self, documents: dict[str, dict[str, Any]]
    ) -> None:
        """A station not updated yet sends ``storage`` without ``held_for_archive_bytes``.

        The fleet server validates every report, and every stored one again on
        each alert pass; refusing it would make every such station silent.
        """
        example = _example_report(documents)
        storage = {k: v for k, v in example["storage"].items() if k != "held_for_archive_bytes"}
        example = example | {"storage": storage}
        report = fleet.StationReport.model_validate(example)
        assert report.storage is not None
        assert report.storage.held_for_archive_bytes == 0

    def test_a_report_without_identity_is_refused(
        self, documents: dict[str, dict[str, Any]]
    ) -> None:
        """``station`` is the one part that cannot be missing."""
        example = _example_report(documents) | {"station": None}
        with pytest.raises(ValidationError):
            fleet.StationReport.model_validate(example)

    def test_dropped_count_cannot_be_negative(self, documents: dict[str, dict[str, Any]]) -> None:
        """The count of undelivered reports starts at zero."""
        example = _example_report(documents) | {"dropped_count": -1}
        with pytest.raises(ValidationError):
            fleet.StationReport.model_validate(example)

    def test_example_location_is_coarse(self, documents: dict[str, dict[str, Any]]) -> None:
        """The example shows what leaves a station: two decimals, no elevation."""
        report = fleet.StationReport.model_validate(_example_report(documents))
        location = report.station.location
        assert location is not None
        assert location.elevation_m is None
        for value in (location.latitude, location.longitude):
            assert round(value, fleet.LOCATION_DECIMALS) == value

    def test_token_name_must_be_given(self) -> None:
        """A token without a name cannot be told from the next one."""
        with pytest.raises(ValidationError):
            fleet.StationTokenCreate(name="")

    @pytest.mark.parametrize("name", ["severity", "state", "subject"])
    def test_an_alert_takes_its_shapes_from_the_station_contract(self, name: str) -> None:
        """``FleetAlert`` is the station's ``Alert`` plus a station, with the same types."""
        assert (
            fleet.FleetAlert.model_fields[name].annotation == v1.Alert.model_fields[name].annotation
        )

    def test_a_prepared_station_without_report_conforms_to_the_contract(
        self, documents: dict[str, dict[str, Any]], registry: Registry
    ) -> None:
        """Before its first report, a prepared station has null report fields and state pending."""
        report = fleet.StationReport.model_validate(_example_report(documents))
        station = fleet.FleetStation(
            id=report.station.id,
            name="Bench Station",
            state="pending",
            first_report_at=None,
            last_report_at=None,
            silent_since=None,
            clock_offset_s=None,
            alerts=fleet.AlertCounts(critical_count=0, warning_count=0),
            report=None,
            lifecycle="prepared",
            group="north-ridge",
            prepared_at=report.sent_at,
            registered_name="Bench Station",
        )
        written = json.loads(station.model_dump_json())
        assert list(_validator(registry, "FleetStation").iter_errors(written)) == []

    def test_legacy_fleet_station_fixture_without_new_optional_fields_still_validates(
        self, documents: dict[str, dict[str, Any]], registry: Registry
    ) -> None:
        """R7: a response shaped like today's contract (no new fields) remains valid."""
        example = _example_report(documents)
        legacy = {
            "id": example["station"]["id"],
            "name": example["station"]["name"],
            "state": "ok",
            "first_report_at": example["sent_at"],
            "last_report_at": example["sent_at"],
            "silent_since": None,
            "clock_offset_s": 0.4,
            "alerts": {"critical_count": 0, "warning_count": 0},
            "report": example,
        }
        assert list(_validator(registry, "FleetStation").iter_errors(legacy)) == []
        parsed = fleet.FleetStation.model_validate(legacy)
        assert parsed.lifecycle == "reporting"
        assert parsed.group is None
        assert parsed.prepared_at is None
        assert parsed.registered_name is None

    def test_station_register_validates_name_and_group(
        self, documents: dict[str, dict[str, Any]], registry: Registry
    ) -> None:
        """StationRegister accepts valid name and group (defaulting group to 'default')."""
        default_group = fleet.StationRegister(name="Meadow 1")
        assert default_group.group == "default"
        written = json.loads(default_group.model_dump_json())
        assert list(_validator(registry, "StationRegister").iter_errors(written)) == []

        with pytest.raises(ValidationError):
            fleet.StationRegister(name="")
        with pytest.raises(ValidationError):
            fleet.StationRegister(name="x" * 101)
        for bad_group in ("", "North", "with space", "bad_under", "a" * 41):
            with pytest.raises(ValidationError):
                fleet.StationRegister(name="Meadow 1", group=bad_group)

    def test_station_lifecycle_update_allows_only_delivered_and_retired(
        self, documents: dict[str, dict[str, Any]], registry: Registry
    ) -> None:
        """PATCH /stations/{id} accepts only 'delivered' or 'retired'."""
        for target in ("delivered", "retired"):
            model = fleet.StationLifecycleUpdate(lifecycle=target)
            written = json.loads(model.model_dump_json())
            assert list(_validator(registry, "StationLifecycleUpdate").iter_errors(written)) == []
        for disallowed in ("prepared", "reporting", "active", ""):
            with pytest.raises(ValidationError):
                fleet.StationLifecycleUpdate.model_validate({"lifecycle": disallowed})

    def test_station_software_slot_travels_in_report_and_older_server_accepts_it(
        self, documents: dict[str, dict[str, Any]], registry: Registry
    ) -> None:
        """R6: software.slot validates in StationReport and is ignored cleanly by base-era model."""
        import copy
        import uuid as _uuid

        from pydantic import AwareDatetime

        with_slot = copy.deepcopy(_example_report(documents))
        with_slot["station"]["software"]["slot"] = {"booted": "b", "accepted": True}

        # 1. Newer contract & model accept software.slot and preserve it.
        assert list(_validator(registry, "StationReport").iter_errors(with_slot)) == []
        parsed = fleet.StationReport.model_validate(with_slot)
        assert parsed.station.software.slot == v1.StationSlot(booted="b", accepted=True)

        # 2. Older station without software.slot still validates on newer model.
        without_slot = copy.deepcopy(_example_report(documents))
        without_slot["station"]["software"].pop("slot", None)
        assert list(_validator(registry, "StationReport").iter_errors(without_slot)) == []
        parsed_old = fleet.StationReport.model_validate(without_slot)
        assert parsed_old.station.software.slot is None

        # 3. Older server (base commit StationSoftware without `slot`) accepts reports with `slot`.
        class BaseStationSoftware(BaseModel):
            version: str
            api_version: str

        class BaseStation(BaseModel):
            id: _uuid.UUID
            name: str
            location: v1.Location | None
            timezone: str | None
            language: str
            software: BaseStationSoftware
            hardware: v1.StationHardware
            created_at: AwareDatetime

        class BaseStationReport(BaseModel):
            protocol_version: int = 1
            id: _uuid.UUID
            sent_at: AwareDatetime
            station: BaseStation
            status: v1.StationStatus | None
            microphones: list[v1.Microphone] | None
            storage: v1.Storage | None
            detection_timeline: v1.DetectionTimeline | None
            alerts: list[v1.Alert] | None = None
            dropped_count: int

        accepted = BaseStationReport.model_validate(with_slot)
        assert accepted.station.software.version == with_slot["station"]["software"]["version"]
        with_null_slot = copy.deepcopy(with_slot)
        with_null_slot["station"]["software"]["slot"] = None
        assert BaseStationReport.model_validate(with_null_slot).station.id == accepted.station.id
