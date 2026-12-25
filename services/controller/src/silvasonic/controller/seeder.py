"""Startup seeders for Controller — idempotent DB bootstrapping (ADR-0023).

Seeder execution order (recorder-critical first):
    ConfigSeeder → ProfileBootstrapper → ModuleSeeder → CloudSyncSeeder → ArchiveBudgetSeeder

Each seeder runs in its own transaction (per-seeder commit/rollback).
All use INSERT ON CONFLICT DO NOTHING — existing user values are never overwritten.
"""

from __future__ import annotations

import contextlib
import copy
import errno
import os
import stat
import uuid
from datetime import UTC, date, datetime
from functools import cache
from pathlib import Path
from typing import Any, Protocol

import structlog
import yaml
from pydantic import ValidationError
from silvasonic.core.database.models.profiles import MicrophoneProfile as MicProfileDB
from silvasonic.core.database.models.system import Module, SettingsSection
from silvasonic.core.ids import uuid7
from silvasonic.core.paths import CONFIG_DIR_ENV
from silvasonic.core.schemas.cloud_sync import validate_rclone_config
from silvasonic.core.schemas.microphones import MicrophoneProfile as MicProfileSchema
from silvasonic.core.schemas.settings import (
    SETTINGS_SECTIONS,
    ArchiveSettings,
    StationSettings,
    SyncSettings,
)
from silvasonic.core.schemas.station_seed import STATION_SEED_MAX_BYTES, StationSeed
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

log = structlog.get_logger()

#: Environment variable overriding the path to the station identifier file.
STATION_ID_PATH_ENV = "SILVASONIC_STATION_ID_PATH"

#: Default path holding the persistent station identifier (ADR-0056 §2.2, §2.6).
DEFAULT_STATION_ID_PATH = Path("/etc/silvasonic/station-id")

#: Environment variable overriding the path to the initial station seed file.
STATION_SEED_PATH_ENV = "SILVASONIC_STATION_SEED_PATH"

#: Default path holding the provisioned station metadata seed (ADR-0057 §2.5).
DEFAULT_STATION_SEED_PATH = Path("/etc/silvasonic/station-seed.yml")

#: Station fields copied from ``station-seed.yml`` when inserting a missing section.
_STATION_SEED_FIELDS: tuple[str, ...] = ("name", "latitude", "longitude", "timezone")

#: Module implemented by the Processor's upload worker, not a standalone worker unit.
CLOUD_SYNC_MODULE = "cloud_sync"

#: Default enabled state of optional analysis worker modules seeded into ``modules``.
#: ``birdnet`` starts enabled; ``bats`` starts disabled (for 384 kHz stations only).
DEFAULT_WORKER_MODULES: tuple[tuple[str, bool], ...] = (
    ("birdnet", True),
    ("bats", False),
)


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
def _resolve_default_config_dir() -> Path:
    """Resolve fallback config directory (Docker ``/app/config`` or repo walk-up)."""
    if Path("/app/config").is_dir():
        return Path("/app/config")

    start = Path(__file__).resolve()
    for parent in start.parents:
        if (parent / "config" / "defaults.yml").exists():
            return parent / "config"

    return start.parent / "config"  # Fallback


def _get_config_dir() -> Path:
    """Resolve config dir: ``SILVASONIC_CONFIG_DIR`` > ``/app/config`` > repo walk-up (E-2)."""
    env_dir = os.environ.get(CONFIG_DIR_ENV, "").strip()
    if env_dir:
        return Path(env_dir)
    return _resolve_default_config_dir()


def _get_defaults_yml() -> Path:
    return _get_config_dir() / "defaults.yml"


def _get_profiles_dir() -> Path:
    return _get_config_dir() / "profiles"


