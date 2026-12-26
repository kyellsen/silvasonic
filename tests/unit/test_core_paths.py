"""Unit tests for silvasonic.core.paths, database.location, and DatabaseSettings (ADR-0042 §2.4)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_ALL_PATH_ENV_VARS = (
    "SILVASONIC_DATA_ROOT",
    "SILVASONIC_DB_PATH",
    "SILVASONIC_RECORDINGS_DIR",
    "SILVASONIC_PROCESSOR_DIR",
    "SILVASONIC_CONFIG_DIR",
    "SILVASONIC_RECORDER_CONFIG_DIR",
    "SILVASONIC_WORKER_MARKERS_DIR",
    "SILVASONIC_MODELS_DIR",
    "SILVASONIC_BIRDNET_MODEL_DIR",
    "SILVASONIC_BATS_MODEL_DIR",
    "SILVASONIC_BIRDNET_DIR",
    "SILVASONIC_BATS_DIR",
    "SILVASONIC_NETWORK_HELPER_DIR",
    "SILVASONIC_NETWORK_HELPER_STATE_DIR",
)


@pytest.fixture(autouse=True)
def _clean_path_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start each test with no path environment variables set."""
    for name in _ALL_PATH_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.unit
class TestDataRoot:
    """data_root() returns Path when SILVASONIC_DATA_ROOT is set and non-empty, else None."""

    def test_unset_returns_none(self) -> None:
        from silvasonic.core.paths import data_root

        assert data_root() is None

    @pytest.mark.parametrize("raw", ["", "   "])
    def test_empty_or_whitespace_returns_none(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        from silvasonic.core.paths import data_root

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", raw)
        assert data_root() is None

    def test_set_returns_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from silvasonic.core.paths import data_root

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", "/tmp/station")
        assert data_root() == Path("/tmp/station")


@pytest.mark.unit
class TestPathPrecedence:
    """Explicit env var > SILVASONIC_DATA_ROOT/<subpath> > legacy container default."""

    def test_legacy_defaults_when_nothing_is_set(self) -> None:
        from silvasonic.core import paths

        assert paths.database_path() == Path("/data/database/silvasonic.db")
        assert paths.recorder_dir() == Path("/data/recorder")
        assert paths.processor_dir() == Path("/data/processor")
        assert paths.config_dir() == Path("/data/config")
        assert paths.recorder_config_dir() == Path("/data/config/recorder")
        assert paths.worker_markers_dir() == Path("/data/config/modules")
        assert paths.models_dir("birdnet") == Path("/app/models")
        assert paths.models_dir("bats") == Path("/app/models")
        assert paths.analyzer_dir("birdnet") == Path("/data/birdnet")
        assert paths.analyzer_dir("bats") == Path("/data/bats")
        assert paths.network_helper_dir() == Path("/var/lib/silvasonic/network-helper")

    def test_data_root_resolves_all_subpaths(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from silvasonic.core import paths

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", "/tmp/station")

        assert paths.database_path() == Path("/tmp/station/database/silvasonic.db")
        assert paths.recorder_dir() == Path("/tmp/station/recorder")
        assert paths.processor_dir() == Path("/tmp/station/processor")
        assert paths.config_dir() == Path("/tmp/station/config")
        assert paths.recorder_config_dir() == Path("/tmp/station/config/recorder")
        assert paths.worker_markers_dir() == Path("/tmp/station/config/modules")
        assert paths.models_dir("birdnet") == Path("/tmp/station/models/birdnet")
        assert paths.models_dir("bats") == Path("/tmp/station/models/bats")
        assert paths.analyzer_dir("birdnet") == Path("/tmp/station/birdnet")
        assert paths.analyzer_dir("bats") == Path("/tmp/station/bats")
        assert paths.network_helper_dir() == Path("/tmp/station/network-helper")

    def test_explicit_env_vars_win_over_data_root(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from silvasonic.core import paths

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", "/tmp/station")
        monkeypatch.setenv("SILVASONIC_DB_PATH", "/custom/db/my.db")
        monkeypatch.setenv("SILVASONIC_RECORDINGS_DIR", "/custom/recordings")
        monkeypatch.setenv("SILVASONIC_PROCESSOR_DIR", "/custom/processor")
        monkeypatch.setenv("SILVASONIC_CONFIG_DIR", "/opt/silvasonic/current/share/config")
        monkeypatch.setenv("SILVASONIC_RECORDER_CONFIG_DIR", "/custom/rec-config")
        monkeypatch.setenv("SILVASONIC_WORKER_MARKERS_DIR", "/custom/modules")
        monkeypatch.setenv("SILVASONIC_MODELS_DIR", "/custom/models")
        monkeypatch.setenv("SILVASONIC_BIRDNET_MODEL_DIR", "/custom/birdnet-models")
        monkeypatch.setenv("SILVASONIC_BIRDNET_DIR", "/custom/birdnet-ws")
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_STATE_DIR", "/custom/network-helper")

        assert paths.database_path() == Path("/custom/db/my.db")
        assert paths.recorder_dir() == Path("/custom/recordings")
        assert paths.processor_dir() == Path("/custom/processor")
        assert paths.config_dir() == Path("/opt/silvasonic/current/share/config")
        assert paths.recorder_config_dir() == Path("/custom/rec-config")
        assert paths.worker_markers_dir() == Path("/custom/modules")
        assert paths.models_dir("birdnet") == Path("/custom/birdnet-models")
        assert paths.models_dir("bats") == Path("/custom/models/bats")
        assert paths.analyzer_dir("birdnet") == Path("/custom/birdnet-ws")
        assert paths.analyzer_dir("bats") == Path("/tmp/station/bats")
        assert paths.network_helper_dir() == Path("/custom/network-helper")

    def test_shipped_config_dir_override_does_not_redirect_writable_data_config(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """E-2 sets SILVASONIC_CONFIG_DIR to share/config; writable dirs stay in data_root."""
        from silvasonic.core import paths

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", "/var/lib/silvasonic")
        monkeypatch.setenv("SILVASONIC_CONFIG_DIR", "/opt/silvasonic/current/share/config")

        assert paths.config_dir() == Path("/opt/silvasonic/current/share/config")
        assert paths.recorder_config_dir() == Path("/var/lib/silvasonic/config/recorder")
        assert paths.worker_markers_dir() == Path("/var/lib/silvasonic/config/modules")

    def test_r3_finding9_compose_socket_env_does_not_redirect_network_helper_state_dir(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review r3 F9: SILVASONIC_NETWORK_HELPER_DIR is compose's socket dir, not state dir."""
        from silvasonic.core import paths

        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_DIR", "/run/silvasonic-network-helper")
        assert paths.network_helper_dir() == Path("/var/lib/silvasonic/network-helper")

        assert paths.NETWORK_HELPER_STATE_DIR_ENV == "SILVASONIC_NETWORK_HELPER_STATE_DIR"
        monkeypatch.setenv("SILVASONIC_NETWORK_HELPER_STATE_DIR", "/custom/nh-state")
        assert paths.network_helper_dir() == Path("/custom/nh-state")

    @pytest.mark.parametrize("bad_name", ["", ".", "..", "../etc", "bird/net", "bird net"])
    def test_invalid_analyzer_name_raises_value_error(self, bad_name: str) -> None:
        from silvasonic.core import paths

        with pytest.raises(ValueError, match="analyzer"):
            paths.models_dir(bad_name)
        with pytest.raises(ValueError, match="analyzer"):
            paths.analyzer_dir(bad_name)


@pytest.mark.unit
class TestDatabaseSettingsDataRoot:
    """DatabaseSettings and database.location honour SILVASONIC_DATA_ROOT dynamically."""

    def test_database_settings_honours_data_root(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from silvasonic.core.database.location import database_path
        from silvasonic.core.settings import DatabaseSettings

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", "/tmp/station")

        settings = DatabaseSettings()
        expected = Path("/tmp/station/database/silvasonic.db")
        assert expected == settings.SILVASONIC_DB_PATH
        assert settings.database_url == f"sqlite+aiosqlite:///{expected}"
        assert database_path() == expected

    def test_database_settings_explicit_db_path_wins_over_data_root(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from silvasonic.core.database.location import database_path
        from silvasonic.core.settings import DatabaseSettings

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", "/tmp/station")
        monkeypatch.setenv("SILVASONIC_DB_PATH", "/elsewhere/custom.db")

        settings = DatabaseSettings()
        expected = Path("/elsewhere/custom.db")
        assert expected == settings.SILVASONIC_DB_PATH
        assert database_path() == expected

    def test_database_settings_evaluates_data_root_per_instantiation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SILVASONIC_DB_PATH uses default_factory, not a class-definition-time constant."""
        from silvasonic.core.settings import DatabaseSettings

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", "/tmp/station-a")
        first = DatabaseSettings().SILVASONIC_DB_PATH

        monkeypatch.setenv("SILVASONIC_DATA_ROOT", "/tmp/station-b")
        second = DatabaseSettings().SILVASONIC_DB_PATH

        assert first == Path("/tmp/station-a/database/silvasonic.db")
        assert second == Path("/tmp/station-b/database/silvasonic.db")


@pytest.mark.unit
class TestPathsStdlibOnly:
    """silvasonic.core.paths loads zero third-party packages (used by database.migrate)."""

    def test_import_loads_no_third_party_libraries(self) -> None:
        code = (
            "import sys, silvasonic.core.paths\n"
            "heavy = ('sqlalchemy', 'aiosqlite', 'pydantic', 'pydantic_settings', 'structlog')\n"
            "print(sorted(name for name in heavy if name in sys.modules))\n"
        )
        env = {**os.environ, "PYTHONPATH": str(Path.cwd() / "packages/core/src")}
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        assert proc.stdout.strip() == "[]"
