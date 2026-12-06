"""Unit tests for silvasonic.core.settings and the settings-section schemas."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from silvasonic.core.database.location import DB_PATH_ENV, database_path
from silvasonic.core.schemas.settings import (
    SETTINGS_SECTIONS,
    BirdnetSettings,
    RecordingSettings,
    RejectedField,
    StorageSettings,
    SyncSettings,
    valid_section,
)
from silvasonic.core.settings import DEFAULT_DB_PATH, DatabaseSettings

#: ``config/defaults.yml`` at the repository root.
DEFAULTS_YML = Path(__file__).resolve().parents[4] / "config" / "defaults.yml"


@pytest.mark.unit
class TestDatabaseSettings:
    """Tests for DatabaseSettings Pydantic model."""

    def test_default_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without an override the database lives in the shared mount."""
        monkeypatch.delenv("SILVASONIC_DB_PATH", raising=False)
        assert DatabaseSettings().SILVASONIC_DB_PATH == DEFAULT_DB_PATH
        assert Path("/data/database/silvasonic.db") == DEFAULT_DB_PATH

    def test_database_url_format(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """database_url names the aiosqlite driver and the file."""
        monkeypatch.delenv("SILVASONIC_DB_PATH", raising=False)
        assert DatabaseSettings().database_url == "sqlite+aiosqlite:////data/database/silvasonic.db"

    def test_env_override(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """SILVASONIC_DB_PATH moves the file, e.g. for tests and scripts."""
        target = tmp_path / "station.db"
        monkeypatch.setenv("SILVASONIC_DB_PATH", str(target))
        s = DatabaseSettings()
        assert target == s.SILVASONIC_DB_PATH
        assert s.database_url == f"sqlite+aiosqlite:///{target}"

    @pytest.mark.parametrize("value", [None, "/somewhere/else/station.db", "relative.db"])
    def test_migration_step_reads_the_same_location(
        self, monkeypatch: pytest.MonkeyPatch, value: str | None
    ) -> None:
        """The step reads the variable without pydantic, and must land on the same file."""
        if value is None:
            monkeypatch.delenv(DB_PATH_ENV, raising=False)
        else:
            monkeypatch.setenv(DB_PATH_ENV, value)
        assert DB_PATH_ENV == "SILVASONIC_DB_PATH"
        assert database_path() == DatabaseSettings().SILVASONIC_DB_PATH


@pytest.mark.unit
class TestShippedDefaults:
    """The shipped ``config/defaults.yml`` sections pass their bounds."""

    @pytest.mark.parametrize(
        ("section", "schema"),
        [("storage", StorageSettings), ("sync", SyncSettings), ("birdnet", BirdnetSettings)],
    )
    def test_defaults_yml_section_is_valid(self, section: str, schema: type[Any]) -> None:
        """The seeder would skip a section that fails validation."""
        data = yaml.safe_load(DEFAULTS_YML.read_text())
        schema(**data[section])

    def test_schema_defaults_are_valid(self) -> None:
        """Constructing each schema without arguments raises nothing."""
        StorageSettings()
        SyncSettings()
        BirdnetSettings()

    def test_comment_ranges_are_the_models_bounds(self) -> None:
        """A range a comment names (``(1-4)``, ``Range: 10-600``) is the model's.

        No range may hold only in a comment: the seeder, the services and
        the API know only the model.
        """
        ranges = _comment_ranges(DEFAULTS_YML.read_text())
        assert ranges, "the parser found no ranges at all"
        mismatches = []
        for path, (low, high) in ranges.items():
            section, *fields = path.split(".")
            bounds = _schema_bounds(SETTINGS_SECTIONS[section], fields)
            if bounds != (low, high):
                mismatches.append(f"{path}: comment {low}-{high}, model {bounds}")
        assert not mismatches, mismatches


#: A numeric range in a comment, after a space or an opening parenthesis:
#: ``(0.01-0.99)``, ``Hz, 9000-100000``; not ``ADR-0040`` or ``3.0-10k``.
_RANGE = re.compile(r"(?:(?<=\()|(?<=\s))(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)(?=[)\s.,]|$)")
_KEY = re.compile(r"^(\s*)([A-Za-z_][A-Za-z0-9_]*):")


def _comment_ranges(text: str) -> dict[str, tuple[float, float]]:
    """Map the dotted path of each key to the range its comment block names."""
    found: dict[str, tuple[float, float]] = {}
    stack: list[tuple[int, str]] = []
    comments: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            comments.append(stripped)
            continue
        match = _KEY.match(line)
        if match is None:
            comments = []
            continue
        indent = len(match.group(1))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, match.group(2)))
        hits = [hit for comment in comments for hit in _RANGE.findall(comment)]
        assert len(hits) <= 1, f"{line.strip()}: more than one range in its comment"
        if hits:
            found[".".join(key for _, key in stack)] = (float(hits[0][0]), float(hits[0][1]))
        comments = []
    return found


