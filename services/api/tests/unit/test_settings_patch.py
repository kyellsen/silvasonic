"""Unit tests: a settings merge patch judged against its model (``silvasonic.api.settings_patch``).

The contract and the route must accept the same patches: the fields the
contract marks ``readOnly`` are :data:`READ_ONLY`, each section's patch
schema lists exactly the fields an operator sets, less those :data:`HELD`,
and the bounds an operator keeps are core's constants.
"""

from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml
from annotated_types import Le
from pydantic import BaseModel, ValidationError
from silvasonic.api.routes.settings import SECTIONS
from silvasonic.api.settings_patch import (
    HELD,
    READ_ONLY,
    THRESHOLDS,
    horizon_lowered,
    leaves,
    lowered_thresholds,
    merge,
    merged_errors,
    operator_errors,
    patch_errors,
    value_at,
)
from silvasonic.core.schemas.settings import (
    API_DETECTION_MIN_AGE_DAYS,
    API_STORAGE_THRESHOLD_BOUNDS,
    ArchiveSettings,
    StorageSettings,
    TimeWindow,
    station_only_fields,
)

CONTRACT = Path(__file__).resolve().parents[4] / "docs" / "api" / "openapi.yaml"

#: The contract's schema of each section, and of a patch of it.
SCHEMAS = {
    "recording": ("RecordingSettings", "RecordingSettingsPatch"),
    "storage": ("StorageSettings", "StorageSettingsPatch"),
    "sync": ("SyncSettings", "SyncSettingsPatch"),
    "birdnet": ("BirdnetSettings", "BirdnetSettingsPatch"),
    "bats": ("BatsSettings", "BatsSettingsPatch"),
}

#: The thresholds the Janitor starts its modes at, as the seeder stores them.
SEEDED = {"warning_percent": 70.0, "critical_percent": 80.0, "emergency_percent": 90.0}


@cache
def _schemas() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    return loaded["components"]["schemas"]


def _property_list(schema: dict[str, Any], name: str) -> set[str]:
    """The fields of a patch schema: an explicit list, nothing else let through.

    openapi-typescript reads every property with a ``default`` as required,
    and ``allOf`` with ``unevaluatedProperties`` as the section itself: a
    patch schema lists its fields, by ``$ref`` or inline without a default.
    """
    assert "allOf" not in schema, name
    assert schema.get("additionalProperties") is False, name
    for field, spec in schema["properties"].items():
        assert "default" not in spec, (name, field)
    return set(schema["properties"])


def _codes(section: str, patch: dict[str, Any]) -> list[tuple[str, str]]:
    errors = patch_errors(
        SECTIONS[section],
        patch,
        read_only=READ_ONLY.get(section, frozenset()),
        held=HELD.get(section, frozenset()),
    )
    return [(error.pointer, error.code) for error in errors]


def _operator(section: str, patch: dict[str, Any]) -> list[tuple[str, str]]:
    return [(error.pointer, error.code) for error in operator_errors(section, patch)]


def _maximum(model: type[BaseModel], field: str) -> Any:
    return next(meta.le for meta in model.model_fields[field].metadata if isinstance(meta, Le))