def _get_station_id_path() -> Path:
    """Resolve station-id path: ``SILVASONIC_STATION_ID_PATH`` > ``/etc/silvasonic/station-id``."""
    env_path = os.environ.get(STATION_ID_PATH_ENV, "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_STATION_ID_PATH


def _get_station_seed_path() -> Path:
    """Resolve seed path from ``SILVASONIC_STATION_SEED_PATH`` or default path."""
    env_path = os.environ.get(STATION_SEED_PATH_ENV, "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_STATION_SEED_PATH


def _read_station_seed_file(path: Path) -> StationSeed | None:
    """Read and validate ``station-seed.yml`` safely, returning ``None`` on absence or fault.

    Missing files log at debug only.  Symlinks, non-regular files, files larger
    than :data:`STATION_SEED_MAX_BYTES`, unreadable or non-YAML content, and
    validation failures log a single warning naming the reason/fields (never the
    values) so a bad seed never stops the Controller or half-applies settings.
    """
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
    fd: int | None = None
    try:
        fd = os.open(path, flags)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            log.warning(
                "seeder.config.invalid_station_seed",
                path=str(path),
                reason="not_regular_file",
            )
            return None
        if info.st_size > STATION_SEED_MAX_BYTES:
            log.warning(
                "seeder.config.invalid_station_seed",
                path=str(path),
                reason="too_large",
            )
            return None
        chunks: list[bytes] = []
        remaining = STATION_SEED_MAX_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except FileNotFoundError:
        log.debug("seeder.config.no_station_seed_file", path=str(path))
        return None
    except OSError as exc:
        reason = "symlink" if exc.errno == errno.ELOOP else "unreadable"
        log.warning("seeder.config.invalid_station_seed", path=str(path), reason=reason)
        return None
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)

    raw_bytes = b"".join(chunks)
    if len(raw_bytes) > STATION_SEED_MAX_BYTES:
        log.warning("seeder.config.invalid_station_seed", path=str(path), reason="too_large")
        return None

    try:
        parsed = yaml.safe_load(raw_bytes.decode("utf-8"))
    except Exception:
        # PyYAML constructors can raise ValueError (bad dates/times/tags/int digits),
        # KeyError (bad !!bool tag), or RecursionError on deep nesting in addition to
        # YAMLError; none of them may abort seeding or quote raw values in logs.
        log.warning("seeder.config.invalid_station_seed", path=str(path), reason="invalid_yaml")
        return None

    if not isinstance(parsed, dict):
        log.warning("seeder.config.invalid_station_seed", path=str(path), reason="invalid_yaml")
        return None

    try:
        return StationSeed.model_validate(parsed)
    except ValidationError as exc:
        log.warning(
            "seeder.config.invalid_station_seed",
            path=str(path),
            reason="validation_failed",
            fields=_error_fields(exc),
        )
        return None


def _read_station_id_file(path: Path) -> str | None:
    """Read and validate a UUID from *path*, returning ``None`` when absent or invalid."""
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        log.warning("seeder.config.invalid_station_id_file", path=str(path))
        return None
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            log.warning("seeder.config.invalid_station_id_file", path=str(path))
            return None
        return str(uuid.UUID(raw))
    except OSError, UnicodeDecodeError, ValueError:
        log.warning("seeder.config.invalid_station_id_file", path=str(path))
        return None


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


def _load_defaults_override(path: Path) -> dict[str, Any] | None:
    """Load optional ``defaults.override.yml`` without warning when absent or empty.

    An absent or commented-only file returns ``None`` silently.  Unreadable,
    malformed, non-mapping, or empty-section overrides log a single warning
    and return ``None`` so plain ``defaults.yml`` applies without aborting.
    """
    if not path.exists():
        return None
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        log.warning("seeder.config.invalid_override", path=str(path))
        return None
    if raw is None:
        return None
    if not isinstance(raw, dict) or any(not isinstance(v, dict) for v in raw.values()):
        log.warning("seeder.config.invalid_override", path=str(path))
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
        station_id_path: Path | None = None,
        station_seed_path: Path | None = None,
    ) -> None:
        """Initialize with path to defaults YAML file.

        Args:
            defaults_path: Path to defaults.yml (lazy-loaded when *defaults* is ``None``).
            defaults: Pre-loaded defaults dict.  Takes precedence over *defaults_path*.
            station_id_path: Optional override path for the ``station-id`` identity file.
            station_seed_path: Optional override path for the ``station-seed.yml`` file.
        """
        self._defaults_path = defaults_path
        self._defaults = defaults
        self._station_id_path = station_id_path
        self._station_seed_path = station_seed_path

    async def seed(self, session: AsyncSession) -> None:
        """Load ``defaults.yml`` and insert missing sections into ``settings``."""
        defaults = self._defaults
        shipped: dict[str, Any] = {}
        if defaults is None:
            defaults_path = self._defaults_path or _get_defaults_yml()
            defaults = _load_defaults(defaults_path)

            if defaults is not None:
                override_path = defaults_path.with_name("defaults.override.yml")
                overrides = _load_defaults_override(override_path)
                if overrides is not None:
                    shipped = copy.deepcopy(defaults)
                    _deep_update(defaults, overrides)
                    log.info("seeder.config.override_applied", keys=list(overrides.keys()))

        if defaults is None:
            return

        for section, value in defaults.items():
            if section == "auth":
                log.warning("seeder.config.retired_section_ignored", section=section)
                continue

            # Validate against the section's Pydantic schema if one exists
            schema = SETTINGS_SECTIONS.get(section)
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
                    # A refused override costs the override, not the section.
                    if section not in shipped or shipped[section] == value:
                        continue
                    try:
                        value = schema(**shipped[section]).model_dump(mode="json")
                    except ValidationError:
                        continue

            # INSERT ON CONFLICT DO NOTHING
            existing = await session.get(SettingsSection, section)
            if existing is None:
                if section == "station":
                    seed_path = self._station_seed_path or _get_station_seed_path()
                    seed = _read_station_seed_file(seed_path)
                    if seed is not None:
                        seed_updates = {
                            field: getattr(seed.station, field)
                            for field in _STATION_SEED_FIELDS
                            if field in seed.station.model_fields_set
                        }
                        try:
                            validated_seed = StationSettings(**{**value, **seed_updates})
                            value = validated_seed.model_dump(mode="json")
                        except ValidationError as exc:
                            log.warning(
                                "seeder.config.invalid_station_seed",
                                path=str(seed_path),
                                reason="validation_failed",
                                fields=_error_fields(exc),
                            )
                    file_id = _read_station_id_file(self._station_id_path or _get_station_id_path())
                    station_id = file_id if file_id is not None else await _new_station_id(session)
                    value = {**value, "id": station_id}
                session.add(SettingsSection(section=section, value=value))
                log.info("seeder.config.inserted", section=section)
            elif section == "station" and not existing.value.get("id"):
                file_id = _read_station_id_file(self._station_id_path or _get_station_id_path())
                station_id = file_id if file_id is not None else await _new_station_id(session)
                existing.value = {**existing.value, "id": station_id}
                log.info(
                    "seeder.config.station_id_loaded"
                    if file_id is not None
                    else "seeder.config.station_id_generated"
                )
            else:
                log.debug("seeder.config.skipped", section=section)


