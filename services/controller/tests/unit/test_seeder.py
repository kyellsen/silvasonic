"""Unit tests for ConfigSeeder, ProfileBootstrapper, ModuleSeeder, run_all_seeders.

Covers defaults insertion, skip-existing, Pydantic validation, YAML loading,
edge cases (missing files, invalid YAML, .gitkeep), and schema_map ↔
defaults.yml parity.
"""

import secrets
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog.testing
import yaml
from silvasonic.controller.seeder import (
    ConfigSeeder,
    ModuleSeeder,
    ProfileBootstrapper,
    _find_service_root,
    _get_config_dir,
    _get_defaults_yml,
    _get_profiles_dir,
    run_all_seeders,
)

# ===================================================================
# Path Resolvers (A4)
# ===================================================================


@pytest.mark.unit
class TestPathResolvers:
    """Tests for the @cache-decorated path resolver functions."""

    def test_find_service_root_finds_pyproject(self, tmp_path: Path) -> None:
        """_find_service_root walks up and finds pyproject.toml."""
        # Create: tmp_path/pyproject.toml  +  tmp_path/src/silvasonic/controller/
        (tmp_path / "pyproject.toml").write_text("[project]\nname='test'\n")
        deep = tmp_path / "src" / "silvasonic" / "controller"
        deep.mkdir(parents=True)

        result = _find_service_root(start=deep / "seeder.py")
        assert result == tmp_path

    def test_find_service_root_fallback(self, tmp_path: Path) -> None:
        """_find_service_root returns start.parent when no pyproject.toml found."""
        leaf = tmp_path / "nowhere" / "deep" / "file.py"
        leaf.parent.mkdir(parents=True)

        with patch.object(Path, "exists", return_value=False):
            result = _find_service_root(start=leaf)
        # Fallback: start.parent
        assert result == leaf.parent

    def test_get_config_dir(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """_get_config_dir returns the root config directory when env var is unset."""
        monkeypatch.delenv("SILVASONIC_CONFIG_DIR", raising=False)
        result = _get_config_dir()
        assert result.name == "config"
        # The repository root, whatever the checkout is called (a worktree, a clone)
        assert (result.parent / "pyproject.toml").is_file() or result.parent == Path("/app")

    def test_get_config_dir_honors_silvasonic_config_dir_without_stale_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SILVASONIC_CONFIG_DIR takes precedence over /app/config and repo walk-up (E-2)."""
        first = tmp_path / "release-a" / "share" / "config"
        second = tmp_path / "release-b" / "share" / "config"
        first.mkdir(parents=True)
        second.mkdir(parents=True)

        # Prime default lookup first so a naive @cache would leak across env changes.
        monkeypatch.delenv("SILVASONIC_CONFIG_DIR", raising=False)
        default_dir = _get_config_dir()

        monkeypatch.setenv("SILVASONIC_CONFIG_DIR", str(first))
        with patch.object(Path, "is_dir", return_value=True):
            assert _get_config_dir() == first
            assert _get_defaults_yml() == first / "defaults.yml"
            assert _get_profiles_dir() == first / "profiles"

        # Changing the env var updates all three resolvers immediately.
        monkeypatch.setenv("SILVASONIC_CONFIG_DIR", str(second))
        assert _get_config_dir() == second
        assert _get_defaults_yml() == second / "defaults.yml"
        assert _get_profiles_dir() == second / "profiles"

        # Whitespace / unset falls back cleanly without returning the previous env path.
        monkeypatch.setenv("SILVASONIC_CONFIG_DIR", "   ")
        assert _get_config_dir() == default_dir

    def test_get_defaults_yml(self) -> None:
        """_get_defaults_yml returns config_dir/defaults.yml."""
        with patch(
            "silvasonic.controller.seeder._get_config_dir",
            return_value=Path("/fake/config"),
        ):
            result = _get_defaults_yml()
        assert result == Path("/fake/config/defaults.yml")

    def test_get_profiles_dir(self) -> None:
        """_get_profiles_dir returns config_dir/profiles."""
        with patch(
            "silvasonic.controller.seeder._get_config_dir",
            return_value=Path("/fake/config"),
        ):
            result = _get_profiles_dir()
        assert result == Path("/fake/config/profiles")


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------
_STATION_ID = "0193f1c2-0000-7000-8000-000000000001"


def _uuid_session() -> AsyncMock:
    """Mock session; the station id itself comes from ``seeder.uuid7`` (patched)."""
    result = MagicMock()
    result.scalar_one.return_value = _STATION_ID
    session = AsyncMock(add=MagicMock())
    session.execute = AsyncMock(return_value=result)
    return session


def _make_defaults_yml(tmp_path: Path) -> Path:
    """Create a valid defaults.yml covering seeder keys.

    Mirrors the real defaults.yml structure so that ConfigSeeder exercises
    entries in its schema_map (station, recording, storage, sync, birdnet).
    """
    yml = tmp_path / "defaults.yml"
    yml.write_text(
        """
station:
  name: "Test Station"
  latitude: null
  longitude: null

recording:
  auto_enrollment: true
  max_microphones: 5

storage:
  warning_percent: 70.0
  critical_percent: 80.0
  emergency_percent: 90.0
  cleanup_interval_s: 60
  cleanup_batch_files: 50
  index_interval_s: 2.0

sync:
  poll_interval_s: 30
  bandwidth_limit_bytes_per_s: 1048576
  window: null

birdnet:
  min_confidence: 0.25
""",
        encoding="utf-8",
    )
    return yml


def _make_profile_yml(tmp_path: Path) -> Path:
    """Create a valid profile YAML for testing."""
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    yml = profiles_dir / "test_mic.yml"
    yml.write_text(
        """
schema_version: "2.0"
slug: test_mic
name: Test Microphone
description: A test microphone profile.
audio:
  sample_rate_hz: 48000
  channels: 1
  sample_format: S16LE
processing:
  gain_db: 0.0
  chunk_frames: 4096
stream:
  raw_enabled: true
  processed_enabled: true
  live_stream_enabled: false
  segment_duration_s: 15
""",
        encoding="utf-8",
    )
    return profiles_dir


def _make_invalid_profile_yml(tmp_path: Path) -> Path:
    """Create an invalid profile YAML (missing required fields)."""
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir(exist_ok=True)
    yml = profiles_dir / "invalid.yml"
    yml.write_text(
        """
slug: invalid_mic
name: Invalid Microphone
# Missing audio section (required)
""",
        encoding="utf-8",
    )
    return profiles_dir


# ===================================================================
# ConfigSeeder
# ===================================================================


@pytest.mark.unit
class TestConfigSeeder:
    """Tests for the ConfigSeeder class."""

    async def test_seed_inserts_defaults(self, tmp_path: Path) -> None:
        """ConfigSeeder inserts all schema_map sections from defaults.yml."""
        yml = _make_defaults_yml(tmp_path)
        seeder = ConfigSeeder(defaults_path=yml)

        session = _uuid_session()
        session.get = AsyncMock(return_value=None)  # No existing values

        await seeder.seed(session)

        # Should seed all 5 sections
        assert session.add.call_count == 5
        added_sections = {call[0][0].section for call in session.add.call_args_list}
        assert added_sections == {"station", "recording", "storage", "sync", "birdnet"}

        # Spot-check specific values
        added = {call[0][0].section: call[0][0].value for call in session.add.call_args_list}
        assert added["station"]["name"] == "Test Station"
        assert added["recording"]["max_microphones"] == 5
        assert added["storage"]["cleanup_batch_files"] == 50
        assert added["sync"]["bandwidth_limit_bytes_per_s"] == 1048576
        assert added["birdnet"]["min_confidence"] == 0.25

    async def test_station_id_generated_on_insert(self, tmp_path: Path) -> None:
        """A new station section receives a UUIDv7 id generated by the application."""
        yml = _make_defaults_yml(tmp_path)
        seeder = ConfigSeeder(defaults_path=yml)

        session = _uuid_session()
        session.get = AsyncMock(return_value=None)

        with patch(
            "silvasonic.controller.seeder.uuid7", return_value=uuid.UUID(_STATION_ID)
        ) as gen:
            await seeder.seed(session)

        added = {call[0][0].section: call[0][0].value for call in session.add.call_args_list}
        assert added["station"]["id"] == _STATION_ID
        gen.assert_called_once()

    async def test_station_id_never_overwritten(self, tmp_path: Path) -> None:
        """An existing station id is kept; no new id is generated."""
        yml = _make_defaults_yml(tmp_path)
        seeder = ConfigSeeder(defaults_path=yml)

        existing = MagicMock()
        existing.value = {"id": "0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f", "name": "Garten"}
        session = _uuid_session()
        session.get = AsyncMock(return_value=existing)

        await seeder.seed(session)

        assert existing.value == {"id": "0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f", "name": "Garten"}
        session.execute.assert_not_awaited()
        session.add.assert_not_called()

    async def test_station_id_added_to_existing_row_without_one(self, tmp_path: Path) -> None:
        """An existing station row without an id gets one; its values are kept."""
        yml = _make_defaults_yml(tmp_path)
        seeder = ConfigSeeder(defaults_path=yml)

        existing = MagicMock()
        existing.value = {"name": "Garten", "id": None}
        session = _uuid_session()
        session.get = AsyncMock(return_value=existing)

        with patch("silvasonic.controller.seeder.uuid7", return_value=uuid.UUID(_STATION_ID)):
            await seeder.seed(session)

        assert existing.value == {"name": "Garten", "id": _STATION_ID}
        session.add.assert_not_called()

    async def test_station_id_loaded_from_identity_file_and_kept_across_db_recreate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ADR-0056 §2.6 / R2: ConfigSeeder takes /etc/silvasonic/station-id on fresh DB."""
        yml = _make_defaults_yml(tmp_path)
        file_id = "01941234-abcd-7ef0-8000-112233445566"
        id_file = tmp_path / "station-id"
        id_file.write_text(f"{file_id}\n", encoding="utf-8")
        monkeypatch.setenv("SILVASONIC_STATION_ID_PATH", str(id_file))

        # First DB creation seeds station.id from the identity file without generating a UUID.
        session1 = _uuid_session()
        session1.get = AsyncMock(return_value=None)
        with patch("silvasonic.controller.seeder.uuid7") as gen1:
            await ConfigSeeder(defaults_path=yml).seed(session1)
        added1 = {call[0][0].section: call[0][0].value for call in session1.add.call_args_list}
        assert added1["station"]["id"] == file_id
        gen1.assert_not_called()

        # Recreated fresh DB seeds the exact same station.id from the identity file.
        session2 = _uuid_session()
        session2.get = AsyncMock(return_value=None)
        with patch("silvasonic.controller.seeder.uuid7") as gen2:
            await ConfigSeeder(defaults_path=yml).seed(session2)
        added2 = {call[0][0].section: call[0][0].value for call in session2.add.call_args_list}
        assert added2["station"]["id"] == file_id
        gen2.assert_not_called()

    async def test_station_id_file_never_overwrites_existing_db_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ADR-0056 §2.6: a database that already holds an identifier is never rewritten."""
        yml = _make_defaults_yml(tmp_path)
        id_file = tmp_path / "station-id"
        id_file.write_text("01941234-abcd-7ef0-8000-999999999999\n", encoding="utf-8")
        monkeypatch.setenv("SILVASONIC_STATION_ID_PATH", str(id_file))

        existing = MagicMock()
        existing.value = {"id": "0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f", "name": "Station"}
        session = _uuid_session()
        session.get = AsyncMock(return_value=existing)

        await ConfigSeeder(defaults_path=yml).seed(session)
        assert existing.value["id"] == "0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f"

    async def test_station_id_file_used_for_existing_row_without_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Existing station row lacking id takes the identity file's UUID."""
        yml = _make_defaults_yml(tmp_path)
        file_id = "01941234-abcd-7ef0-8000-223344556677"
        id_file = tmp_path / "station-id"
        id_file.write_text(f"  {file_id}  \n", encoding="utf-8")
        monkeypatch.setenv("SILVASONIC_STATION_ID_PATH", str(id_file))

        existing = MagicMock()
        existing.value = {"name": "Station", "id": None}
        session = _uuid_session()
        session.get = AsyncMock(return_value=existing)

        with patch("silvasonic.controller.seeder.uuid7") as gen:
            await ConfigSeeder(defaults_path=yml).seed(session)
        assert existing.value == {"name": "Station", "id": file_id}
        gen.assert_not_called()

    async def test_invalid_station_id_file_falls_back_to_generated_uuid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A corrupt station-id file logs a warning and falls back to generating a UUIDv7."""
        yml = _make_defaults_yml(tmp_path)
        id_file = tmp_path / "station-id"
        id_file.write_text("not-a-valid-uuid\n", encoding="utf-8")
        monkeypatch.setenv("SILVASONIC_STATION_ID_PATH", str(id_file))

        session = _uuid_session()
        session.get = AsyncMock(return_value=None)
        with patch(
            "silvasonic.controller.seeder.uuid7", return_value=uuid.UUID(_STATION_ID)
        ) as gen:
            await ConfigSeeder(defaults_path=yml).seed(session)
        added = {call[0][0].section: call[0][0].value for call in session.add.call_args_list}
        assert added["station"]["id"] == _STATION_ID
        gen.assert_called_once()

    async def test_seed_skips_existing_values(self, tmp_path: Path) -> None:
        """ConfigSeeder skips keys that already exist in DB."""
        yml = _make_defaults_yml(tmp_path)
        seeder = ConfigSeeder(defaults_path=yml)

        # Simulate existing sections (the station row already has its id)
        existing = MagicMock()
        existing.section = "station"
        existing.value = {"id": _STATION_ID}
        session = AsyncMock(add=MagicMock())
        session.get = AsyncMock(return_value=existing)

        await seeder.seed(session)

        # Should NOT have called session.add
        session.add.assert_not_called()

    async def test_seed_handles_missing_file(self, tmp_path: Path) -> None:
        """ConfigSeeder gracefully handles missing defaults.yml."""
        seeder = ConfigSeeder(defaults_path=tmp_path / "nonexistent.yml")
        session = AsyncMock(add=MagicMock())

        await seeder.seed(session)
        session.add.assert_not_called()

    async def test_seed_validates_against_pydantic(self, tmp_path: Path) -> None:
        """ConfigSeeder validates values against Pydantic schemas."""
        yml = tmp_path / "defaults.yml"
        yml.write_text(
            """
station:
  name: "Test"
  latitude: "not_a_float"
  longitude: null
""",
            encoding="utf-8",
        )
        seeder = ConfigSeeder(defaults_path=yml)
        session = AsyncMock(add=MagicMock())

        await seeder.seed(session)

        # Invalid schema → skip (no add)
        session.add.assert_not_called()

    async def test_invalid_yaml_content(self, tmp_path: Path) -> None:
        """ConfigSeeder handles non-dict YAML content."""
        yml = tmp_path / "defaults.yml"
        yml.write_text("just a string\n", encoding="utf-8")
        seeder = ConfigSeeder(defaults_path=yml)
        session = AsyncMock(add=MagicMock())

        await seeder.seed(session)
        session.add.assert_not_called()

    async def test_unknown_key_without_schema(self, tmp_path: Path) -> None:
        """ConfigSeeder inserts sections without a schema mapping (no validation)."""
        yml = tmp_path / "defaults.yml"
        yml.write_text(
            """
custom_key:
  foo: bar
  baz: 42
""",
            encoding="utf-8",
        )
        seeder = ConfigSeeder(defaults_path=yml)
        session = AsyncMock(add=MagicMock())
        session.get = AsyncMock(return_value=None)

        await seeder.seed(session)

        assert session.add.call_count == 1
        added = session.add.call_args[0][0]
        assert added.section == "custom_key"

    async def test_deep_merges_override_yaml(self, tmp_path: Path) -> None:
        """ConfigSeeder correctly deep merges defaults.override.yml over defaults.yml."""
        yml = _make_defaults_yml(tmp_path)
        override = tmp_path / "defaults.override.yml"
        override.write_text(
            """
station:
  latitude: 10.5
  name: "Override Station"
birdnet:
  min_confidence: 0.99
""",
            encoding="utf-8",
        )
        seeder = ConfigSeeder(defaults_path=yml)
        session = _uuid_session()
        session.get = AsyncMock(return_value=None)

        await seeder.seed(session)

        added = {call[0][0].section: call[0][0].value for call in session.add.call_args_list}
        assert added["station"]["latitude"] == 10.5
        assert added["station"]["longitude"] is None  # Untouched by override
        assert added["station"]["name"] == "Override Station"
        assert added["birdnet"]["min_confidence"] == 0.99

    async def test_retired_auth_section_is_ignored(self, tmp_path: Path) -> None:
        """A legacy auth section in an edited config/defaults.yml is ignored and logged safely."""
        sentinel_value = f"sentinel-{secrets.token_hex(8)}"
        yml = tmp_path / "defaults.yml"
        yml.write_text(
            f"""
station:
  name: "Station"

auth:
  legacy_key: "{sentinel_value}"
""",
            encoding="utf-8",
        )
        seeder = ConfigSeeder(defaults_path=yml)
        session = _uuid_session()
        session.get = AsyncMock(return_value=None)

        with structlog.testing.capture_logs() as captured_logs:
            await seeder.seed(session)

        added_sections = {call[0][0].section for call in session.add.call_args_list}
        assert added_sections == {"station"}
        retired_warnings = [
            entry
            for entry in captured_logs
            if entry.get("event") == "seeder.config.retired_section_ignored"
        ]
        assert len(retired_warnings) == 1
        assert retired_warnings[0].get("log_level") == "warning"
        assert retired_warnings[0].get("section") == "auth"
        for entry in captured_logs:
            assert sentinel_value not in repr(entry)
            assert "legacy_key" not in repr(entry)


# ===================================================================
# ProfileBootstrapper
# ===================================================================


@pytest.mark.unit
class TestProfileBootstrapper:
    """Tests for the ProfileBootstrapper class."""

    async def test_seed_inserts_profile(self, tmp_path: Path) -> None:
        """ProfileBootstrapper inserts a valid YAML profile."""
        profiles_dir = _make_profile_yml(tmp_path)
        bootstrapper = ProfileBootstrapper(profiles_dir=profiles_dir)

        session = AsyncMock(add=MagicMock())
        session.get = AsyncMock(return_value=None)  # No existing profile

        await bootstrapper.seed(session)

        assert session.add.call_count == 1
        added = session.add.call_args[0][0]
        assert added.slug == "test_mic"
        assert added.name == "Test Microphone"
        assert added.built_in is True
        assert "audio" in added.config

    async def test_seed_skips_existing_profile(self, tmp_path: Path) -> None:
        """ProfileBootstrapper skips profiles that already exist."""
        profiles_dir = _make_profile_yml(tmp_path)
        bootstrapper = ProfileBootstrapper(profiles_dir=profiles_dir)

        existing = MagicMock()
        existing.slug = "test_mic"
        session = AsyncMock(add=MagicMock())
        session.get = AsyncMock(return_value=existing)

        await bootstrapper.seed(session)
        session.add.assert_not_called()

    async def test_seed_rejects_invalid_yaml(self, tmp_path: Path) -> None:
        """ProfileBootstrapper skips profiles that fail Pydantic validation."""
        profiles_dir = _make_invalid_profile_yml(tmp_path)
        bootstrapper = ProfileBootstrapper(profiles_dir=profiles_dir)
        session = AsyncMock(add=MagicMock())

        await bootstrapper.seed(session)
        session.add.assert_not_called()

    async def test_seed_no_directory(self, tmp_path: Path) -> None:
        """ProfileBootstrapper handles missing profiles directory."""
        bootstrapper = ProfileBootstrapper(profiles_dir=tmp_path / "nonexistent")
        session = AsyncMock(add=MagicMock())

        await bootstrapper.seed(session)
        session.add.assert_not_called()

    async def test_empty_profiles_dir(self, tmp_path: Path) -> None:
        """ProfileBootstrapper logs info when profiles directory is empty."""
        profiles_dir = tmp_path / "profiles"
        profiles_dir.mkdir()
        bootstrapper = ProfileBootstrapper(profiles_dir=profiles_dir)
        session = AsyncMock(add=MagicMock())

        await bootstrapper.seed(session)
        session.add.assert_not_called()

    async def test_skips_gitkeep(self, tmp_path: Path) -> None:
        """ProfileBootstrapper ignores .gitkeep files."""
        profiles_dir = tmp_path / "profiles"
        profiles_dir.mkdir()
        (profiles_dir / ".gitkeep").write_text("", encoding="utf-8")
        # Also add a valid profile so the "no_files" path doesn't match
        (profiles_dir / "valid.yml").write_text(
            """
schema_version: "2.0"
slug: valid_mic
name: Valid Mic
description: A valid mic.
audio:
  sample_rate_hz: 48000
  channels: 1
  sample_format: S16LE
processing:
  gain_db: 0.0
  chunk_frames: 4096
stream:
  raw_enabled: true
  processed_enabled: true
  live_stream_enabled: false
  segment_duration_s: 15
""",
            encoding="utf-8",
        )
        bootstrapper = ProfileBootstrapper(profiles_dir=profiles_dir)
        session = AsyncMock(add=MagicMock())
        session.get = AsyncMock(return_value=None)

        await bootstrapper.seed(session)

        # Only the valid profile should be inserted (not .gitkeep)
        assert session.add.call_count == 1
        added = session.add.call_args[0][0]
        assert added.slug == "valid_mic"

    async def test_yaml_parse_error(self, tmp_path: Path) -> None:
        """ProfileBootstrapper skips files with YAML parse errors."""
        profiles_dir = tmp_path / "profiles"
        profiles_dir.mkdir()
        (profiles_dir / "broken.yml").write_text(
            "invalid: yaml: [content: {broken",
            encoding="utf-8",
        )
        bootstrapper = ProfileBootstrapper(profiles_dir=profiles_dir)
        session = AsyncMock(add=MagicMock())

        await bootstrapper.seed(session)
        session.add.assert_not_called()

    async def test_missing_slug(self, tmp_path: Path) -> None:
        """ProfileBootstrapper skips profiles without a slug field."""
        profiles_dir = tmp_path / "profiles"
        profiles_dir.mkdir()
        (profiles_dir / "no_slug.yml").write_text(
            """
name: Missing Slug Mic
description: No slug field
audio:
  sample_rate_hz: 48000
""",
            encoding="utf-8",
        )
        bootstrapper = ProfileBootstrapper(profiles_dir=profiles_dir)
        session = AsyncMock(add=MagicMock())

        await bootstrapper.seed(session)
        session.add.assert_not_called()

    async def test_generic_usb_profile_seeded(self) -> None:
        """Real generic_usb.yml is valid and seeds correctly."""
        from silvasonic.controller.seeder import _get_config_dir

        profiles_dir = _get_config_dir() / "profiles"
        assert (profiles_dir / "generic_usb.yml").exists(), "generic_usb.yml must exist"

        bootstrapper = ProfileBootstrapper(profiles_dir=profiles_dir)
        session = AsyncMock(add=MagicMock())
        session.get = AsyncMock(return_value=None)  # All profiles are new

        await bootstrapper.seed(session)

        # Should have inserted at least the generic_usb profile
        slugs = [call.args[0].slug for call in session.add.call_args_list]
        assert "generic_usb" in slugs, "generic_usb must be seeded"

        # Verify the generic_usb config content
        generic_calls = [c for c in session.add.call_args_list if c.args[0].slug == "generic_usb"]
        generic_db = generic_calls[0].args[0]
        assert generic_db.built_in is True
        assert generic_db.config["audio"]["sample_rate_hz"] == 48000
        assert generic_db.config["audio"]["channels"] == 1
        assert generic_db.config["audio"]["sample_format"] == "S16LE"
        assert generic_db.config["processing"]["gain_db"] == 0.0


@pytest.mark.unit
class TestAllRealProfilesValid:
    """Validate every .yml file in config/profiles/ against the Pydantic schema.

    This test ensures that new or modified seed profiles never silently fail
    Pydantic validation at Controller startup (which would cause them to be
    skipped without any test failure).
    """

    @staticmethod
    def _real_profiles_dir() -> Path:
        from silvasonic.controller.seeder import _get_config_dir

        return _get_config_dir() / "profiles"

    @staticmethod
    def _collect_profile_ids() -> list[str]:
        """Discover all .yml basenames for parametrize IDs."""
        from silvasonic.controller.seeder import _get_config_dir

        d = _get_config_dir() / "profiles"
        return sorted(p.name for p in d.glob("*.yml"))

    @pytest.mark.parametrize(
        "yml_name",
        _collect_profile_ids.__func__(),
        ids=lambda n: n.removesuffix(".yml"),
    )
    def test_profile_passes_pydantic_validation(self, yml_name: str) -> None:
        """Each seed YAML must parse without Pydantic ValidationError."""
        import yaml
        from silvasonic.core.schemas.microphones import MicrophoneProfile

        yml_path = self._real_profiles_dir() / yml_name
        raw = yaml.safe_load(yml_path.read_text(encoding="utf-8"))

        assert isinstance(raw, dict), f"{yml_name}: YAML root must be a mapping"
        assert "slug" in raw, f"{yml_name}: missing required 'slug' field"

        # This will raise ValidationError on schema mismatch
        profile = MicrophoneProfile(**raw)

        # Basic sanity: slug and audio section must be present
        assert profile.slug, f"{yml_name}: slug must not be empty"
        assert profile.audio.sample_rate_hz > 0, f"{yml_name}: sample_rate_hz must be positive"
        assert profile.schema_version == "2.0", f"{yml_name}: schema_version must be 2.0"

    @pytest.mark.parametrize(
        "yml_name",
        _collect_profile_ids.__func__(),
        ids=lambda n: n.removesuffix(".yml"),
    )
    async def test_profile_seeds_to_db(self, yml_name: str) -> None:
        """Each seed YAML must be accepted by ProfileBootstrapper (full pipeline)."""
        profiles_dir = self._real_profiles_dir()
        # Create a temporary dir with only this one profile
        import shutil
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp) / "profiles"
            tmp_dir.mkdir()
            shutil.copy2(profiles_dir / yml_name, tmp_dir / yml_name)

            bootstrapper = ProfileBootstrapper(profiles_dir=tmp_dir)
            session = AsyncMock(add=MagicMock())
            session.get = AsyncMock(return_value=None)

            await bootstrapper.seed(session)

            assert session.add.call_count == 1, (
                f"{yml_name}: ProfileBootstrapper must insert exactly 1 profile, "
                f"got {session.add.call_count} (likely a validation failure)"
            )


# ===================================================================
# ModuleSeeder
# ===================================================================


@pytest.mark.unit
class TestModuleSeeder:
    """Tests for the module switch seeder."""

    async def test_seed_inserts_missing_modules(self) -> None:
        """Seeder inserts a row per worker (as its registry entry says) and cloud_sync (off)."""
        seeder = ModuleSeeder()
        session = AsyncMock(add=MagicMock())
        session.get = AsyncMock(return_value=None)

        await seeder.seed(session)

        added = {call.args[0].id: call.args[0].enabled for call in session.add.call_args_list}
        assert added == {"birdnet": True, "bats": False, "cloud_sync": False}

    async def test_seed_skips_existing_modules(self) -> None:
        """Seeder does not overwrite existing user-modified rows."""
        seeder = ModuleSeeder()
        session = AsyncMock(add=MagicMock())
        # mock that service already exists
        session.get = AsyncMock(return_value=MagicMock())

        await seeder.seed(session)

        # verify session.add was NOT called
        session.add.assert_not_called()


# ===================================================================
# run_all_seeders
# ===================================================================


@pytest.mark.unit
class TestRunAllSeeders:
    """Tests for the run_all_seeders orchestration function."""

    @staticmethod
    def _make_session_factory() -> tuple[MagicMock, list[AsyncMock]]:
        """Create a mock session factory that returns fresh mock sessions.

        Returns (factory_mock, sessions_list) so tests can inspect
        per-seeder commit/rollback calls.
        """
        sessions: list[AsyncMock] = []

        def _new_session() -> AsyncMock:
            s = AsyncMock(add=MagicMock())
            s.get = AsyncMock(return_value=None)
            result_mock = MagicMock()
            result_mock.scalar_one_or_none.return_value = None
            s.execute = AsyncMock(return_value=result_mock)
            sessions.append(s)
            return s

        factory = MagicMock()
        factory.return_value.__aenter__ = AsyncMock(side_effect=_new_session)
        factory.return_value.__aexit__ = AsyncMock(return_value=False)
        return factory, sessions

    async def test_run_all_seeders_happy_path(self) -> None:
        """Happy path: all seeders succeed → empty list, 5 commits."""
        factory, sessions = self._make_session_factory()

        with (
            patch(
                "silvasonic.controller.seeder.ConfigSeeder.seed",
                new_callable=AsyncMock,
            ),
            patch(
                "silvasonic.controller.seeder.ProfileBootstrapper.seed",
                new_callable=AsyncMock,
            ),
            patch(
                "silvasonic.controller.seeder.ModuleSeeder.seed",
                new_callable=AsyncMock,
            ),
            patch(
                "silvasonic.controller.seeder.CloudSyncSeeder.seed",
                new_callable=AsyncMock,
            ),
            patch(
                "silvasonic.controller.seeder.ArchiveBudgetSeeder.seed",
                new_callable=AsyncMock,
            ),
        ):
            result = await run_all_seeders(factory)

        assert result == [], "All seeders succeeded → no failures"
        assert len(sessions) == 5, "Each seeder gets its own session"
        for i, s in enumerate(sessions):
            s.commit.assert_awaited_once(), f"Session {i} must commit exactly once"

    async def test_run_all_seeders_executes_in_declared_order(self) -> None:
        """Seeder execution order is a design constraint (Data Capture Integrity).

        ConfigSeeder and ProfileBootstrapper MUST run first because
        ProfileMatcher depends on recording.auto_enrollment and profiles
        during the Initial Device Scan immediately after seeding.
        """
        factory, _sessions = self._make_session_factory()
        call_order: list[str] = []

        def _track_config(*a: object, **kw: object) -> None:
            call_order.append("config")

        def _track_profiles(*a: object, **kw: object) -> None:
            call_order.append("profiles")

        def _track_modules(*a: object, **kw: object) -> None:
            call_order.append("modules")

        def _track_cloud(*a: object, **kw: object) -> None:
            call_order.append("cloud_sync")

        def _track_budget(*a: object, **kw: object) -> None:
            call_order.append("archive_budget")

        with (
            patch(
                "silvasonic.controller.seeder.ConfigSeeder.seed",
                new_callable=AsyncMock,
                side_effect=_track_config,
            ),
            patch(
                "silvasonic.controller.seeder.ProfileBootstrapper.seed",
                new_callable=AsyncMock,
                side_effect=_track_profiles,
            ),
            patch(
                "silvasonic.controller.seeder.ModuleSeeder.seed",
                new_callable=AsyncMock,
                side_effect=_track_modules,
            ),
            patch(
                "silvasonic.controller.seeder.CloudSyncSeeder.seed",
                new_callable=AsyncMock,
                side_effect=_track_cloud,
            ),
            patch(
                "silvasonic.controller.seeder.ArchiveBudgetSeeder.seed",
                new_callable=AsyncMock,
                side_effect=_track_budget,
            ),
        ):
            await run_all_seeders(factory)

        assert call_order == [
            "config",
            "profiles",
            "modules",
            "cloud_sync",
            "archive_budget",
        ]

    async def test_single_seeder_failure_does_not_block_others(self) -> None:
        """Failure isolation: a crashed seeder must not block remaining seeders.

        The failed seeder's name appears in the returned list,
        its session is rolled back, and others commit normally.
        """
        factory, sessions = self._make_session_factory()

        with (
            patch(
                "silvasonic.controller.seeder.ConfigSeeder.seed",
                new_callable=AsyncMock,
                side_effect=RuntimeError("boom"),
            ),
            patch(
                "silvasonic.controller.seeder.ProfileBootstrapper.seed",
                new_callable=AsyncMock,
            ),
            patch(
                "silvasonic.controller.seeder.ModuleSeeder.seed",
                new_callable=AsyncMock,
            ),
            patch(
                "silvasonic.controller.seeder.CloudSyncSeeder.seed",
                new_callable=AsyncMock,
            ),
            patch(
                "silvasonic.controller.seeder.ArchiveBudgetSeeder.seed",
                new_callable=AsyncMock,
            ),
        ):
            result = await run_all_seeders(factory)

        assert result == ["config"], "Only the failed seeder should be in the list"
        assert len(sessions) == 5, "All 5 seeders attempted (each gets a session)"

        # First session (config) should have been rolled back
        sessions[0].rollback.assert_awaited_once()
        sessions[0].commit.assert_not_awaited()

        # Remaining 4 sessions should have committed
        for s in sessions[1:]:
            s.commit.assert_awaited_once()

    async def test_run_all_seeders_adds_no_users(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Fresh run_all_seeders() never inserts any User rows (ADR-0034)."""
        from silvasonic.core.database.models.system import User

        for var in (
            "SILVASONIC_CLOUD_REMOTE_TYPE",
            "SILVASONIC_CLOUD_REMOTE_URL",
            "SILVASONIC_CLOUD_REMOTE_USER",
            "SILVASONIC_CLOUD_REMOTE_PASS",
            "SILVASONIC_ARCHIVE_BUDGET_BYTES",
            "SILVASONIC_ARCHIVE_BUDGET_START",
            "SILVASONIC_ARCHIVE_BUDGET_END",
        ):
            monkeypatch.delenv(var, raising=False)

        factory, sessions = self._make_session_factory()
        failed = await run_all_seeders(factory)

        assert failed == []
        added_models = [call.args[0] for s in sessions for call in s.add.call_args_list]
        assert not any(isinstance(obj, User) for obj in added_models)


# ===================================================================
# Defaults YAML ↔ Schema Parity (Drift Guard)
# ===================================================================


@pytest.mark.unit
class TestDefaultsYamlParity:
    """Ensure the real defaults.yml stays in sync with the seeder's schema_map.

    These tests catch three classes of drift:
    1. A key added to defaults.yml but missing from schema_map (would be
       seeded without validation).
    2. A key added to schema_map but missing from defaults.yml (would
       never be seeded).
    3. A YAML value that no longer passes Pydantic validation (typo in
       defaults.yml, schema field renamed, etc.).
    """

    @staticmethod
    def _load_real_defaults() -> dict[str, Any]:
        """Load the real config/defaults.yml from the service tree."""
        from silvasonic.controller.seeder import _get_config_dir

        defaults_path = _get_config_dir() / "defaults.yml"
        assert defaults_path.exists(), f"defaults.yml not found at {defaults_path}"
        with defaults_path.open(encoding="utf-8") as f:
            data = yaml.safe_load(f)
        assert isinstance(data, dict)
        return data

    @staticmethod
    def _get_schema_map() -> dict[str, type]:
        """Return the schema map the seeder uses at runtime."""
        from silvasonic.core.schemas.settings import SETTINGS_SECTIONS

        return dict(SETTINGS_SECTIONS)

    def test_yaml_has_no_auth_section(self) -> None:
        """defaults.yml must not contain a legacy auth section (ADR-0034)."""
        defaults = self._load_real_defaults()
        assert "auth" not in defaults

    def test_yaml_keys_covered_by_schema_map(self) -> None:
        """Every config key in defaults.yml has a schema_map entry."""
        defaults = self._load_real_defaults()
        schema_map = self._get_schema_map()
        missing = set(defaults) - set(schema_map)
        assert not missing, f"YAML keys without schema_map entry: {missing}"

    def test_schema_map_keys_present_in_yaml(self) -> None:
        """Every schema_map key has a corresponding section in defaults.yml."""
        defaults = self._load_real_defaults()
        schema_map = self._get_schema_map()
        missing = set(schema_map) - set(defaults)
        assert not missing, f"schema_map keys missing from defaults.yml: {missing}"

    def test_all_yaml_values_pass_pydantic_validation(self) -> None:
        """Every YAML section validates against its Pydantic schema."""
        defaults = self._load_real_defaults()
        schema_map = self._get_schema_map()
        for key, schema_cls in schema_map.items():
            section = defaults.get(key)
            assert section is not None, f"Section '{key}' missing from defaults.yml"
            # This will raise ValidationError if the values don't match the schema
            instance = schema_cls(**section)
            # Round-trip: ensure model_dump matches the original YAML values
            dumped = instance.model_dump()
            for field_name, yaml_value in section.items():
                assert dumped[field_name] == yaml_value, (
                    f"Pydantic default mismatch for {key}.{field_name}: "
                    f"YAML={yaml_value!r}, schema={dumped[field_name]!r}"
                )


# ===================================================================
# Station Seed (ADR-0057 §2.5, ND6 R1-R3)
# ===================================================================


@pytest.mark.unit
class TestStationSeed:
    """Tests for /etc/silvasonic/station-seed.yml seeding in ConfigSeeder (R1-R3)."""

    async def test_seed_overrides_defaults_and_override_yml_on_insert(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R1: valid station-seed.yml wins over defaults.yml and defaults.override.yml."""
        yml = _make_defaults_yml(tmp_path)
        (tmp_path / "defaults.override.yml").write_text(
            """
station:
  name: "Override Name"
  latitude: 10.5
  longitude: 20.5
  timezone: "UTC"
""",
            encoding="utf-8",
        )
        seed_file = tmp_path / "station-seed.yml"
        seed_file.write_text(
            """# Generated by silvasonic provision (ADR-0057 §2.5)
schema_version: 1
station:
  name: "Meadow North"
  latitude: 53.55
  longitude: 9.99
  timezone: "Europe/Berlin"
microphone_profile: "ultramic_384_evo"
""",
            encoding="utf-8",
        )
        monkeypatch.setenv("SILVASONIC_STATION_SEED_PATH", str(seed_file))

        session = _uuid_session()
        session.get = AsyncMock(return_value=None)
        with patch("silvasonic.controller.seeder.uuid7", return_value=uuid.UUID(_STATION_ID)):
            await ConfigSeeder(defaults_path=yml).seed(session)

        added = {call[0][0].section: call[0][0].value for call in session.add.call_args_list}
        assert added["station"] == {
            "id": _STATION_ID,
            "name": "Meadow North",
            "latitude": 53.55,
            "longitude": 9.99,
            "timezone": "Europe/Berlin",
        }
        # R3: microphone_profile is accepted and not stored in station settings.
        assert "microphone_profile" not in added["station"]

    async def test_seed_never_overwrites_existing_station_section(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R1: a station section modified in the app survives restart with the seed file present."""
        yml = _make_defaults_yml(tmp_path)
        seed_file = tmp_path / "station-seed.yml"
        seed_file.write_text(
            """
schema_version: 1
station:
  name: "Original Seed Name"
  latitude: 53.55
  longitude: 9.99
  timezone: "Europe/Berlin"
microphone_profile: null
""",
            encoding="utf-8",
        )
        monkeypatch.setenv("SILVASONIC_STATION_SEED_PATH", str(seed_file))

        existing = MagicMock()
        existing.value = {
            "id": _STATION_ID,
            "name": "Renamed In App",
            "latitude": 48.13,
            "longitude": 11.58,
            "timezone": "Europe/Vienna",
        }
        session = _uuid_session()
        session.get = AsyncMock(return_value=existing)

        await ConfigSeeder(defaults_path=yml).seed(session)

        assert existing.value["name"] == "Renamed In App"
        assert existing.value["latitude"] == 48.13
        assert existing.value["longitude"] == 11.58
        assert existing.value["timezone"] == "Europe/Vienna"
        session.add.assert_not_called()

    async def test_missing_seed_file_uses_defaults_with_no_log_above_debug(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R2 / L5: absent seed file logs debug only and adds no warning/info/error."""
        yml = _make_defaults_yml(tmp_path)
        missing_seed = tmp_path / "absent-seed.yml"
        monkeypatch.setenv("SILVASONIC_STATION_SEED_PATH", str(missing_seed))

        session = _uuid_session()
        session.get = AsyncMock(return_value=None)
        with (
            patch("silvasonic.controller.seeder.uuid7", return_value=uuid.UUID(_STATION_ID)),
            structlog.testing.capture_logs() as captured,
        ):
            await ConfigSeeder(defaults_path=yml).seed(session)

        added = {call[0][0].section: call[0][0].value for call in session.add.call_args_list}
        assert added["station"]["name"] == "Test Station"
        debug_seed_logs = [
            entry
            for entry in captured
            if entry.get("event") == "seeder.config.no_station_seed_file"
        ]
        assert len(debug_seed_logs) == 1
        assert debug_seed_logs[0].get("log_level") == "debug"
        above_debug_events = {
            entry.get("event") for entry in captured if entry.get("log_level") != "debug"
        }
        assert above_debug_events == {"seeder.config.inserted"}

    async def test_symlink_seed_refused_with_single_warning_and_defaults(
        self, tmp_path: Path
    ) -> None:
        """R2: a symlinked station-seed.yml is refused, logs one warning, and uses defaults."""
        yml = _make_defaults_yml(tmp_path)
        target = tmp_path / "real-seed.yml"
        target.write_text(
            "schema_version: 1\nstation:\n  name: 'From Symlink'\n",
            encoding="utf-8",
        )
        link = tmp_path / "station-seed.yml"
        link.symlink_to(target)

        session = _uuid_session()
        session.get = AsyncMock(return_value=None)
        with (
            patch("silvasonic.controller.seeder.uuid7", return_value=uuid.UUID(_STATION_ID)),
            structlog.testing.capture_logs() as captured,
        ):
            await ConfigSeeder(defaults_path=yml, station_seed_path=link).seed(session)

        added = {call[0][0].section: call[0][0].value for call in session.add.call_args_list}
        assert added["station"]["name"] == "Test Station"
        warnings = [e for e in captured if e.get("log_level") == "warning"]
        assert len(warnings) == 1
        assert warnings[0].get("event") == "seeder.config.invalid_station_seed"
        assert "From Symlink" not in repr(captured)

    async def test_oversized_seed_refused_with_single_warning_and_defaults(
        self, tmp_path: Path
    ) -> None:
        """R2: a seed larger than 64 KiB is refused with one warning and defaults."""
        yml = _make_defaults_yml(tmp_path)
        seed_file = tmp_path / "station-seed.yml"
        padding = "#" * (64 * 1024 + 1)
        seed_file.write_text(
            f"schema_version: 1\nstation:\n  name: 'Big'\n{padding}\n",
            encoding="utf-8",
        )

        session = _uuid_session()
        session.get = AsyncMock(return_value=None)
        with (
            patch("silvasonic.controller.seeder.uuid7", return_value=uuid.UUID(_STATION_ID)),
            structlog.testing.capture_logs() as captured,
        ):
            await ConfigSeeder(defaults_path=yml, station_seed_path=seed_file).seed(session)

        added = {call[0][0].section: call[0][0].value for call in session.add.call_args_list}
        assert added["station"]["name"] == "Test Station"
        warnings = [e for e in captured if e.get("log_level") == "warning"]
        assert len(warnings) == 1
        assert warnings[0].get("event") == "seeder.config.invalid_station_seed"

    @pytest.mark.parametrize(
        ("content", "expected_field", "forbidden_value"),
        [
            (": [not: valid: yaml\nsecret_val_99", None, "secret_val_99"),
            ("just-a-scalar-sentinel\n", None, "just-a-scalar-sentinel"),
            (
                "schema_version: 99\nstation:\n  name: 'HalfApplied'\n",
                "schema_version",
                "HalfApplied",
            ),
            (
                "schema_version: 1\nstation:\n  name: 'HalfApplied'\n"
                "unknown_secret_key: 'tok123'\n",
                "unknown_secret_key",
                "tok123",
            ),
            (
                "schema_version: 1\nstation:\n  name: 'HalfApplied'\n  latitude: 123.456\n",
                "station.latitude",
                "123.456",
            ),
            (
                "schema_version: 1\nstation:\n  name: 'HalfApplied'\n  timezone: 'Mars/Olympus'\n",
                "station.timezone",
                "Mars/Olympus",
            ),
            # M1: non-YAMLError exceptions from yaml.safe_load (ValueError, KeyError, Recursion).
            (
                "schema_version: 1\nstation:\n  name: 2026-02-30\n",
                None,
                "2026-02-30",
            ),
            (
                "schema_version: 1\nstation:\n  name: 'HalfApplied'\n"
                "microphone_profile: 2026-13-01\n",
                None,
                "2026-13-01",
            ),
            (
                "schema_version: 1\nstation:\n  name: 2026-01-01T25:00:00\n",
                None,
                "25:00:00",
            ),
            (
                "[" * 1500 + "]" * 1500 + "\n",
                None,
                "[[[[[[",
            ),
            (
                "schema_version: 1\nstation:\n  name: " + ("9" * 5000) + "\n",
                None,
                "9999999999",
            ),
            (
                "schema_version: 1\nstation:\n  name: !!int secret_int_val\n",
                None,
                "secret_int_val",
            ),
            (
                "schema_version: 1\nstation:\n  name: !!bool secret_bool_val\n",
                None,
                "secret_bool_val",
            ),
        ],
    )
    async def test_bad_seed_logs_one_warning_naming_field_not_value_and_never_half_applies(
        self,
        tmp_path: Path,
        content: str,
        expected_field: str | None,
        forbidden_value: str,
    ) -> None:
        """R2: bad YAML, version, unknown key, or bad value logs one warning and falls back."""
        yml = _make_defaults_yml(tmp_path)
        seed_file = tmp_path / "station-seed.yml"
        seed_file.write_text(content, encoding="utf-8")

        session = _uuid_session()
        session.get = AsyncMock(return_value=None)
        with (
            patch("silvasonic.controller.seeder.uuid7", return_value=uuid.UUID(_STATION_ID)),
            structlog.testing.capture_logs() as captured,
        ):
            await ConfigSeeder(defaults_path=yml, station_seed_path=seed_file).seed(session)

        added = {call[0][0].section: call[0][0].value for call in session.add.call_args_list}
        # Defaults applied, never half-applied.
        assert added["station"]["name"] == "Test Station"
        assert added["station"]["latitude"] is None
        assert added["station"]["longitude"] is None
        assert added["station"]["timezone"] is None

        warnings = [e for e in captured if e.get("log_level") == "warning"]
        assert len(warnings) == 1
        assert warnings[0].get("event") == "seeder.config.invalid_station_seed"
        if expected_field is not None:
            assert expected_field in warnings[0].get("fields", [])
        assert forbidden_value not in repr(captured)
        assert "HalfApplied" not in repr(captured)

    async def test_run_all_seeders_survives_non_yamlerror_bad_seed_and_seeds_all_sections(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M1: bad YAML triggering ValueError/KeyError in run_all_seeders still seeds all 6."""
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "profiles").mkdir()
        real_defaults = Path(__file__).resolve().parents[4] / "config" / "defaults.yml"
        (cfg_dir / "defaults.yml").write_text(
            real_defaults.read_text(encoding="utf-8"), encoding="utf-8"
        )
        seed_file = tmp_path / "station-seed.yml"
        seed_file.write_text(
            "schema_version: 1\nstation:\n  name: !!int bad_secret_42\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("SILVASONIC_CONFIG_DIR", str(cfg_dir))
        monkeypatch.setenv("SILVASONIC_STATION_SEED_PATH", str(seed_file))
        for var in (
            "SILVASONIC_CLOUD_REMOTE_TYPE",
            "SILVASONIC_CLOUD_REMOTE_URL",
            "SILVASONIC_CLOUD_REMOTE_USER",
            "SILVASONIC_CLOUD_REMOTE_PASS",
            "SILVASONIC_ARCHIVE_BUDGET_BYTES",
            "SILVASONIC_ARCHIVE_BUDGET_START",
            "SILVASONIC_ARCHIVE_BUDGET_END",
        ):
            monkeypatch.delenv(var, raising=False)

        factory, sessions = TestRunAllSeeders._make_session_factory()
        with structlog.testing.capture_logs() as captured:
            failed = await run_all_seeders(factory)

        assert failed == []
        added_sections = {
            call.args[0].section
            for call in sessions[0].add.call_args_list
            if hasattr(call.args[0], "section")
        }
        assert added_sections == {"station", "recording", "storage", "sync", "birdnet", "bats"}
        seed_warnings = [
            e for e in captured if e.get("event") == "seeder.config.invalid_station_seed"
        ]
        assert len(seed_warnings) == 1
        assert seed_warnings[0].get("log_level") == "warning"
        assert "bad_secret_42" not in repr(captured)

    async def test_run_all_seeders_applies_override_and_station_seed_wins_over_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L4: run_all_seeders merges defaults.override.yml and station-seed.yml wins over it."""
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "profiles").mkdir()
        (cfg_dir / "defaults.yml").write_text(
            "station:\n  name: 'Base Name'\n  latitude: null\n  longitude: null\n",
            encoding="utf-8",
        )
        (cfg_dir / "defaults.override.yml").write_text(
            "station:\n  name: 'Override Name'\n  latitude: 12.5\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("SILVASONIC_CONFIG_DIR", str(cfg_dir))
        for var in (
            "SILVASONIC_CLOUD_REMOTE_TYPE",
            "SILVASONIC_CLOUD_REMOTE_URL",
            "SILVASONIC_CLOUD_REMOTE_USER",
            "SILVASONIC_CLOUD_REMOTE_PASS",
            "SILVASONIC_ARCHIVE_BUDGET_BYTES",
            "SILVASONIC_ARCHIVE_BUDGET_START",
            "SILVASONIC_ARCHIVE_BUDGET_END",
        ):
            monkeypatch.delenv(var, raising=False)

        # Without station-seed.yml, defaults.override.yml is applied by run_all_seeders.
        monkeypatch.setenv("SILVASONIC_STATION_SEED_PATH", str(tmp_path / "absent.yml"))
        factory1, sessions1 = TestRunAllSeeders._make_session_factory()
        assert await run_all_seeders(factory1) == []
        added1 = {
            call.args[0].section: call.args[0].value for call in sessions1[0].add.call_args_list
        }
        assert added1["station"]["name"] == "Override Name"
        assert added1["station"]["latitude"] == 12.5

        # With station-seed.yml, seed wins over both defaults.yml and defaults.override.yml.
        seed_file = tmp_path / "station-seed.yml"
        seed_file.write_text(
            "schema_version: 1\nstation:\n  name: 'Seed Name'\n  latitude: 53.5\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("SILVASONIC_STATION_SEED_PATH", str(seed_file))
        factory2, sessions2 = TestRunAllSeeders._make_session_factory()
        assert await run_all_seeders(factory2) == []
        added2 = {
            call.args[0].section: call.args[0].value for call in sessions2[0].add.call_args_list
        }
        assert added2["station"]["name"] == "Seed Name"
        assert added2["station"]["latitude"] == 53.5

    @pytest.mark.parametrize(
        ("override_content", "expect_warning"),
        [
            (None, False),
            ("# Developer overrides template\n# station:\n#   name: Dev\n", False),
            (": [broken: yaml\n", True),
            ("recording:\n", True),
            ("just-a-scalar\n", True),
        ],
    )
    async def test_run_all_seeders_optional_override_never_warns_absent_or_aborts_on_fault(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        override_content: str | None,
        expect_warning: bool,
    ) -> None:
        """F1: absent/commented defaults.override.yml is quiet; bad override warns and seeds."""
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "profiles").mkdir()
        real_defaults = Path(__file__).resolve().parents[4] / "config" / "defaults.yml"
        (cfg_dir / "defaults.yml").write_text(
            real_defaults.read_text(encoding="utf-8"), encoding="utf-8"
        )
        if override_content is not None:
            (cfg_dir / "defaults.override.yml").write_text(override_content, encoding="utf-8")

        monkeypatch.setenv("SILVASONIC_CONFIG_DIR", str(cfg_dir))
        monkeypatch.setenv("SILVASONIC_STATION_SEED_PATH", str(tmp_path / "absent-seed.yml"))
        for var in (
            "SILVASONIC_CLOUD_REMOTE_TYPE",
            "SILVASONIC_CLOUD_REMOTE_URL",
            "SILVASONIC_CLOUD_REMOTE_USER",
            "SILVASONIC_CLOUD_REMOTE_PASS",
            "SILVASONIC_ARCHIVE_BUDGET_BYTES",
            "SILVASONIC_ARCHIVE_BUDGET_START",
            "SILVASONIC_ARCHIVE_BUDGET_END",
        ):
            monkeypatch.delenv(var, raising=False)

        factory, sessions = TestRunAllSeeders._make_session_factory()
        with structlog.testing.capture_logs() as captured:
            failed = await run_all_seeders(factory)

        assert failed == []
        added_sections = {
            call.args[0].section
            for call in sessions[0].add.call_args_list
            if hasattr(call.args[0], "section")
        }
        assert added_sections == {"station", "recording", "storage", "sync", "birdnet", "bats"}

        above_info = [e for e in captured if e.get("log_level") in ("warning", "error", "critical")]
        if expect_warning:
            assert len(above_info) == 1
            assert above_info[0].get("log_level") == "warning"
            assert above_info[0].get("event") == "seeder.config.invalid_override"
        else:
            assert above_info == []

    async def test_a_refused_override_value_falls_back_to_the_shipped_section(
        self, tmp_path: Path
    ) -> None:
        """A bad value in the override costs the override of that section, not the section."""
        defaults = tmp_path / "defaults.yml"
        defaults.write_text("station:\n  name: Shipped\nstorage: {}\n", encoding="utf-8")
        (tmp_path / "defaults.override.yml").write_text(
            "station:\n  latitude: 999\n", encoding="utf-8"
        )
        factory, sessions = TestRunAllSeeders._make_session_factory()
        async with factory() as session:
            with structlog.testing.capture_logs() as captured:
                await ConfigSeeder(
                    defaults_path=defaults,
                    station_id_path=tmp_path / "absent-id",
                    station_seed_path=tmp_path / "absent-seed.yml",
                ).seed(session)

        added = {c.args[0].section: c.args[0].value for c in sessions[0].add.call_args_list}
        assert added["station"]["name"] == "Shipped"
        assert added["station"]["latitude"] is None
        assert [e["section"] for e in captured if e["log_level"] == "error"] == ["station"]