def _schema_bounds(model: type[Any], fields: list[str]) -> tuple[float, float] | None:
    """The inclusive (minimum, maximum) of a field in the model's JSON schema."""
    schema = model.model_json_schema()
    defs = schema.get("$defs", {})
    node: dict[str, Any] = schema
    for field in fields:
        prop = node["properties"][field]
        ref = prop.get("$ref") or next(
            (alt["$ref"] for alt in prop.get("anyOf", []) if "$ref" in alt), None
        )
        node = defs[ref.split("/")[-1]] if ref else prop
    options = [node, *node.get("anyOf", [])]
    low = next((o["minimum"] for o in options if "minimum" in o), None)
    high = next((o["maximum"] for o in options if "maximum" in o), None)
    if low is None or high is None:
        return None
    return float(low), float(high)


@pytest.mark.unit
class TestStorageSettingsBounds:
    """Bounds of ``StorageSettings`` (P-09)."""

    @pytest.mark.parametrize("value", [0.0, -1.0, float("nan")])
    def test_index_interval_must_be_positive(self, value: float) -> None:
        """0 would divide by zero in the Processor loop."""
        with pytest.raises(ValidationError, match="index_interval_s"):
            StorageSettings(index_interval_s=value)

    def test_index_interval_accepts_small_positive(self) -> None:
        """Any positive interval is valid."""
        assert StorageSettings(index_interval_s=0.5).index_interval_s == 0.5

    @pytest.mark.parametrize("value", [0, -1])
    def test_cleanup_batch_files_at_least_one(self, value: int) -> None:
        """A negative LIMIT is unlimited in SQLite; 0 never frees space."""
        with pytest.raises(ValidationError, match="cleanup_batch_files"):
            StorageSettings(cleanup_batch_files=value)

    def test_cleanup_batch_files_accepts_one(self) -> None:
        """Small batches remain valid."""
        assert StorageSettings(cleanup_batch_files=1).cleanup_batch_files == 1

    @pytest.mark.parametrize("value", [0, -60])
    def test_cleanup_interval_must_be_positive(self, value: int) -> None:
        """The Janitor interval is a positive number of seconds."""
        with pytest.raises(ValidationError, match="cleanup_interval_s"):
            StorageSettings(cleanup_interval_s=value)

    @pytest.mark.parametrize("value", [None, 0, 1, 3650, 36500])
    def test_detection_max_age_accepts_none_zero_and_days(self, value: int | None) -> None:
        """``None`` and 0 keep every detection; a positive number is the horizon."""
        assert StorageSettings(detection_max_age_days=value).detection_max_age_days == value

    @pytest.mark.parametrize("value", [-1, 36501])
    def test_detection_max_age_refuses_negative_and_endless_days(self, value: int) -> None:
        """A negative horizon is no "keep everything", nor one past a hundred years."""
        with pytest.raises(ValidationError, match="detection_max_age_days"):
            StorageSettings(detection_max_age_days=value)

    @pytest.mark.parametrize("value", [1, 500, 1000])
    def test_detection_batch_rows_accepts_1_to_1000(self, value: int) -> None:
        """A retention batch holds 1 to 1000 rows."""
        settings = StorageSettings(detection_cleanup_batch_rows=value)
        assert settings.detection_cleanup_batch_rows == value

    @pytest.mark.parametrize("value", [0, -5, 1001])
    def test_detection_batch_rows_outside_range_refused(self, value: int) -> None:
        """0 deletes nothing, a negative LIMIT is unlimited, more than 1000 holds the lock."""
        with pytest.raises(ValidationError, match="detection_cleanup_batch_rows"):
            StorageSettings(detection_cleanup_batch_rows=value)

    @pytest.mark.parametrize("value", [0, 60, 3600, 86400])
    def test_wal_checkpoint_interval_accepts_zero_and_up(self, value: int) -> None:
        """0 switches the Janitor's checkpoint off; any positive interval is valid."""
        settings = StorageSettings(wal_checkpoint_interval_s=value)
        assert settings.wal_checkpoint_interval_s == value

    def test_wal_checkpoint_interval_refuses_negative(self) -> None:
        """A negative interval is refused, not read as off."""
        with pytest.raises(ValidationError, match="wal_checkpoint_interval_s"):
            StorageSettings(wal_checkpoint_interval_s=-1)

    def test_a_refused_field_costs_only_itself(self) -> None:
        """A stored value outside the bounds falls back alone (valid_section)."""
        stored = {"warning_percent": 60.0, "detection_cleanup_batch_rows": 5000}

        settings, rejected = valid_section(StorageSettings, stored, None)

        assert settings.warning_percent == 60.0
        assert settings.detection_cleanup_batch_rows == 500
        assert [item.field for item in rejected] == ["detection_cleanup_batch_rows"]

    @pytest.mark.parametrize("field", ["warning_percent", "critical_percent", "emergency_percent"])
    @pytest.mark.parametrize("value", [0.0, -10.0, 100.5])
    def test_threshold_outside_percent_range_rejected(self, field: str, value: float) -> None:
        """Each threshold is a percent of the disk."""
        with pytest.raises(ValidationError, match=field):
            StorageSettings(**{field: value})

    def test_fractions_rejected(self) -> None:
        """0.7/0.8/0.9 typed as fractions would hold the Janitor in Panic."""
        with pytest.raises(ValidationError):
            StorageSettings(warning_percent=0.7, critical_percent=0.8, emergency_percent=0.9)

    def test_emergency_at_100_accepted(self) -> None:
        """The upper bound is inclusive."""
        settings = StorageSettings(emergency_percent=100.0)
        assert settings.emergency_percent == 100.0