@pytest.mark.unit
class TestBoundToTheContract:
    """What the route refuses and what the contract leaves out are the same fields."""

    def test_every_served_section_has_a_patch_schema(self) -> None:
        """No section is writable without its schema in the contract."""
        assert set(SCHEMAS) == set(SECTIONS)
        patch = _schemas()["SettingsPatch"]
        named = {ref["$ref"].rsplit("/", 1)[-1] for ref in patch["anyOf"]}
        assert named == {patch_name for _, patch_name in SCHEMAS.values()}

    @pytest.mark.parametrize("section", sorted(SCHEMAS))
    def test_read_only_fields_match(self, section: str) -> None:
        """``READ_ONLY`` is what the contract marks ``readOnly``."""
        properties = _schemas()[SCHEMAS[section][0]]["properties"]
        marked = {name for name, spec in properties.items() if spec.get("readOnly")}
        assert READ_ONLY.get(section, frozenset()) == marked

    @pytest.mark.parametrize("section", sorted(SCHEMAS))
    def test_patch_schema_lists_the_writable_fields(self, section: str) -> None:
        """Model fields, minus read-only, held and station-only ones, are the patch schema's."""
        model = SECTIONS[section]
        held = {path[0] for path in HELD.get(section, frozenset()) if len(path) == 1}
        writable = (
            set(model.model_fields)
            - READ_ONLY.get(section, frozenset())
            - held
            - station_only_fields(model)
        )
        name = SCHEMAS[section][1]
        assert _property_list(_schemas()[name], name) == writable

    def test_nested_patch_schemas(self) -> None:
        """``window`` and ``archive`` list their fields too; ``release_silent`` is held."""
        sync = _schemas()["SyncSettingsPatch"]["properties"]
        archive = _property_list(sync["archive"], "archive")
        held = {path[1] for path in HELD["sync"] if path[0] == "archive"}
        assert archive == set(ArchiveSettings.model_fields) - held
        (window,) = (option for option in sync["window"]["anyOf"] if option.get("type") == "object")
        assert _property_list(window, "window") == set(TimeWindow.model_fields)

    def test_operator_bounds_are_cores(self) -> None:
        """The patch schema's bounds are core's constants, not numbers of their own."""
        storage = _schemas()["StorageSettingsPatch"]["properties"]
        for field, (low, high) in API_STORAGE_THRESHOLD_BOUNDS.items():
            assert (storage[field]["minimum"], storage[field]["maximum"]) == (low, high)
        horizon = storage["detection_max_age_days"]["anyOf"]
        assert {
            "type": "integer",
            "minimum": API_DETECTION_MIN_AGE_DAYS,
            "maximum": _maximum(StorageSettings, "detection_max_age_days"),
        } in horizon

    @pytest.mark.parametrize(
        ("schema", "model", "field"),
        [
            ("RecordingSettings", SECTIONS["recording"], "max_microphones"),
            ("SyncSettings", SECTIONS["sync"], "bandwidth_limit_bytes_per_s"),
            ("ArchiveSettings", ArchiveSettings, "budget_bytes"),
            ("StorageSettings", StorageSettings, "detection_max_age_days"),
        ],
    )
    def test_integer_caps_match(self, schema: str, model: type[BaseModel], field: str) -> None:
        """Every integer an operator sets has a maximum, in the model and the contract alike."""
        assert _schemas()[schema]["properties"][field]["maximum"] == _maximum(model, field)


@pytest.mark.unit
class TestPatchErrors:
    """Keys and values judged on their own, at every level."""

    def test_a_valid_patch_has_none(self) -> None:
        """Fields of the model, values of their types, nested ones too."""
        patch = {
            "bandwidth_limit_bytes_per_s": None,
            "window": {"start": "22:00"},
            "archive": {"budget_bytes": 10, "budget_start": "2027-01-01"},
        }
        assert _codes("sync", patch) == []
        assert _codes("storage", {"detection_max_age_days": 30, "warning_percent": 60}) == []

    @pytest.mark.parametrize(
        ("section", "patch", "expected"),
        [
            ("bats", {"trigger_threshold": 20}, [("/trigger_threshold", "invalid")]),
            ("sync", {"window": {"begin": "22:00"}}, [("/window/begin", "invalid")]),
            ("sync", {"archive": {"budget": 1}}, [("/archive/budget", "invalid")]),
            ("storage", {"index_interval_s": 5}, [("/index_interval_s", "not_allowed")]),
            ("sync", {"poll_interval_s": 60}, [("/poll_interval_s", "not_allowed")]),
            ("sync", {"remote_config": {"url": "x"}}, [("/remote_config", "not_allowed")]),
            ("sync", {"remote_type": "webdav"}, [("/remote_type", "not_allowed")]),
            (
                "sync",
                {"archive": {"release_silent": []}},
                [("/archive/release_silent", "not_allowed")],
            ),
            ("bats", {"trigger_threshold_db": "20"}, [("/trigger_threshold_db", "invalid_type")]),
            ("bats", {"trigger_threshold_db": True}, [("/trigger_threshold_db", "invalid_type")]),
            ("bats", {"thread_count": 1.5}, [("/thread_count", "invalid_type")]),
            ("bats", {"thread_count": None}, [("/thread_count", "invalid_type")]),
            ("recording", {"auto_enrollment": 1}, [("/auto_enrollment", "invalid_type")]),
            ("recording", {"auto_enrollment": "true"}, [("/auto_enrollment", "invalid_type")]),
            ("recording", {"max_microphones": 33}, [("/max_microphones", "out_of_range")]),
            ("birdnet", {"model": "birdnet-9"}, [("/model", "not_allowed")]),
            ("birdnet", {"min_confidence": 0}, [("/min_confidence", "out_of_range")]),
            ("sync", {"window": {"start": "25:00"}}, [("/window/start", "invalid_format")]),
            ("sync", {"window": "always"}, [("/window", "invalid_type")]),
            (
                "sync",
                {"archive": {"budget_start": "tomorrow"}},
                [("/archive/budget_start", "invalid_format")],
            ),
            (
                "sync",
                {"archive": {"budget_bytes": "10"}},
                [("/archive/budget_bytes", "invalid_type")],
            ),
            (
                "sync",
                {"archive": {"budget_bytes": 10**400}},
                [("/archive/budget_bytes", "out_of_range")],
            ),
            (
                "sync",
                {"bandwidth_limit_bytes_per_s": 10**400},
                [("/bandwidth_limit_bytes_per_s", "out_of_range")],
            ),
            (
                "sync",
                {"bandwidth_limit_bytes_per_s": float("nan")},
                [("/bandwidth_limit_bytes_per_s", "invalid_type")],
            ),
            (
                "sync",
                {"window": {"begin": "1"}, "poll_interval_s": 1, "archive": {"budget": 1}},
                [
                    ("/window/begin", "invalid"),
                    ("/poll_interval_s", "not_allowed"),
                    ("/archive/budget", "invalid"),
                ],
            ),
        ],
        ids=[
            "unknown-field",
            "unknown-nested-field",
            "unknown-archive-field",
            "read-only",
            "read-only-sync",
            "station-only-config",
            "station-only-type",
            "held-release-silent",
            "string-number",
            "boolean-number",
            "fraction-integer",
            "null-not-nullable",
            "number-boolean",
            "string-boolean",
            "too-many-microphones",
            "unknown-model",
            "below-floor",
            "bad-time",
            "string-window",
            "bad-date",
            "string-budget",
            "huge-budget",
            "huge-bandwidth",
            "nan",
            "three-faults",
        ],
    )
    def test_refused(
        self, section: str, patch: dict[str, Any], expected: list[tuple[str, str]]
    ) -> None:
        """Each fault named where it is, with the contract's code, and nothing else."""
        assert _codes(section, patch) == expected