def profile_config(profile: MicProfileSchema) -> dict[str, Any]:
    """The ``config`` column of a ``microphone_profiles`` row: the profile's sections.

    The other fields are columns of their own.  The Station API puts both
    back together and validates the result (``api.routes.microphone_profiles``);
    a row built otherwise is logged there as unreadable.
    """
    return {
        "audio": profile.audio.model_dump(),
        "processing": profile.processing.model_dump(),
        "stream": profile.stream.model_dump(),
    }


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

            db_profile = MicProfileDB(
                slug=slug,
                name=validated.name,
                description=validated.description,
                config=profile_config(validated),
                built_in=True,
            )
            session.add(db_profile)
            log.info("seeder.profiles.inserted", slug=slug, file=yml_path.name)


def _sftp_address(url: str) -> dict[str, str] | None:
    """``host`` and, if given, ``port`` of an ``sftp://host[:port]`` URL; ``None`` if invalid."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() != "sftp" or not parts.hostname:
        return None
    address = {"host": parts.hostname}
    if port is not None:
        address["port"] = str(port)
    return address


class CloudSyncSeeder:
    """Seed cloud sync credentials from environment variables (v0.6.0).

    Reads ``SILVASONIC_CLOUD_REMOTE_TYPE``, ``_URL``, ``_USER``, ``_PASS``
    from the environment.  If ALL four are set, encrypts user/pass via
    Fernet, UPSERTs them into the ``sync`` settings section and switches the
    ``cloud_sync`` module on.

    The four variables describe a remote with an address, a user and a
    password, which fits two types:

    * ``webdav``: ``_URL`` is the WebDAV URL.
    * ``sftp``: ``_URL`` is ``sftp://host`` or ``sftp://host:port``, the NAS
      target of ADR-0040 §2.7.  The remote gets ``shell_type = none``: a NAS
      user without shell access cannot run ``md5sum``, and rclone would
      otherwise probe for it.

    Any other type, an SFTP URL without a host, or a config
    ``validate_rclone_config`` rejects, is logged and leaves both the
    ``sync`` section and the ``cloud_sync`` module untouched: an enabled
    upload that can never succeed would block the Janitor.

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
    _SUPPORTED_REMOTE_TYPES = ("webdav", "sftp")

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
                hint="SILVASONIC_CLOUD_REMOTE_* configures a WebDAV or SFTP remote only.",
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
            "user": encrypt_value(remote_user, encryption_key),
            "pass": encrypt_value(remote_pass, encryption_key),
        }
        if remote_type == "sftp":
            address = _sftp_address(remote_url)
            if address is None:
                log.error(
                    "seeder.cloud_sync.invalid_sftp_url",
                    hint="SILVASONIC_CLOUD_REMOTE_URL must be sftp://host or sftp://host:port.",
                )
                return
            remote_config.update(address)
            remote_config["shell_type"] = "none"
        else:
            remote_config["url"] = remote_url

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