@pytest.mark.unit
class TestStorageThresholdOrder:
    """The order validator of ``StorageSettings`` (P-09)."""

    @pytest.mark.parametrize(
        ("warning", "critical", "emergency"),
        [
            (90.0, 80.0, 70.0),  # reversed
            (80.0, 70.0, 90.0),  # warning above critical
            (70.0, 90.0, 80.0),  # critical above emergency
            (80.0, 80.0, 90.0),  # equal warning and critical
            (70.0, 90.0, 90.0),  # equal critical and emergency
        ],
    )
    def test_unordered_thresholds_rejected(
        self, warning: float, critical: float, emergency: float
    ) -> None:
        """Housekeeping < defensive < panic, strictly."""
        with pytest.raises(ValidationError, match="must rise strictly"):
            StorageSettings(
                warning_percent=warning,
                critical_percent=critical,
                emergency_percent=emergency,
            )

    def test_ordered_thresholds_accepted(self) -> None:
        """A strictly rising custom set validates."""
        settings = StorageSettings(
            warning_percent=65.0, critical_percent=75.0, emergency_percent=85.0
        )
        assert (settings.warning_percent, settings.critical_percent) == (65.0, 75.0)

    def test_single_override_checked_against_defaults(self) -> None:
        """Raising only ``warning_percent`` above the default critical fails."""
        with pytest.raises(ValidationError, match="must rise strictly"):
            StorageSettings(warning_percent=85.0)


