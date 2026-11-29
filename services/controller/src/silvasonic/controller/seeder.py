"""Startup seeders for Controller — idempotent DB bootstrapping (ADR-0023).

Seeder execution order (recorder-critical first):
    ConfigSeeder → ProfileBootstrapper → ModuleSeeder → CloudSyncSeeder → AuthSeeder

Each seeder runs in its own transaction (per-seeder commit/rollback).
All use INSERT ON CONFLICT DO NOTHING — existing user values are never overwritten.
"""

from __future__ import annotations

from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any, Protocol

import bcrypt
import structlog
import yaml
from pydantic import BaseModel, ValidationError
from silvasonic.controller.worker_registry import SYSTEM_WORKERS
from silvasonic.core.database.models.profiles import MicrophoneProfile as MicProfileDB
from silvasonic.core.database.models.system import Module, SettingsSection, User
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas.cloud_sync import validate_rclone_config
from silvasonic.core.schemas.microphones import MicrophoneProfile as MicProfileSchema
from silvasonic.core.schemas.settings import (
    AuthDefaults,
    BirdnetSettings,
    RecordingSettings,
    StationSettings,
    StorageSettings,
    SyncSettings,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

log = structlog.get_logger()

#: Module implemented by the Processor's upload worker, not a Tier-2 container.
CLOUD_SYNC_MODULE = "cloud_sync"


# ---------------------------------------------------------------------------
# Paths & Deep Update
# ---------------------------------------------------------------------------


def _find_service_root(start: Path = Path(__file__).resolve()) -> Path:
    """Walk up until pyproject.toml is found."""
    for parent in start.parents:
        if (parent / "pyproject.toml").exists():
            return parent
    return start.parent


@cache
def _get_config_dir() -> Path:
    """Resolve config directory (handles Docker /app/config and local dev)."""
    if Path("/app/config").is_dir():
        return Path("/app/config")

    start = Path(__file__).resolve()
    for parent in start.parents:
        if (parent / "config" / "defaults.yml").exists():
            return parent / "config"

    return start.parent / "config"  # Fallback


@cache
def _get_defaults_yml() -> Path:
    return _get_config_dir() / "defaults.yml"


@cache
def _get_profiles_dir() -> Path:
    return _get_config_dir() / "profiles"


def _deep_update(base: dict[str, Any], override: dict[str, Any]) -> None:
    """Recursively merge override dictionary into base."""
    for k, v in override.items():
        if isinstance(v, dict) and k in base and isinstance(base[k], dict):
            _deep_update(base[k], v)
        else:
            base[k] = v


def _load_defaults(path: Path) -> dict[str, Any] | None:
    """Load and validate defaults.yml. Returns parsed dict or None."""
    if not path.exists():
        log.warning("seeder.no_defaults_file", path=str(path))
        return None
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        log.error("seeder.invalid_yaml", path=str(path))
        return None
    return raw


async def _new_station_id(session: AsyncSession) -> str:
    """Return a fresh UUIDv7 (ADR-0033) for ``station.id``.

    The application generates it; SQLite has no generator (ADR-0037).  The
    session argument stays so callers need not change.
    """
    _ = session
    return str(uuid7())


def _error_fields(exc: ValidationError) -> list[str]:
    """Return the field paths a validation error names, without its inputs.

    ``str(exc)`` and the error inputs quote the validated values, which can
    be credentials, so only the locations are safe to log.
    """
    errors = exc.errors(include_url=False, include_context=False, include_input=False)
    return sorted({".".join(str(part) for part in err["loc"]) for err in errors})


# ---------------------------------------------------------------------------
# Seeder protocol (static typing only — no runtime_checkable)
# ---------------------------------------------------------------------------


class Seeder(Protocol):
    """Uniform interface for startup seeders (checked by the type checker only)."""

    name: str

    async def seed(self, session: AsyncSession) -> None:
        """Seed initial configuration state into the database."""
        ...


# ---------------------------------------------------------------------------
# Individual seeders
# ---------------------------------------------------------------------------


class ConfigSeeder:
    """Seed the ``settings`` table with factory defaults (ADR-0023).

    The ``station`` section additionally receives a UUIDv7 ``id`` from the
    database the first time it is seeded (or when an existing row lacks
    one); an existing id is never overwritten.
    """

    name = "config"

    def __init__(
        self,
        defaults_path: Path | None = None,
        defaults: dict[str, Any] | None = None,
    ) -> None:
        """Initialize with path to defaults YAML file.

        Args:
            defaults_path: Path to defaults.yml (lazy-loaded when *defaults* is ``None``).
            defaults: Pre-loaded defaults dict.  Takes precedence over *defaults_path*.
        """
        self._defaults_path = defaults_path
        self._defaults = defaults

    async def seed(self, session: AsyncSession) -> None:
        """Load ``defaults.yml`` and insert missing sections into ``settings``."""
        defaults = self._defaults
        if defaults is None:
            defaults_path = self._defaults_path or _get_defaults_yml()
            defaults = _load_defaults(defaults_path)

            if defaults is not None:
                override_path = defaults_path.with_name("defaults.override.yml")
                overrides = _load_defaults(override_path)
                if overrides is not None:
                    _deep_update(defaults, overrides)
                    log.info("seeder.config.override_applied", keys=list(overrides.keys()))

        if defaults is None:
            return

        # Only seed sections that have a Pydantic schema mapping.
        # Order matches defaults.yml: cross-cutting first, then by milestone.
        schema_map: dict[str, type[BaseModel]] = {
            "station": StationSettings,
            "recording": RecordingSettings,
            "storage": StorageSettings,
            "sync": SyncSettings,
            "birdnet": BirdnetSettings,
        }

        for section, value in defaults.items():
            if section == "auth":
                continue  # Handled by AuthSeeder

            # Validate against Pydantic schema if one exists
            schema = schema_map.get(section)
            if schema:
                try:
                    validated = schema(**value)
                    value = validated.model_dump(mode="json")
                except ValidationError as exc:
                    log.error(
                        "seeder.config.validation_failed",
                        section=section,
                        errors=exc.error_count(),
                    )
                    continue

            # INSERT ON CONFLICT DO NOTHING
            existing = await session.get(SettingsSection, section)
            if existing is None:
                if section == "station":
                    value = {**value, "id": await _new_station_id(session)}
                session.add(SettingsSection(section=section, value=value))
                log.info("seeder.config.inserted", section=section)
            elif section == "station" and not existing.value.get("id"):
                existing.value = {**existing.value, "id": await _new_station_id(session)}
                log.info("seeder.config.station_id_generated")
            else:
                log.debug("seeder.config.skipped", section=section)


class ProfileBootstrapper:
    """Seed ``microphone_profiles`` from YAML profile files (ADR-0016)."""

    name = "profiles"

    def __init__(self, profiles_dir: Path | None = None) -> None:
        """Initialize with path to profiles directory."""
        self._profiles_dir = profiles_dir

    async def seed(self, session: AsyncSession) -> None:
        """Load YAML profiles and insert missing ones into ``microphone_profiles``."""
        profiles_dir = self._profiles_dir or _get_profiles_dir()
        if not profiles_dir.is_dir():
            log.warning(
                "seeder.profiles.no_directory",
                path=str(profiles_dir),
            )
            return

        yml_files = sorted(profiles_dir.glob("*.yml"))
        if not yml_files:
            log.info("seeder.profiles.no_files")
            return

        for yml_path in yml_files:
            if yml_path.name == ".gitkeep":  # pragma: no cover — coverage artifact
                continue

            try:
                raw = yaml.safe_load(yml_path.read_text(encoding="utf-8"))
            except yaml.YAMLError:
                log.error("seeder.profiles.yaml_parse_error", file=yml_path.name)
                continue

            if not isinstance(raw, dict) or "slug" not in raw:
                log.error("seeder.profiles.missing_slug", file=yml_path.name)
                continue

            # Validate against Pydantic schema
            try:
                validated = MicProfileSchema(**raw)
            except ValidationError as exc:
                log.error(
                    "seeder.profiles.validation_failed",
                    file=yml_path.name,
                    errors=exc.error_count(),
                )
                continue

            slug = validated.slug

            # Check if already exists → skip (Controller README §Seeding)
            existing = await session.get(MicProfileDB, slug)
            if existing is not None:
                log.debug("seeder.profiles.skipped", slug=slug)
                continue

            # Build config JSONB from validated sections
            config_data: dict[str, Any] = {
                "audio": validated.audio.model_dump(),
                "processing": validated.processing.model_dump(),
                "stream": validated.stream.model_dump(),
            }

            db_profile = MicProfileDB(
                slug=slug,
                name=validated.name,
                description=validated.description,
                config=config_data,
                built_in=True,
            )
            session.add(db_profile)
            log.info("seeder.profiles.inserted", slug=slug, file=yml_path.name)


class AuthSeeder:
    """Seed default admin user with bcrypt-hashed password (ADR-0023)."""

    name = "auth"

    def __init__(
        self,
        defaults_path: Path | None = None,
        defaults: dict[str, Any] | None = None,
    ) -> None:
        """Initialize with path to defaults YAML file.

        Args:
            defaults_path: Path to defaults.yml (lazy-loaded when *defaults* is ``None``).
            defaults: Pre-loaded defaults dict.  Takes precedence over *defaults_path*.
        """
        self._defaults_path = defaults_path
        self._defaults = defaults

    async def seed(self, session: AsyncSession) -> None:
        """Create default admin user if not exists."""
        defaults = self._defaults
        if defaults is None:
            defaults_path = self._defaults_path or _get_defaults_yml()
            defaults = _load_defaults(defaults_path)
        if defaults is None:
            return

        if "auth" not in defaults:
            log.debug("seeder.auth.no_auth_section")
            return

        try:
            auth = AuthDefaults(**defaults["auth"])
        except ValidationError as exc:  # pragma: no cover — defensive
            log.error("seeder.auth.validation_failed", errors=exc.error_count())
            return

        username = auth.default_username
        password = auth.default_password

        # Check if user already exists
        result = await session.execute(select(User).where(User.username == username))
        existing = result.scalar_one_or_none()

        if existing is not None:
            log.debug("seeder.auth.skipped", username=username)
            return

        # Hash password with bcrypt
        password_hash = bcrypt.hashpw(
            password.encode("utf-8"),
            bcrypt.gensalt(),
        ).decode("utf-8")

        session.add(
            User(
                username=username,
                password_hash=password_hash,
            )
        )
        log.info("seeder.auth.created", username=username)


class CloudSyncSeeder:
    """Seed cloud sync credentials from environment variables (v0.6.0).

    Reads ``SILVASONIC_CLOUD_REMOTE_TYPE``, ``_URL``, ``_USER``, ``_PASS``
    from the environment.  If ALL four are set, encrypts user/pass via
    Fernet, UPSERTs them into the ``sync`` settings section and switches the
    ``cloud_sync`` module on.

    The four variables only describe a WebDAV remote (``url``, ``user``,
    ``pass``), so ``webdav`` is the one remote type this path accepts.  Any
    other type, or a config ``validate_rclone_config`` rejects, is logged and
    leaves both the ``sync`` section and the ``cloud_sync`` module untouched:
    an enabled upload that can never succeed would block the Janitor.

    **UPSERT semantics:** ``.env`` is infrastructure — always overwrites
    DB values.  If env vars are absent, the seeder does nothing (existing
    DB values are preserved for Web-UI configuration).
    """

    name = "cloud_sync"

    _ENV_VARS = (
        "SILVASONIC_CLOUD_REMOTE_TYPE",
        "SILVASONIC_CLOUD_REMOTE_URL",
        "SILVASONIC_CLOUD_REMOTE_USER",
        "SILVASONIC_CLOUD_REMOTE_PASS",
    )

    #: Remote types the ``.env`` variables can build a complete config for.
    _SUPPORTED_REMOTE_TYPES = ("webdav",)

    async def seed(self, session: AsyncSession) -> None:
        """Read env vars and UPSERT the sync target if all are present."""
        import os

        values = {v: os.environ.get(v, "").strip() for v in self._ENV_VARS}
        present = {k for k, v in values.items() if v}

        if not present:
            log.debug("seeder.cloud_sync.no_env_vars")
            return

        if present != set(self._ENV_VARS):
            missing = set(self._ENV_VARS) - present
            log.warning(
                "seeder.cloud_sync.partial_env_vars",
                missing=sorted(missing),
                hint="Set ALL four SILVASONIC_CLOUD_REMOTE_* variables or none.",
            )
            return

        remote_type = values["SILVASONIC_CLOUD_REMOTE_TYPE"].lower()
        if remote_type not in self._SUPPORTED_REMOTE_TYPES:
            log.error(
                "seeder.cloud_sync.unsupported_remote_type",
                remote_type=remote_type,
                supported=list(self._SUPPORTED_REMOTE_TYPES),
                hint="SILVASONIC_CLOUD_REMOTE_* configures a WebDAV remote only.",
            )
            return

        # Require encryption key
        try:
            from silvasonic.core.crypto import encrypt_value, load_encryption_key

            encryption_key = load_encryption_key()
        except RuntimeError:
            log.error(
                "seeder.cloud_sync.missing_encryption_key",
                hint=(
                    "SILVASONIC_ENCRYPTION_KEY must be set when cloud credentials "
                    "are provided. Generate with: python -m silvasonic.core.crypto generate-key"
                ),
            )
            return

        remote_url = values["SILVASONIC_CLOUD_REMOTE_URL"]
        remote_user = values["SILVASONIC_CLOUD_REMOTE_USER"]
        remote_pass = values["SILVASONIC_CLOUD_REMOTE_PASS"]

        # Build remote_config with encrypted credentials
        remote_config: dict[str, Any] = {
            "url": remote_url,
            "user": encrypt_value(remote_user, encryption_key),
            "pass": encrypt_value(remote_pass, encryption_key),
        }

        # Auto-detect Nextcloud vendor for WebDAV
        if remote_type == "webdav" and (
            "nextcloud" in remote_url.lower() or remote_url.rstrip("/").endswith("/webdav")
        ):
            remote_config["vendor"] = "nextcloud"

        # Validate the remote the way the Processor's upload worker will.
        try:
            validate_rclone_config(remote_type, remote_config)
        except ValidationError as exc:
            log.error(
                "seeder.cloud_sync.invalid_remote_config",
                remote_type=remote_type,
                fields=_error_fields(exc),
            )
            return

        # Validate the settings
        try:
            validated = SyncSettings(
                remote_type=remote_type,
                remote_config=remote_config,
            )
        except ValidationError as exc:
            log.error(
                "seeder.cloud_sync.validation_failed",
                errors=exc.error_count(),
            )
            return

        sync_value = validated.model_dump(mode="json")

        # UPSERT: .env is infrastructure, always overwrites
        existing = await session.get(SettingsSection, "sync")
        if existing is not None:
            # Merge: keep non-credential settings (poll interval, bandwidth, window),
            # overwrite remote_type and remote_config.
            merged = dict(existing.value)
            merged["remote_type"] = remote_type
            merged["remote_config"] = remote_config
            existing.value = merged
            log.info(
                "seeder.cloud_sync.upserted",
                remote_type=remote_type,
                action="updated",
            )
        else:
            session.add(SettingsSection(section="sync", value=sync_value))
            log.info(
                "seeder.cloud_sync.upserted",
                remote_type=remote_type,
                action="inserted",
            )

        # Switch the upload on: .env credentials mean the operator wants it.
        module = await session.get(Module, CLOUD_SYNC_MODULE)
        if module is None:
            session.add(Module(id=CLOUD_SYNC_MODULE, enabled=True))
        elif not module.enabled:
            module.enabled = True
            module.updated_at = datetime.now(UTC)
        log.info("seeder.cloud_sync.module_enabled")


class ModuleSeeder:
    """Seed ``modules`` with the switch of every optional feature (ADR-0029).

    One row per Tier-2 singleton worker the Controller orchestrates
    (switched on by default) and one for ``cloud_sync`` (switched off
    until a remote target is configured). Tier-1 services (processor,
    controller) are managed externally via Compose and are not modules.
    """

    name = "modules"

    async def seed(self, session: AsyncSession) -> None:
        """Insert default module rows (ON CONFLICT DO NOTHING)."""
        defaults: list[tuple[str, bool]] = [(worker.name, True) for worker in SYSTEM_WORKERS]
        defaults.append((CLOUD_SYNC_MODULE, False))

        for module_id, enabled in defaults:
            existing = await session.get(Module, module_id)
            if existing is None:
                session.add(Module(id=module_id, enabled=enabled))
                log.info("seeder.module.inserted", module=module_id, enabled=enabled)
            else:
                log.debug("seeder.module.skipped", module=module_id)


async def run_all_seeders(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[str]:
    """Run all seeders with per-seeder transaction isolation.

    Returns list of failed seeder names (empty on full success).

    Seeder order: recorder-critical first, then infrastructure, then optional.
    ConfigSeeder and ProfileBootstrapper MUST run first because
    ``ProfileMatcher`` reads ``recording.auto_enrollment`` and profiles
    during the Initial Device Scan that follows immediately after seeding.
    """
    defaults = _load_defaults(_get_defaults_yml())

    # Order: recorder-critical first, then infrastructure, then optional.
    seeders: list[Seeder] = [
        ConfigSeeder(defaults=defaults),
        ProfileBootstrapper(),
        ModuleSeeder(),
        CloudSyncSeeder(),
        AuthSeeder(defaults=defaults),
    ]

    log.info("seeder.start", count=len(seeders))
    failed: list[str] = []

    for seeder in seeders:
        async with session_factory() as session:
            try:
                await seeder.seed(session)
                await session.commit()
                log.info("seeder.completed", seeder=seeder.name)
            except Exception:
                await session.rollback()
                log.exception("seeder.failed", seeder=seeder.name)
                failed.append(seeder.name)

    if failed:
        log.warning("seeder.partial_failure", failed=failed)
    else:
        log.info("seeder.all_complete")

    return failed