class ArchiveBudgetSeeder:
    """Seed the archive budget (ADR-0040 §2.4) from environment variables.

    Reads ``SILVASONIC_ARCHIVE_BUDGET_BYTES`` (an integer), ``_START`` and
    ``_END`` (ISO dates, both inclusive).  If ALL three are set and valid,
    they replace ``budget_bytes``, ``budget_start`` and ``budget_end`` in the
    ``archive`` object of the ``sync`` section; every other setting stays.

    The budget is no secret: the variables may come from the provisioning
    inventory.  Same rule as the Cloud-Sync target: while the variables are
    present they win at every start; absent, the seeder does nothing, so a
    budget set another way (the Station API, later) is kept.  Partial or
    invalid values are logged and change nothing.
    """

    name = "archive_budget"

    _BYTES = "SILVASONIC_ARCHIVE_BUDGET_BYTES"
    _START = "SILVASONIC_ARCHIVE_BUDGET_START"
    _END = "SILVASONIC_ARCHIVE_BUDGET_END"
    _ENV_VARS = (_BYTES, _START, _END)

    async def seed(self, session: AsyncSession) -> None:
        """Read env vars and write the budget if all three are present and valid."""
        import os

        values = {v: os.environ.get(v, "").strip() for v in self._ENV_VARS}
        present = {k for k, v in values.items() if v}
        if not present:
            log.debug("seeder.archive_budget.no_env_vars")
            return
        if present != set(self._ENV_VARS):
            log.warning(
                "seeder.archive_budget.partial_env_vars",
                missing=sorted(set(self._ENV_VARS) - present),
                hint="Set ALL three SILVASONIC_ARCHIVE_BUDGET_* variables or none.",
            )
            return

        try:
            budget = {
                "budget_bytes": int(values[self._BYTES]),
                "budget_start": date.fromisoformat(values[self._START]),
                "budget_end": date.fromisoformat(values[self._END]),
            }
        except ValueError:
            log.error(
                "seeder.archive_budget.invalid_value",
                hint="_BYTES is an integer, _START and _END are dates (YYYY-MM-DD).",
            )
            return

        existing = await session.get(SettingsSection, "sync")
        value = (
            dict(existing.value) if existing is not None else SyncSettings().model_dump(mode="json")
        )
        try:
            archive = ArchiveSettings.model_validate({**(value.get("archive") or {}), **budget})
        except ValidationError as exc:
            log.error("seeder.archive_budget.validation_failed", fields=_error_fields(exc))
            return

        value["archive"] = archive.model_dump(mode="json")
        if existing is not None:
            existing.value = value
        else:
            session.add(SettingsSection(section="sync", value=value))
        log.info(
            "seeder.archive_budget.upserted",
            budget_bytes=archive.budget_bytes,
            budget_start=str(archive.budget_start),
            budget_end=str(archive.budget_end),
        )


class ModuleSeeder:
    """Seed ``modules`` with the switch of every optional feature (ADR-0029, ADR-0042).

    One row per optional analysis worker unit the Controller activates via
    marker files (``birdnet`` on, ``bats`` off) and one for ``cloud_sync``
    (switched off until a remote target is configured). Always-on native
    services (processor, controller, api) are not modules.
    """

    name = "modules"

    async def seed(self, session: AsyncSession) -> None:
        """Insert default module rows (ON CONFLICT DO NOTHING)."""
        defaults: list[tuple[str, bool]] = [
            *DEFAULT_WORKER_MODULES,
            (CLOUD_SYNC_MODULE, False),
        ]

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
    # Order: recorder-critical first, then infrastructure, then optional.
    seeders: list[Seeder] = [
        ConfigSeeder(),
        ProfileBootstrapper(),
        ModuleSeeder(),
        CloudSyncSeeder(),
        ArchiveBudgetSeeder(),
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