@pytest.mark.unit
class TestRecordingSettingsBounds:
    """Bounds of ``RecordingSettings.max_microphones``, as the Station API contract says."""

    @pytest.mark.parametrize("value", [0, -1])
    def test_max_microphones_below_one_rejected(self, value: int) -> None:
        """A station that may record from no microphone is a typo, not a setting."""
        with pytest.raises(ValidationError, match="max_microphones"):
            RecordingSettings(max_microphones=value)

    @pytest.mark.parametrize("value", [1, 5, 16])
    def test_max_microphones_from_one_accepted(self, value: int) -> None:
        """One microphone and up is valid; the default is 5."""
        assert RecordingSettings(max_microphones=value).max_microphones == value
        assert RecordingSettings().max_microphones == 5


@pytest.mark.unit
class TestSyncSettingsBounds:
    """Bounds of ``SyncSettings.poll_interval_s`` (N-10)."""

    @pytest.mark.parametrize("value", [0, -5])
    def test_poll_interval_not_positive_rejected(self, value: int) -> None:
        """0 or less would spin the upload worker."""
        with pytest.raises(ValidationError, match="poll_interval_s"):
            SyncSettings(poll_interval_s=value)

    @pytest.mark.parametrize("value", [1, 300, 3600])
    def test_poll_interval_positive_accepted(self, value: int) -> None:
        """A rejected row stops the upload, so slow but working values pass."""
        assert SyncSettings(poll_interval_s=value).poll_interval_s == value

    @pytest.mark.parametrize("value", [0, 1023, -1024])
    def test_bandwidth_limit_below_one_kib_rejected(self, value: int) -> None:
        """Below 1 KiB/s rclone gets no smaller limit; 0 is no "unlimited"."""
        with pytest.raises(ValidationError, match="bandwidth_limit_bytes_per_s"):
            SyncSettings(bandwidth_limit_bytes_per_s=value)

    @pytest.mark.parametrize("value", [None, 1024, 1_048_576])
    def test_bandwidth_limit_none_or_from_one_kib_accepted(self, value: int | None) -> None:
        """``None`` is unlimited; 1024 is the smallest limit."""
        settings = SyncSettings(bandwidth_limit_bytes_per_s=value)
        assert settings.bandwidth_limit_bytes_per_s == value


@pytest.mark.unit
class TestBirdnetSettingsBounds:
    """Bounds of ``BirdnetSettings`` (B-03)."""

    @pytest.mark.parametrize("value", [3.0, 4.5, -0.5])
    def test_overlap_outside_window_rejected(self, value: float) -> None:
        """An overlap of the full 3 s window gives a window step of 0."""
        with pytest.raises(ValidationError, match="overlap_s"):
            BirdnetSettings(overlap_s=value)

    def test_overlap_below_window_accepted(self) -> None:
        """An overlap just below the window is valid."""
        assert BirdnetSettings(overlap_s=2.5).overlap_s == 2.5

    @pytest.mark.parametrize("value", [0.0, -0.1, 1.01])
    def test_min_confidence_outside_range_rejected(self, value: float) -> None:
        """0 would write a clip for every analysis window."""
        with pytest.raises(ValidationError, match="min_confidence"):
            BirdnetSettings(min_confidence=value)

    @pytest.mark.parametrize("value", [0.01, 1.0])
    def test_min_confidence_range_inclusive(self, value: float) -> None:
        """Both ends of the range are valid."""
        assert BirdnetSettings(min_confidence=value).min_confidence == value

    @pytest.mark.parametrize("value", [0, -1])
    def test_thread_count_at_least_one(self, value: int) -> None:
        """The interpreter cannot start without a thread."""
        with pytest.raises(ValidationError, match="thread_count"):
            BirdnetSettings(thread_count=value)


