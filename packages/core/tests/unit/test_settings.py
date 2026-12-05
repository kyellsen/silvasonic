"""Unit tests for silvasonic.core.settings and the settings-section schemas."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from silvasonic.core.database.location import DB_PATH_ENV, database_path
from silvasonic.core.schemas.settings import BirdnetSettings, StorageSettings, SyncSettings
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