@pytest.mark.unit
class TestOperatorBounds:
    """What an operator sets through the API keeps tighter bounds than the stored model."""

    @pytest.mark.parametrize("field", THRESHOLDS)
    def test_floor(self, field: str) -> None:
        """At the floor a threshold is taken; just below it, refused."""
        low, _ = API_STORAGE_THRESHOLD_BOUNDS[field]
        assert _operator("storage", {field: low}) == []
        assert _operator("storage", {field: low - 0.1}) == [(f"/{field}", "out_of_range")]

    @pytest.mark.parametrize("field", THRESHOLDS)
    def test_cap(self, field: str) -> None:
        """At the cap a threshold is taken; just above it, refused."""
        _, high = API_STORAGE_THRESHOLD_BOUNDS[field]
        assert _operator("storage", {field: high}) == []
        assert _operator("storage", {field: high + 0.1}) == [(f"/{field}", "out_of_range")]

    def test_the_decided_bounds(self) -> None:
        """50 to 93, 60 to 94, 70 to 95."""
        assert API_STORAGE_THRESHOLD_BOUNDS == {
            "warning_percent": (50.0, 93.0),
            "critical_percent": (60.0, 94.0),
            "emergency_percent": (70.0, 95.0),
        }

    @pytest.mark.parametrize(
        ("days", "refused"),
        [(None, False), (0, False), (30, False), (3650, False), (1, True), (29, True)],
    )
    def test_detection_horizon(self, days: int | None, refused: bool) -> None:
        """Off (0, ``null``) or at least 30 days."""
        expected = [("/detection_max_age_days", "out_of_range")] if refused else []
        assert _operator("storage", {"detection_max_age_days": days}) == expected

    def test_other_sections_keep_their_models_bounds(self) -> None:
        """Only ``storage`` has bounds of its own."""
        assert _operator("bats", {"trigger_threshold_db": 3}) == []

    def test_the_stored_model_stays_wider(self) -> None:
        """Tests and ``defaults.override.yml`` may store thresholds the API refuses."""
        StorageSettings(warning_percent=1, critical_percent=2, emergency_percent=100)
        patch = {"warning_percent": 1, "critical_percent": 2, "emergency_percent": 3}
        assert _operator("storage", patch) == [
            (f"/{field}", "out_of_range") for field in THRESHOLDS
        ]


@pytest.mark.unit
class TestMergedRules:
    """Rules on the merged section the API keeps beyond the model's."""

    def test_an_empty_window_is_refused(self) -> None:
        """A window whose start is its end uploads nothing."""
        merged = {"window": {"start": "22:00", "end": "22:00"}}
        assert [e.pointer for e in merged_errors("sync", {"window": {"end": "22:00"}}, merged)] == [
            "/window"
        ]

    def test_only_when_the_patch_sets_the_window(self) -> None:
        """A window stored on the station does not block a change of something else."""
        merged = {"window": {"start": "22:00", "end": "22:00"}, "bandwidth_limit_bytes_per_s": 2048}
        assert merged_errors("sync", {"bandwidth_limit_bytes_per_s": 2048}, merged) == []
        assert merged_errors("sync", {"window": None}, {"window": None}) == []