@pytest.mark.unit
class TestBirdnetSensitivityAndPadding:
    """The bounds of ``sensitivity`` and ``clip_padding_s``, as the API contract states them."""

    @pytest.mark.parametrize("value", [0.49, 1.51, 0.0])
    def test_sensitivity_outside_its_range_rejected(self, value: float) -> None:
        with pytest.raises(ValidationError, match="sensitivity"):
            BirdnetSettings(sensitivity=value)

    @pytest.mark.parametrize("value", [0.5, 1.0, 1.5])
    def test_sensitivity_range_inclusive(self, value: float) -> None:
        assert BirdnetSettings(sensitivity=value).sensitivity == value

    @pytest.mark.parametrize("value", [-0.1, 10.1])
    def test_clip_padding_outside_its_range_rejected(self, value: float) -> None:
        with pytest.raises(ValidationError, match="clip_padding_s"):
            BirdnetSettings(clip_padding_s=value)

    @pytest.mark.parametrize("value", [0.0, 10.0])
    def test_clip_padding_range_inclusive(self, value: float) -> None:
        assert BirdnetSettings(clip_padding_s=value).clip_padding_s == value

    def test_an_old_value_beyond_a_bound_costs_only_its_field(self) -> None:
        """A row stored before these bounds keeps every other value."""
        stored = {"sensitivity": 2.0, "clip_padding_s": 15.0, "min_confidence": 0.4}
        in_use = BirdnetSettings(sensitivity=1.2)

        value, rejected = valid_section(BirdnetSettings, stored, in_use)

        assert value == BirdnetSettings(sensitivity=1.2, clip_padding_s=3.0, min_confidence=0.4)
        assert sorted(item.field for item in rejected) == ["clip_padding_s", "sensitivity"]


@pytest.mark.unit
class TestValidSection:
    """A stored value the model rejects costs only its own field."""

    def test_a_valid_row_is_taken_as_it_is(self) -> None:
        value, rejected = valid_section(BirdnetSettings, {"min_confidence": 0.4}, None)
        assert value == BirdnetSettings(min_confidence=0.4)
        assert rejected == []

    def test_a_rejected_field_takes_its_default_before_the_first_load(self) -> None:
        """``thread_count`` above a bound tightened by a release keeps the rest."""
        stored = {"min_confidence": 0.4, "thread_count": 8}
        value, rejected = valid_section(BirdnetSettings, stored, None)
        assert value == BirdnetSettings(min_confidence=0.4)
        assert rejected == [
            RejectedField("thread_count", "Input should be less than or equal to 4")
        ]

    def test_a_rejected_field_takes_its_value_in_use(self) -> None:
        in_use = BirdnetSettings(thread_count=2, min_confidence=0.5)
        value, _ = valid_section(BirdnetSettings, {"thread_count": 8, "overlap_s": 1.0}, in_use)
        assert value == BirdnetSettings(thread_count=2, overlap_s=1.0)

    def test_a_nested_field_is_named_by_its_path(self) -> None:
        stored = {"poll_interval_s": 60, "window": {"start": "25:00", "end": "06:00"}}
        value, rejected = valid_section(SyncSettings, stored, None)
        assert [item.field for item in rejected] == ["window.start"]
        assert value == SyncSettings(poll_interval_s=60)

    def test_a_rule_across_fields_falls_back_for_the_whole_section(self) -> None:
        """Each threshold alone is valid; together they break the order rule."""
        in_use = StorageSettings(warning_percent=65.0, critical_percent=75.0)
        stored = {"warning_percent": 85.0, "critical_percent": 80.0, "emergency_percent": 90.0}
        value, rejected = valid_section(StorageSettings, stored, in_use)
        assert value == in_use
        [item] = rejected
        assert item.field == ""
        assert "must rise strictly" in item.error

    def test_a_kept_value_that_breaks_a_rule_with_the_fallback_falls_back_whole(self) -> None:
        """The field at fault is replaced, and the rest breaks the order rule."""
        stored = {"warning_percent": 85.0, "critical_percent": 0.5}
        value, rejected = valid_section(StorageSettings, stored, None)
        assert value == StorageSettings()
        assert [item.field for item in rejected] == ["critical_percent", ""]
        assert "must rise strictly" in rejected[-1].error

    def test_a_row_that_is_no_mapping_falls_back_whole(self) -> None:
        value, rejected = valid_section(BirdnetSettings, ["thread_count", 2], None)
        assert value == BirdnetSettings()
        assert [item.field for item in rejected] == [""]

    def test_the_stored_row_is_not_changed(self) -> None:
        stored = {"min_confidence": 0.4, "thread_count": 8}
        valid_section(BirdnetSettings, stored, None)
        assert stored == {"min_confidence": 0.4, "thread_count": 8}
