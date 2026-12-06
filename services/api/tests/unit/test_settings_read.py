"""How a settings section becomes what ``GET /settings`` answers, without a database."""

from typing import Annotated, Any

import pytest
from silvasonic.api.routes.settings import (
    SECRET_KEY,
    SECTIONS,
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


@pytest.mark.unit
class TestSections:
    """Which sections are served, and with which fields."""

    def test_every_model_but_station(self) -> None:
        """The sections are the services' models, in their order, ``station`` aside."""
        assert list(SECTIONS) == [name for name in SETTINGS_SECTIONS if name != "station"]
        assert all(SECTIONS[name] is SETTINGS_SECTIONS[name] for name in SECTIONS)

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
        ["pass", "password", "client_secret", "secret_access_key", "token", "api_key", "PASSWORD"],
    )
    def test_secret_keys_are_dropped(self, key: str) -> None:
        """A key that names a secret goes, at any depth."""
        value: dict[str, Any] = {"a": 1, key: "x", "nested": {key: "y", "b": [{key: "z"}]}}
        assert scrub(value, "test") == {"a": 1, "nested": {"b": [{}]}}

    @pytest.mark.parametrize(
        "key", ["high_pass_hz", "passes", "tokens_per_s", "secretary", "thread_count"]
    )
    def test_ordinary_keys_stay(self, key: str) -> None:
        """A key that only contains a secret word, not as a word of its own, is kept."""
        assert SECRET_KEY.search(key) is None
        assert scrub({key: 1}, "test") == {key: 1}

    def test_encrypted_values_are_dropped(self) -> None:
        """A value encrypted at rest is never answered, whatever its key."""
        assert scrub({"user": "enc:abc", "name": "plain", "list": ["enc:x", "y"]}, "t") == {
            "name": "plain",
            "list": ["enc:x", "y"],
        }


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
