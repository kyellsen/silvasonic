"""Unit tests for ConfigSeeder, ProfileBootstrapper, ModuleSeeder, AuthSeeder, run_all_seeders.

Covers defaults insertion, skip-existing, Pydantic validation, YAML loading,
bcrypt hashing, edge cases (missing files, invalid YAML, .gitkeep), and
schema_map ↔ defaults.yml parity.
"""

import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from silvasonic.controller.seeder import (
    AuthSeeder,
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
        # No pyproject.toml anywhere — uses /tmp which has no pyproject.toml above
        leaf = tmp_path / "nowhere" / "deep" / "file.py"
        leaf.parent.mkdir(parents=True)

        result = _find_service_root(start=leaf)
        # Fallback: start.parent
        assert result == leaf.parent

    def test_get_config_dir(self) -> None:
        """_get_config_dir returns the root config directory."""
        _get_config_dir.cache_clear()
        result = _get_config_dir()
        assert result.name == "config"
        # The repository root, whatever the checkout is called (a worktree, a clone)
        assert (result.parent / "compose.yml").is_file() or result.parent == Path("/app")

    def test_get_defaults_yml(self) -> None:
        """_get_defaults_yml returns config_dir/defaults.yml."""
        _get_defaults_yml.cache_clear()
        try:
            with patch(
                "silvasonic.controller.seeder._get_config_dir",
                return_value=Path("/fake/config"),
            ):
                result = _get_defaults_yml()
            assert result == Path("/fake/config/defaults.yml")
        finally:
            _get_defaults_yml.cache_clear()

    def test_get_profiles_dir(self) -> None:
        """_get_profiles_dir returns config_dir/profiles."""
        _get_profiles_dir.cache_clear()
        try:
            with patch(
                "silvasonic.controller.seeder._get_config_dir",
                return_value=Path("/fake/config"),
            ):
                result = _get_profiles_dir()
            assert result == Path("/fake/config/profiles")
        finally:
            _get_profiles_dir.cache_clear()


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
    """Create a valid defaults.yml covering ALL seeder keys.

    Mirrors the real defaults.yml structure so that ConfigSeeder exercises
    every entry in its schema_map (station, recording, storage, sync, birdnet)
    plus the auth block handled by AuthSeeder.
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

auth:
  default_username: "admin"
  default_password: "testpass"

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

        # Should seed all 5 sections (auth is handled by AuthSeeder)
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
# AuthSeeder
# ===================================================================


@pytest.mark.unit
class TestAuthSeeder:
    """Tests for the AuthSeeder class."""

    async def test_seed_creates_admin(self, tmp_path: Path) -> None:
        """AuthSeeder creates default admin user with bcrypt hash."""
        yml = _make_defaults_yml(tmp_path)
        seeder = AuthSeeder(defaults_path=yml)

        # Mock: no existing user
        result_mock = MagicMock()
        result_mock.scalar_one_or_none.return_value = None
        session = AsyncMock(add=MagicMock())
        session.execute = AsyncMock(return_value=result_mock)

        # Mock bcrypt to avoid ~200ms CPU-intensive hashing in unit tests.
        # Real bcrypt behaviour is covered by integration tests.
        with patch(
            "silvasonic.controller.seeder.bcrypt.hashpw",
            return_value=b"$2b$12$mockhashvalue",
        ):
            await seeder.seed(session)

        assert session.add.call_count == 1
        added = session.add.call_args[0][0]
        assert added.username == "admin"
        # Verify bcrypt hash format
        assert added.password_hash.startswith("$2")

    async def test_seed_skips_existing_user(self, tmp_path: Path) -> None:
        """AuthSeeder skips if admin user already exists."""
        yml = _make_defaults_yml(tmp_path)
        seeder = AuthSeeder(defaults_path=yml)

        existing = MagicMock()
        result_mock = MagicMock()
        result_mock.scalar_one_or_none.return_value = existing
        session = AsyncMock(add=MagicMock())
        session.execute = AsyncMock(return_value=result_mock)

        await seeder.seed(session)
        session.add.assert_not_called()

    async def test_missing_defaults_file(self, tmp_path: Path) -> None:
        """AuthSeeder gracefully handles missing defaults.yml."""
        seeder = AuthSeeder(defaults_path=tmp_path / "nonexistent.yml")
        session = AsyncMock(add=MagicMock())

        await seeder.seed(session)
        session.add.assert_not_called()

    async def test_no_auth_section(self, tmp_path: Path) -> None:
        """AuthSeeder skips when defaults.yml has no auth section."""
        yml = tmp_path / "defaults.yml"
        yml.write_text(
            """
system:
  latitude: null
""",
            encoding="utf-8",
        )
        seeder = AuthSeeder(defaults_path=yml)
        session = AsyncMock(add=MagicMock())

        await seeder.seed(session)
        session.add.assert_not_called()

    async def test_invalid_yaml_content(self, tmp_path: Path) -> None:
        """AuthSeeder handles non-dict YAML content."""
        yml = tmp_path / "defaults.yml"
        yml.write_text("just a string\n", encoding="utf-8")
        seeder = AuthSeeder(defaults_path=yml)
        session = AsyncMock(add=MagicMock())

        await seeder.seed(session)
        session.add.assert_not_called()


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
        """Happy path: all seeders succeed → empty list, 6 commits."""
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
            patch(
                "silvasonic.controller.seeder.AuthSeeder.seed",
                new_callable=AsyncMock,
            ),
        ):
            result = await run_all_seeders(factory)

        assert result == [], "All seeders succeeded → no failures"
        assert len(sessions) == 6, "Each seeder gets its own session"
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

        def _track_auth(*a: object, **kw: object) -> None:
            call_order.append("auth")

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
            patch(
                "silvasonic.controller.seeder.AuthSeeder.seed",
                new_callable=AsyncMock,
                side_effect=_track_auth,
            ),
        ):
            await run_all_seeders(factory)

        assert call_order == [
            "config",
            "profiles",
            "modules",
            "cloud_sync",
            "archive_budget",
            "auth",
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
            patch(
                "silvasonic.controller.seeder.AuthSeeder.seed",
                new_callable=AsyncMock,
            ),
        ):
            result = await run_all_seeders(factory)

        assert result == ["config"], "Only the failed seeder should be in the list"
        assert len(sessions) == 6, "All 6 seeders attempted (each gets a session)"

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
        """Every config key in defaults.yml (except 'auth') has a schema_map entry."""
        defaults = self._load_real_defaults()
        schema_map = self._get_schema_map()
        yaml_config_keys = {k for k in defaults if k != "auth"}
        missing = yaml_config_keys - set(schema_map)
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
