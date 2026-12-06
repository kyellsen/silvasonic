"""How a settings section becomes what ``GET /settings`` answers, without a database."""

from collections.abc import Iterator, Mapping
from typing import Annotated, Any, get_args, get_origin

import pytest
from pydantic import BaseModel, Field
from silvasonic.api.redaction import is_secret_key
from silvasonic.api.routes.settings import (
    NOT_SERVED,
    SECTIONS,
    SERVED_SECTIONS,
    etag_of,
    public_values,
    read_section,
    scrub,
)
from silvasonic.core.database.models import SettingsSection
from silvasonic.core.schemas.bats import BatsSettings
from silvasonic.core.schemas.settings import (
    SETTINGS_SECTIONS,
    STATION_ONLY,
    SyncSettings,
    station_only_fields,
)

#: Open fields (``Any``, a dict) of the served sections that were reviewed and
#: may be served, as ``section.path``: none today.  An open field can hold a
#: credential under any name, so each one needs a decision: ``STATION_ONLY``,
#: or a place here.
REVIEWED_OPEN_FIELDS: frozenset[str] = frozenset()


def _is_open(annotation: Any) -> bool:
    """Whether a type admits keys or values of any shape: ``Any``, a dict, a mapping."""
    if annotation is Any:
        return True
    origin = get_origin(annotation)
    if origin is Annotated:
        return _is_open(get_args(annotation)[0])
    container = origin if origin is not None else annotation
    if isinstance(container, type) and issubclass(container, Mapping | dict):
        return True
    return any(_is_open(arg) for arg in get_args(annotation))


def _models_in(annotation: Any) -> Iterator[type[BaseModel]]:
    """The models a field's type names, through unions and lists."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield annotation
    for arg in get_args(annotation):
        yield from _models_in(arg)


def open_fields(model: type[BaseModel], prefix: str) -> Iterator[str]:
    """Every served field of ``model``, nested models included, whose type is open."""
    hidden = station_only_fields(model)
    for name, field in model.model_fields.items():
        if name in hidden:
            continue
        path = f"{prefix}.{name}"
        nested = list(_models_in(field.annotation))
        if nested:
            for inner in nested:
                yield from open_fields(inner, path)
        elif _is_open(field.annotation):
            yield path


@pytest.mark.unit
class TestSections:
    """Which sections are served, and with which fields."""

    def test_the_served_sections_are_named(self) -> None:
        """Exactly these, in this order, each the services' own model."""
        assert list(SECTIONS) == ["recording", "storage", "sync", "birdnet", "bats"]
        assert list(SECTIONS) == list(SERVED_SECTIONS)
        assert all(SECTIONS[name] is SETTINGS_SECTIONS[name] for name in SECTIONS)

    def test_every_core_section_is_decided(self) -> None:
        """A section added to core is served only once it is named here, or set aside."""
        assert set(SETTINGS_SECTIONS) == set(SERVED_SECTIONS) | set(NOT_SERVED)
        assert not set(SERVED_SECTIONS) & set(NOT_SERVED)

    def test_auth_is_never_served(self) -> None:
        """The default password is no settings section."""
        assert "auth" not in SECTIONS
        assert "auth" not in SETTINGS_SECTIONS

    def test_no_open_field_without_a_decision(self) -> None:
        """An ``Any`` or dict field is ``STATION_ONLY`` or reviewed, never served unseen."""
        found = {path for name, model in SECTIONS.items() for path in open_fields(model, name)}
        assert found == REVIEWED_OPEN_FIELDS

    def test_the_open_field_check_sees_one(self) -> None:
        """A model that gains an open field fails the check above."""

        class Later(SyncSettings):
            extra: dict[str, Any] = Field(default_factory=dict)
            options: Mapping[str, str] | None = None
            anything: Any = None
            hidden: Annotated[dict[str, Any], STATION_ONLY] = Field(default_factory=dict)

        assert set(open_fields(Later, "sync")) == {"sync.extra", "sync.options", "sync.anything"}

    def test_every_field_that_is_not_station_only_is_shown(self) -> None:
        """A field added to a model appears without a change in the API."""
        for name, model in SECTIONS.items():
            shown = set(public_values(name, model()))
            assert shown == set(model.model_fields) - station_only_fields(model), name

    def test_a_new_field_appears(self) -> None:
        """A model with one more field, as a later release brings, shows that field."""

        class Later(SyncSettings):
            clip_max_percent: float = 5.0
            api_token: Annotated[str, STATION_ONLY] = "t"

        values = public_values("sync", Later())
        assert values["clip_max_percent"] == 5.0
        assert "api_token" not in values

    def test_the_upload_target_is_station_only(self) -> None:
        """The target, credentials included, never leaves the station."""
        assert station_only_fields(SyncSettings) >= {"remote_type", "remote_name", "remote_config"}
        values = public_values(
            "sync", SyncSettings(remote_type="webdav", remote_config={"pass": "enc:x"})
        )
        assert not {"remote_type", "remote_name", "remote_config"} & set(values)