@pytest.mark.unit
class TestWhatWouldBeDeleted:
    """Which valid change deletes stored data at once."""

    @pytest.mark.parametrize(
        ("after", "used", "reached"),
        [
            ({"warning_percent": 60.0}, 65.0, ["warning_percent"]),
            ({"warning_percent": 60.0}, 59.0, []),
            ({"warning_percent": 60.0}, 72.0, ["warning_percent"]),
            ({"critical_percent": 75.0}, 82.0, ["critical_percent"]),
            ({"emergency_percent": 85.0}, 92.0, ["emergency_percent"]),
            (
                {"warning_percent": 60.0, "critical_percent": 65.0},
                66.0,
                ["warning_percent", "critical_percent"],
            ),
            ({"warning_percent": 75.0}, 72.0, []),
            ({"warning_percent": 75.0}, 80.0, []),
            ({"emergency_percent": 85.0}, 85.0, ["emergency_percent"]),
            ({"critical_percent": 70.02}, 70.03, ["critical_percent"]),
            ({"critical_percent": 70.02}, 70.01, []),
        ],
        ids=[
            "now-reached",
            "still-below",
            "warning-already-above",
            "critical-already-above",
            "emergency-already-above",
            "two-reached",
            "raised",
            "raised-while-above",
            "at-threshold",
            "just-above-unrounded",
            "just-below-unrounded",
        ],
    )
    def test_lowered_thresholds(
        self, after: dict[str, float], used: float, reached: list[str]
    ) -> None:
        """A lowered threshold counts where the disk stands at or above its new value.

        The Janitor deletes down to the threshold, so a disk already above
        the old value loses recordings too: down to the new one.
        """
        assert lowered_thresholds(SEEDED, {**SEEDED, **after}, used) == reached

    @pytest.mark.parametrize(
        ("before", "after", "lowered"),
        [
            (None, 365, True),
            (0, 365, True),
            (400, 365, True),
            (365, 400, False),
            (365, 0, False),
            (0, None, False),
            (365, 365, False),
        ],
    )
    def test_horizon_lowered(self, before: int | None, after: int | None, lowered: bool) -> None:
        """A shorter horizon deletes; off (0, ``null``) keeps everything."""
        assert (
            horizon_lowered({"detection_max_age_days": before}, {"detection_max_age_days": after})
            is lowered
        )


@pytest.mark.unit
class TestMerge:
    """RFC 7396 as the station stores it: objects merged, ``null`` stored."""

    def test_objects_merge_and_values_replace(self) -> None:
        """A nested object keeps the keys the patch leaves out."""
        stored = {
            "window": {"start": "22:00", "end": "05:00"},
            "archive": {"release_silent": ["a"]},
        }
        patch = {"window": {"end": "06:00"}, "archive": {"release_silent": ["b"]}}
        assert merge(stored, patch) == {
            "window": {"start": "22:00", "end": "06:00"},
            "archive": {"release_silent": ["b"]},
        }

    def test_null_is_stored(self) -> None:
        """``null`` sets the field to ``null``; the key stays (ADR-0039 §2)."""
        assert merge({"window": {"start": "22:00", "end": "05:00"}}, {"window": None}) == {
            "window": None
        }

    def test_object_onto_null(self) -> None:
        """An object where ``null`` is stored is taken as it is."""
        assert merge({"window": None}, {"window": {"start": "22:00"}}) == {
            "window": {"start": "22:00"}
        }

    def test_leaves_and_values(self) -> None:
        """The paths a patch sets, and the value at a path."""
        patch = {"a": 1, "b": {"c": 2, "d": {}}, "e": None}
        assert list(leaves(patch)) == [("a",), ("b", "c"), ("b", "d"), ("e",)]
        assert value_at({"b": {"c": 2}}, ("b", "c")) == 2
        assert value_at({"b": None}, ("b", "c")) is None


@pytest.mark.unit
class TestStorageThresholds:
    """What the core model enforces on the thresholds on its own."""

    @pytest.mark.parametrize(
        "values",
        [(80, 70, 90), (70, 90, 80), (90, 80, 70), (70, 70, 90), (70, 90, 90), (80, 80, 80)],
        ids=[
            "critical-below-warning",
            "emergency-below-critical",
            "falling",
            "equal-low",
            "equal-high",
            "all-equal",
        ],
    )
    def test_order_is_enforced(self, values: tuple[float, float, float]) -> None:
        """No mode starts below the one before it: Panic never below Housekeeping."""
        with pytest.raises(ValidationError):
            StorageSettings(**dict(zip(THRESHOLDS, values, strict=True)))

    @pytest.mark.parametrize(
        "value", [0, 0.9, 100.1, -5], ids=["zero", "fraction", "above", "negative"]
    )
    @pytest.mark.parametrize("field", THRESHOLDS)
    def test_bounds_are_enforced(self, field: str, value: float) -> None:
        """Each threshold is a percent from 1 to 100; a fraction typed for a percent is refused."""
        with pytest.raises(ValidationError):
            StorageSettings(**{**SEEDED, field: value})
