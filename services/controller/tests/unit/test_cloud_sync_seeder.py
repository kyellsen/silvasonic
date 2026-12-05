"""Unit tests for CloudSyncSeeder — env-driven cloud credential seeding.

Covers all-vars-set, partial vars, no vars, UPSERT overwrite,
missing encryption key, WebDAV auto-vendor detection, the
``cloud_sync`` module switch, and the rejection of remote types and
configs the ``.env`` path cannot build.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError
from silvasonic.controller.seeder import CloudSyncSeeder
from silvasonic.core.database.models.system import Module, SettingsSection
from silvasonic.core.schemas.cloud_sync import S3Config


def _make_env(
    *,
    remote_type: str = "webdav",
    remote_url: str = "https://cloud.example.de/remote.php/webdav/",
    remote_user: str = "admin",
    remote_pass: str = "secret123",
    encryption_key: str | None = None,
) -> dict[str, str]:
    """Build a complete set of cloud sync env vars."""
    env: dict[str, str] = {
        "SILVASONIC_CLOUD_REMOTE_TYPE": remote_type,
        "SILVASONIC_CLOUD_REMOTE_URL": remote_url,
        "SILVASONIC_CLOUD_REMOTE_USER": remote_user,
        "SILVASONIC_CLOUD_REMOTE_PASS": remote_pass,
    }
    if encryption_key is not None:
        env["SILVASONIC_ENCRYPTION_KEY"] = encryption_key
    return env


def _session_with(*, sync: Any = None, module: Module | None = None) -> tuple[AsyncMock, MagicMock]:
    """Mock session whose ``get()`` returns *sync* / *module* by model class."""

    async def _get(model: type, key: str) -> Any:
        if model is SettingsSection and key == "sync":
            return sync
        if model is Module and key == "cloud_sync":
            return module
        return None

    add = MagicMock()
    session = AsyncMock(add=add)
    session.get = AsyncMock(side_effect=_get)
    return session, add


def _added(add: MagicMock, model: type) -> list[Any]:
    """Objects of *model* passed to ``session.add()``."""
    return [c.args[0] for c in add.call_args_list if isinstance(c.args[0], model)]


@pytest.mark.unit
class TestCloudSyncSeeder:
    """Tests for the CloudSyncSeeder class."""

    async def test_all_env_vars_set_seeds_encrypted(self) -> None:
        """All 4 vars → sync section with enc: values, cloud_sync module on."""
        key = Fernet.generate_key().decode()
        env = _make_env(encryption_key=key)

        session, add = _session_with()  # No sync section, no module row

        seeder = CloudSyncSeeder()
        with patch.dict("os.environ", env, clear=True):
            await seeder.seed(session)

        # Should have inserted the sync section and the module switch
        sections = _added(add, SettingsSection)
        assert len(sections) == 1
        assert sections[0].section == "sync"
        modules = _added(add, Module)
        assert len(modules) == 1
        assert modules[0].id == "cloud_sync"
        assert modules[0].enabled is True

        value = sections[0].value
        assert "enabled" not in value  # the switch lives in modules
        assert value["remote_type"] == "webdav"
        assert value["remote_config"]["user"].startswith("enc:")
        assert value["remote_config"]["pass"].startswith("enc:")
        # URL should NOT be encrypted
        assert value["remote_config"]["url"] == "https://cloud.example.de/remote.php/webdav/"

    async def test_partial_env_vars_skips(self) -> None:
        """Only 2 of 4 vars → no DB change, debug log."""
        env = {
            "SILVASONIC_CLOUD_REMOTE_TYPE": "webdav",
            "SILVASONIC_CLOUD_REMOTE_URL": "https://example.com/webdav/",
            # Missing USER and PASS
        }

        session = AsyncMock(add=MagicMock())
        seeder = CloudSyncSeeder()
        with patch.dict("os.environ", env, clear=True):
            await seeder.seed(session)

        session.add.assert_not_called()
        session.get.assert_not_called()

    async def test_no_env_vars_skips(self) -> None:
        """No vars → no DB change, no error."""
        session = AsyncMock(add=MagicMock())
        seeder = CloudSyncSeeder()
        with patch.dict("os.environ", {}, clear=True):
            await seeder.seed(session)

        session.add.assert_not_called()
        session.get.assert_not_called()

    async def test_upsert_overwrites_existing(self) -> None:
        """Existing sync section in DB → overwritten with new .env values."""
        key = Fernet.generate_key().decode()
        env = _make_env(
            remote_url="https://dav.example.org/files/",
            remote_user="station",
            remote_pass="secret",
            encryption_key=key,
        )

        # Simulate existing sync section in DB with different values
        existing = MagicMock()
        existing.value = {
            "poll_interval_s": 60,
            "bandwidth_limit_bytes_per_s": 2_097_152,
            "window": {"start": "22:00", "end": "06:00"},
            "remote_type": "sftp",
            "remote_config": {"host": "old"},
        }
        module = Module(id="cloud_sync", enabled=False)

        session, add = _session_with(sync=existing, module=module)

        seeder = CloudSyncSeeder()
        with patch.dict("os.environ", env, clear=True):
            await seeder.seed(session)

        # Should NOT have called session.add (UPSERT = update existing rows)
        add.assert_not_called()

        # Existing value should be updated with merged values
        merged: dict[str, Any] = existing.value
        assert merged["remote_type"] == "webdav"
        assert merged["remote_config"]["url"] == "https://dav.example.org/files/"
        assert "host" not in merged["remote_config"]
        assert merged["remote_config"]["user"].startswith("enc:")
        # Preserved from existing: poll interval, bandwidth, window
        assert merged["poll_interval_s"] == 60
        assert merged["bandwidth_limit_bytes_per_s"] == 2_097_152
        assert merged["window"] == {"start": "22:00", "end": "06:00"}
        # The upload is switched on in the modules table
        assert module.enabled is True

    async def test_missing_encryption_key_errors(self) -> None:
        """Credentials set but no SILVASONIC_ENCRYPTION_KEY → clear error, skip."""
        env = _make_env()  # No encryption_key

        session = AsyncMock(add=MagicMock())
        seeder = CloudSyncSeeder()
        with patch.dict("os.environ", env, clear=True):
            await seeder.seed(session)

        session.add.assert_not_called()
        session.get.assert_not_called()

    async def test_webdav_auto_vendor_nextcloud(self) -> None:
        """remote_type=webdav + URL with /webdav/ → vendor=nextcloud auto-set."""
        key = Fernet.generate_key().decode()
        env = _make_env(
            remote_url="https://my-storageshare.de/remote.php/webdav/",
            encryption_key=key,
        )

        session, add = _session_with()

        seeder = CloudSyncSeeder()
        with patch.dict("os.environ", env, clear=True):
            await seeder.seed(session)

        added = _added(add, SettingsSection)[0]
        assert added.value["remote_config"]["vendor"] == "nextcloud"

    async def test_remote_type_is_normalised(self) -> None:
        """REMOTE_TYPE=" WebDAV " → stored as "webdav", module switched on."""
        key = Fernet.generate_key().decode()
        env = _make_env(remote_type=" WebDAV ", encryption_key=key)

        session, add = _session_with()

        with patch.dict("os.environ", env, clear=True):
            await CloudSyncSeeder().seed(session)

        added = _added(add, SettingsSection)[0]
        assert added.value["remote_type"] == "webdav"
        assert added.value["remote_config"]["vendor"] == "nextcloud"
        assert _added(add, Module)[0].enabled is True

    async def test_sftp_seeds_host_port_and_no_shell(self) -> None:
        """sftp://host:port → host and port split out, shell_type none, module on (ADR-0040)."""
        key = Fernet.generate_key().decode()
        env = _make_env(
            remote_type="sftp", remote_url="sftp://192.168.188.123:2222", encryption_key=key
        )
        session, add = _session_with()

        with patch.dict("os.environ", env, clear=True):
            await CloudSyncSeeder().seed(session)

        config = _added(add, SettingsSection)[0].value["remote_config"]
        assert config["host"] == "192.168.188.123"
        assert config["port"] == "2222"
        assert config["shell_type"] == "none"
        assert "url" not in config
        assert config["user"].startswith("enc:")
        assert config["pass"].startswith("enc:")
        assert _added(add, Module)[0].enabled is True

    async def test_sftp_without_port_keeps_the_default(self) -> None:
        """sftp://host → no port key, rclone uses 22."""
        key = Fernet.generate_key().decode()
        env = _make_env(remote_type="SFTP", remote_url="sftp://nas.local", encryption_key=key)
        session, add = _session_with()

        with patch.dict("os.environ", env, clear=True):
            await CloudSyncSeeder().seed(session)

        config = _added(add, SettingsSection)[0].value["remote_config"]
        assert config["host"] == "nas.local"
        assert "port" not in config

    @pytest.mark.parametrize(
        "remote_url", ["https://nas.local/", "sftp://", "192.168.188.123", "sftp://nas:99999"]
    )
    async def test_sftp_url_without_host_is_rejected(self, remote_url: str) -> None:
        """An SFTP URL that names no host (or a bad port) → error, nothing stored, no secret."""
        key = Fernet.generate_key().decode()
        env = _make_env(remote_type="sftp", remote_url=remote_url, encryption_key=key)
        module = Module(id="cloud_sync", enabled=False)
        session, add = _session_with(module=module)

        with (
            patch.dict("os.environ", env, clear=True),
            patch("silvasonic.controller.seeder.log") as log,
        ):
            await CloudSyncSeeder().seed(session)

        add.assert_not_called()
        assert module.enabled is False
        assert log.error.call_args.args[0] == "seeder.cloud_sync.invalid_sftp_url"
        assert "secret123" not in repr(log.mock_calls)

    @pytest.mark.parametrize("remote_type", ["s3", "drive", "dropbox"])
    async def test_non_webdav_type_is_rejected(self, remote_type: str) -> None:
        """Any type but webdav and sftp → error log, sync and module left untouched."""
        key = Fernet.generate_key().decode()
        env = _make_env(remote_type=remote_type, encryption_key=key)

        existing = MagicMock()
        existing.value = {"remote_type": "webdav", "remote_config": {"url": "kept"}}
        module = Module(id="cloud_sync", enabled=False)
        session, add = _session_with(sync=existing, module=module)

        with (
            patch.dict("os.environ", env, clear=True),
            patch("silvasonic.controller.seeder.log") as log,
        ):
            await CloudSyncSeeder().seed(session)

        add.assert_not_called()
        assert existing.value == {"remote_type": "webdav", "remote_config": {"url": "kept"}}
        assert module.enabled is False
        log.error.assert_called_once()
        event, kwargs = log.error.call_args.args[0], log.error.call_args.kwargs
        assert event == "seeder.cloud_sync.unsupported_remote_type"
        assert kwargs["remote_type"] == remote_type.lower()
        assert "secret123" not in repr(log.mock_calls)

    async def test_rejected_remote_config_logs_field_names_only(self) -> None:
        """validate_rclone_config rejects → field names logged, no secret, nothing stored."""
        key = Fernet.generate_key().decode()
        env = _make_env(encryption_key=key)

        def _reject(_type: str, _config: dict[str, Any]) -> Any:
            # A pydantic error whose text quotes the plaintext credentials.
            return S3Config.model_validate({"secret_access_key": "secret123"})

        with pytest.raises(ValidationError, match="secret123"):
            _reject("webdav", {})  # precondition: str(exc) carries the secret

        module = Module(id="cloud_sync", enabled=False)
        session, add = _session_with(module=module)

        with (
            patch.dict("os.environ", env, clear=True),
            patch("silvasonic.controller.seeder.validate_rclone_config", side_effect=_reject),
            patch("silvasonic.controller.seeder.log") as log,
        ):
            await CloudSyncSeeder().seed(session)

        add.assert_not_called()
        assert module.enabled is False
        log.error.assert_called_once()
        event, kwargs = log.error.call_args.args[0], log.error.call_args.kwargs
        assert event == "seeder.cloud_sync.invalid_remote_config"
        assert kwargs == {"remote_type": "webdav", "fields": ["access_key_id"]}
        assert "secret123" not in repr(log.mock_calls)