@pytest.mark.unit
class TestScrub:
    """The safety net behind the markers."""

    @pytest.mark.parametrize(
        "key",
        [
            "pass",
            "password",
            "password2",
            "client_secret",
            "secret_access_key",
            "token",
            "api_key",
            "key",
            "key_file",
            "key_file_pass",
            "sas_url",
            "PASSWORD",
        ],
    )
    def test_secret_keys_are_dropped(self, key: str) -> None:
        """A key that names a secret goes, in objects and in objects inside lists."""
        value: dict[str, Any] = {"a": 1, key: "x", "nested": {key: "y", "b": [{key: "z"}]}}
        assert scrub(value, "test") == {"a": 1, "nested": {"b": [{}]}}

    @pytest.mark.parametrize(
        "key", ["high_pass_hz", "passes", "tokens_per_s", "secretary", "thread_count"]
    )
    def test_ordinary_keys_stay(self, key: str) -> None:
        """A key that only contains a secret word, not as a word of its own, is kept."""
        assert not is_secret_key(key)
        assert scrub({key: 1}, "test") == {key: 1}

    def test_encrypted_values_are_dropped(self) -> None:
        """A value encrypted at rest is never answered, whatever its key."""
        assert scrub({"user": "enc:abc", "name": "plain", "list": ["enc:x", "y"]}, "t") == {
            "name": "plain",
            "list": ["y"],
        }
        assert scrub([["enc:a", 1], {"b": ["enc:c"]}], "t") == [[1], {"b": []}]


@pytest.mark.unit
class TestReadSection:
    """A stored row through its model."""

    def test_no_row_is_the_defaults(self) -> None:
        """Revision 0 and every default."""
        reading = read_section("recording", None)
        assert reading.problem is None
        assert reading.revision == 0
        assert reading.values == SECTIONS["recording"]().model_dump(mode="json")

    def test_a_row_fills_missing_fields(self) -> None:
        """Stored fields as stored, the others as defaults."""
        row = SettingsSection(section="bats", value={"thread_count": 3}, revision=4)
        reading = read_section("bats", row)
        assert reading.revision == 4
        assert reading.values is not None
        assert reading.values["thread_count"] == 3
        assert reading.values["min_confidence"] == BatsSettings().min_confidence

    def test_a_rejected_row_is_a_problem(self) -> None:
        """409 settings_invalid, field by field, no values."""
        row = SettingsSection(section="bats", value={"min_confidence": 2, "thread_count": "x"})
        reading = read_section("bats", row)
        assert reading.values is None
        assert reading.problem is not None
        assert (reading.problem.status, reading.problem.code) == (409, "settings_invalid")
        assert {error.pointer for error in reading.problem.errors} == {
            "/min_confidence",
            "/thread_count",
        }
        assert {error.code for error in reading.problem.errors} == {"out_of_range", "invalid_type"}

    def test_a_validator_message_is_left_out(self) -> None:
        """A validator writes the stored values into its message: code and pointer only."""
        for value, pointer in (
            ({"warning_percent": 91.5, "critical_percent": 81.5}, ""),
            ({"index_interval_s": -7.25}, "/index_interval_s"),
        ):
            reading = read_section("storage", SettingsSection(section="storage", value=value))
            assert reading.problem is not None
            assert [(e.pointer, e.code, e.detail) for e in reading.problem.errors] == [
                (pointer, "invalid", None)
            ]
            text = (reading.problem.detail or "") + repr(reading.problem.errors)
            for stored in ("91.5", "81.5", "-7.25"):
                assert stored not in text

    def test_a_type_error_keeps_its_detail(self) -> None:
        """Pydantic's own words name the expected type, not the stored value."""
        row = SettingsSection(section="recording", value={"max_microphones": "many"})
        reading = read_section("recording", row)
        assert reading.problem is not None
        (error,) = reading.problem.errors
        assert error.detail
        assert "many" not in error.detail

    def test_a_nested_field_has_a_nested_pointer(self) -> None:
        """A field inside a nested model is a pointer of two steps."""
        row = SettingsSection(section="sync", value={"archive": {"analysis_wait_h": -1}})
        reading = read_section("sync", row)
        assert reading.problem is not None
        assert [error.pointer for error in reading.problem.errors] == ["/archive/analysis_wait_h"]


@pytest.mark.unit
class TestEtag:
    """The version a reader saw."""

    def test_changes_with_values_and_revision(self) -> None:
        """Another value, or another revision of the same values, is another ETag."""
        base = read_section("recording", SettingsSection(section="recording", value={}, revision=1))
        other = read_section(
            "recording",
            SettingsSection(section="recording", value={"max_microphones": 2}, revision=1),
        )
        later = read_section(
            "recording", SettingsSection(section="recording", value={}, revision=2)
        )
        assert len({etag_of(base), etag_of(other), etag_of(later)}) == 3
        assert etag_of(base) == etag_of(
            read_section("recording", SettingsSection(section="recording", value={}, revision=1))
        )

    def test_an_invalid_section_has_a_tag_without_its_values(self) -> None:
        """The revision and ``invalid``: nothing stored is hashed into it."""
        row = SettingsSection(section="bats", value={"min_confidence": 2}, revision=7)
        assert etag_of(read_section("bats", row)) == '"7-invalid"'
