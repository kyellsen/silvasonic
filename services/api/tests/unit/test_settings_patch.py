"""Unit tests: a settings merge patch judged against its model (``silvasonic.api.settings_patch``).

The contract and the route must accept the same patches: the fields the
contract marks ``readOnly`` are :data:`READ_ONLY`, and each section's patch
schema lists exactly the fields an operator sets.
"""

from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml
from silvasonic.api.routes.settings import SECTIONS
from silvasonic.api.settings_patch import READ_ONLY, leaves, merge, patch_errors, value_at
from silvasonic.core.schemas.settings import station_only_fields

CONTRACT = Path(__file__).resolve().parents[4] / "docs" / "api" / "openapi.yaml"

#: The contract's schema of each section, and of a patch of it.
SCHEMAS = {
    "recording": ("RecordingSettings", "RecordingSettingsPatch"),
    "storage": ("StorageSettings", "StorageSettingsPatch"),
    "sync": ("SyncSettings", "SyncSettingsPatch"),
    "birdnet": ("BirdnetSettings", "BirdnetSettingsPatch"),
    "bats": ("BatsSettings", "BatsSettingsPatch"),
}


@cache
def _schemas() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    return loaded["components"]["schemas"]


def _patch_fields(name: str) -> set[str]:
    """The fields a patch schema lets through: its own, or those of the schema it extends."""
    schema = _schemas()[name]
    if "allOf" in schema:
        assert schema.get("unevaluatedProperties") is False, name
        target = schema["allOf"][0]["$ref"].rsplit("/", 1)[-1]
        return set(_schemas()[target]["properties"])
    assert schema.get("additionalProperties") is False, name
    return set(schema["properties"])


def _codes(model: Any, patch: dict[str, Any], section: str = "") -> list[tuple[str, str]]:
    errors = patch_errors(model, patch, read_only=READ_ONLY.get(section, frozenset()))
    return [(error.pointer, error.code) for error in errors]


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
        """Model fields, minus read-only and station-only ones, are the patch schema's."""
        model = SECTIONS[section]
        writable = (
            set(model.model_fields)
            - READ_ONLY.get(section, frozenset())
            - station_only_fields(model)
        )
        assert _patch_fields(SCHEMAS[section][1]) == writable


@pytest.mark.unit
class TestPatchErrors:
    """Keys and values judged on their own, at every level."""

    def test_a_valid_patch_has_none(self) -> None:
        """Fields of the model, values of their types, nested ones too."""
        sync = SECTIONS["sync"]
        patch = {
            "bandwidth_limit_bytes_per_s": None,
            "window": {"start": "22:00"},
            "archive": {"budget_bytes": 10, "budget_start": "2027-01-01", "release_silent": []},
        }
        assert _codes(sync, patch, "sync") == []
        assert _codes(SECTIONS["storage"], {"warning_percent": 60}, "storage") == []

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
            ("bats", {"trigger_threshold_db": "20"}, [("/trigger_threshold_db", "invalid_type")]),
            ("bats", {"trigger_threshold_db": True}, [("/trigger_threshold_db", "invalid_type")]),
            ("bats", {"thread_count": 1.5}, [("/thread_count", "invalid_type")]),
            ("bats", {"thread_count": None}, [("/thread_count", "invalid_type")]),
            ("recording", {"auto_enrollment": 1}, [("/auto_enrollment", "invalid_type")]),
            ("recording", {"auto_enrollment": "true"}, [("/auto_enrollment", "invalid_type")]),
            ("birdnet", {"model": "birdnet-9"}, [("/model", "not_allowed")]),
            ("birdnet", {"min_confidence": 0}, [("/min_confidence", "out_of_range")]),
            ("sync", {"window": {"start": "25:00"}}, [("/window/start", "invalid_format")]),
            ("sync", {"window": "always"}, [("/window", "invalid")]),
            (
                "sync",
                {"archive": {"budget_start": "tomorrow"}},
                [("/archive/budget_start", "invalid")],  # date errors are unmapped in problems.py
            ),
            (
                "sync",
                {"archive": {"release_silent": "mic"}},
                [("/archive/release_silent", "invalid")],
            ),
            ("storage", {"warning_percent": float("nan")}, [("/warning_percent", "invalid_type")]),
        ],
        ids=[
            "unknown-field",
            "unknown-nested-field",
            "unknown-archive-field",
            "read-only",
            "read-only-sync",
            "station-only-config",
            "station-only-type",
            "string-number",
            "boolean-number",
            "fraction-integer",
            "null-not-nullable",
            "number-boolean",
            "string-boolean",
            "unknown-model",
            "below-floor",
            "bad-time",
            "string-window",
            "bad-date",
            "string-list",
            "nan",
        ],
    )
    def test_refused(
        self, section: str, patch: dict[str, Any], expected: list[tuple[str, str]]
    ) -> None:
        """Each fault named where it is, with the contract's code."""
        assert [(pointer, code) for pointer, code in _codes(SECTIONS[section], patch, section)][
            : len(expected)
        ] == expected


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
