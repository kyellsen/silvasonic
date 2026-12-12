"""Native Recorder configuration file builder and atomic store (ADR-0042, ADR-0051).

The Controller's sole lever over the native Rust Recorder is the JSON file at
``<data_root>/config/recorder/<instance_id>.json`` (contract
``contracts/recorder-config``):

- Write atomically (temp file in the same directory, ``fsync`` file,
  ``os.replace``, ``fsync`` directory) when a microphone becomes desired or
  its settings change, bumping ``revision`` monotonically.
- Write nothing when the desired content is unchanged.
- Remove the file when the microphone is disabled or unplugged (after the
  disconnect grace period).
- Never start, stop, create, or remove any Recorder process, systemd unit, or
  container.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from silvasonic.controller.workspace_names import generate_workspace_name
from silvasonic.core.database.models.profiles import MicrophoneProfile as MicProfileDB
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.runtime_status import status_dir_name
from silvasonic.core.schemas.microphones import AudioConfig, ProcessingConfig, StreamConfig
from silvasonic.core.schemas.recorder import (
    INSTANCE_ID_PATTERN,
    WORKSPACE_NAME_PATTERN,
    AlsaDeviceSelector,
    DeviceSelector,
    RecorderAudioConfig,
    RecorderConfig,
    RecorderProcessingConfig,
    RecorderStreamConfig,
    UsbPortSelector,
    UsbSerialSelector,
)

log = structlog.get_logger()

_INSTANCE_ID_RE = re.compile(INSTANCE_ID_PATTERN)
_WORKSPACE_NAME_RE = re.compile(WORKSPACE_NAME_PATTERN)
_FILE_MODE = 0o644
_REVISIONS_FILE = ".revisions"


def validate_instance_id(instance_id: str) -> str:
    """Validate that *instance_id* is safe as a single filename stem and contract id."""
    if (
        not isinstance(instance_id, str)
        or not _INSTANCE_ID_RE.fullmatch(instance_id)
        or status_dir_name(instance_id) is None
    ):
        msg = f"Invalid instance_id {instance_id!r}: must match {INSTANCE_ID_PATTERN}"
        raise ValueError(msg)
    return instance_id


def _clean_str(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _build_device_selector(microphone: Microphone) -> DeviceSelector:
    """Derive the sole hardware selector from ``microphone.hardware``."""
    hw = microphone.hardware if isinstance(microphone.hardware, dict) else {}
    vendor_raw = _clean_str(hw.get("usb_vendor_id"))
    product_raw = _clean_str(hw.get("usb_product_id"))
    vendor = vendor_raw.lower() if vendor_raw is not None else None
    product = product_raw.lower() if product_raw is not None else None
    serial = _clean_str(hw.get("usb_serial"))
    bus_path = _clean_str(hw.get("usb_bus_path"))
    alsa_device = _clean_str(hw.get("alsa_device"))

    if vendor and product and serial:
        return UsbSerialSelector(
            kind="usb_serial",
            usb_vendor_id=vendor,
            usb_product_id=product,
            usb_serial=serial,
        )
    if vendor and product and bus_path:
        return UsbPortSelector(
            kind="usb_port",
            usb_vendor_id=vendor,
            usb_product_id=product,
            usb_bus_path=bus_path,
        )
    if alsa_device:
        return AlsaDeviceSelector(
            kind="alsa",
            alsa_device=alsa_device,
        )
    msg = (
        f"Microphone {microphone.hardware_id!r} has neither USB identity "
        f"(vendor/product + serial or bus_path) nor alsa_device"
    )
    raise ValueError(msg)


def build_recorder_config(
    microphone: Microphone,
    profile: MicProfileDB,
    *,
    revision: int = 1,
) -> RecorderConfig:
    """Build a contract-valid ``RecorderConfig`` from DB microphone and profile rows.

    ``instance_id`` is ``microphone.hardware_id`` (the same stable device id
    computed by ``DeviceInfo.stable_device_id`` and ``silvasonic-recorder
    udev-identify``).  ``workspace_name`` preserves ``microphone.workspace_name``
    once claimed.
    """
    instance_id = validate_instance_id(microphone.hardware_id)
    workspace_name = generate_workspace_name(profile.slug, microphone)

    raw_cfg = profile.config
    if not isinstance(raw_cfg, dict) or "audio" not in raw_cfg:
        msg = f"Profile {profile.slug!r} config is missing required 'audio' section"
        raise ValueError(msg)

    audio_cfg = AudioConfig.model_validate(raw_cfg["audio"])
    proc_cfg = ProcessingConfig.model_validate(raw_cfg.get("processing") or {})
    stream_cfg = StreamConfig.model_validate(raw_cfg.get("stream") or {})

    if not stream_cfg.raw_enabled:
        msg = f"Profile {profile.slug!r} has raw_enabled=False, which recorder-config forbids"
        raise ValueError(msg)

    selector = _build_device_selector(microphone)

    return RecorderConfig(
        contract_version=1,
        revision=revision,
        instance_id=instance_id,
        profile_slug=profile.slug,
        workspace_name=workspace_name,
        device=selector,
        audio=RecorderAudioConfig(
            sample_rate_hz=audio_cfg.sample_rate_hz,
            channels=audio_cfg.effective_capture_channels,
            sample_format=audio_cfg.sample_format,
        ),
        processing=RecorderProcessingConfig(gain_db=proc_cfg.gain_db),
        stream=RecorderStreamConfig(
            raw_enabled=True,
            processed_enabled=stream_cfg.processed_enabled,
            segment_duration_s=stream_cfg.segment_duration_s,
        ),
        output_format=stream_cfg.format,
    )


def _content_key(config: RecorderConfig) -> dict[str, Any]:
    """Return the comparable config payload excluding ``revision``."""
    return config.model_dump(mode="json", exclude={"revision"})


def _fsync_dir(directory: Path) -> None:
    """Flush directory entry metadata (rename/unlink) to stable storage."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(directory, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class ConfigSyncResult:
    """Outcome of one ``RecorderConfigStore.sync()`` pass."""

    written: frozenset[str]
    removed: frozenset[str]
    unchanged: frozenset[str]
    failed: frozenset[str] = frozenset()


class RecorderConfigStore:
    """Atomic, directory-confined store for ``<data_root>/config/recorder/<id>.json``."""

    def __init__(self, config_dir: Path, *, recorder_dir: Path | None = None) -> None:
        """Store configuration files directly inside *config_dir*.

        When *recorder_dir* is given (native mode, ``silvasonic.core.paths.recorder_dir()``),
        ``<recorder_dir>/<workspace_name>`` is ensured before writing a config file.
        """
        self._config_dir = config_dir
        self._recorder_dir = recorder_dir
        self._last_revisions: dict[str, int] = self._load_revisions()

    def _load_revisions(self) -> dict[str, int]:
        """Read persisted per-instance revision counters from ``.revisions``."""
        rev_path = self._config_dir / _REVISIONS_FILE
        if not rev_path.is_file() or rev_path.is_symlink():
            return {}
        try:
            raw = json.loads(rev_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("recorder_config.revisions_unreadable", path=str(rev_path), error=str(exc))
            return {}
        if not isinstance(raw, dict):
            return {}
        revisions: dict[str, int] = {}
        for key, value in raw.items():
            if (
                isinstance(key, str)
                and isinstance(value, int)
                and not isinstance(value, bool)
                and value >= 1
            ):
                revisions[key] = value
        return revisions

    def _save_revisions(self) -> None:
        """Persist per-instance revision counters atomically (best-effort)."""
        if not self._last_revisions or not self._config_dir.is_dir():
            return
        rev_path = self._config_dir / _REVISIONS_FILE
        payload = (json.dumps(self._last_revisions, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self._config_dir,
                prefix=".revisions.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                tmp.write(payload)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.chmod(tmp_path, _FILE_MODE)
            os.replace(tmp_path, rev_path)
            tmp_path = None
            _fsync_dir(self._config_dir)
        except OSError as exc:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
            log.warning(
                "recorder_config.revisions_save_failed",
                path=str(rev_path),
                error=str(exc),
            )

    @property
    def config_dir(self) -> Path:
        """Directory holding ``<instance_id>.json`` files."""
        return self._config_dir

    def config_path(self, instance_id: str) -> Path:
        """Return the confined path ``<config_dir>/<instance_id>.json``."""
        safe_id = validate_instance_id(instance_id)
        root = self._config_dir.resolve()
        candidate = self._config_dir / f"{safe_id}.json"
        if candidate.resolve().parent != root:
            msg = f"Invalid instance_id {instance_id!r}: resolved path escapes {root}"
            raise ValueError(msg)
        return candidate

    def _read_existing(self, path: Path) -> RecorderConfig | None:
        """Parse an existing config file if present and valid; ``None`` otherwise."""
        if not path.is_file() or path.is_symlink():
            return None
        try:
            raw = path.read_text(encoding="utf-8")
            return RecorderConfig.model_validate_json(raw)
        except Exception as exc:
            log.warning("recorder_config.existing_unreadable", path=str(path), error=str(exc))
            return None

    def _ensure_workspace_dir(self, workspace_name: str) -> None:
        """Ensure ``<recorder_dir>/<workspace_name>`` exists inside ``recorder_dir``."""
        if self._recorder_dir is None:
            return
        if not _WORKSPACE_NAME_RE.fullmatch(workspace_name):
            msg = f"Invalid workspace_name {workspace_name!r}: must match {WORKSPACE_NAME_PATTERN}"
            raise ValueError(msg)
        self._recorder_dir.mkdir(parents=True, exist_ok=True)
        root = self._recorder_dir.resolve()
        target = self._recorder_dir / workspace_name
        if target.is_symlink():
            msg = f"Invalid workspace directory {workspace_name!r}: symlinks are refused"
            raise ValueError(msg)
        if target.resolve().parent != root:
            msg = f"Invalid workspace directory {workspace_name!r}: resolved path escapes {root}"
            raise ValueError(msg)
        if target.exists() and not target.is_dir():
            msg = f"Workspace path {target} exists and is not a directory"
            raise OSError(msg)
        target.mkdir(parents=False, exist_ok=True)

    def write_if_changed(self, config: RecorderConfig) -> bool:
        """Atomically write *config* if absent or its content differs from disk.

        Returns ``True`` when a new file (with bumped ``revision``) was written,
        ``False`` when the on-disk file already matches *config* excluding
        ``revision`` (no file write, no ``os.replace``).
        """
        target = self.config_path(config.instance_id)
        existing = self._read_existing(target)
        if existing is not None:
            self._last_revisions[config.instance_id] = max(
                self._last_revisions.get(config.instance_id, 0),
                existing.revision,
            )
            if _content_key(existing) == _content_key(config):
                return False

        prev_rev = self._last_revisions.get(config.instance_id, 0)
        next_rev = max(config.revision, prev_rev + 1) if prev_rev > 0 else config.revision
        to_write = config.model_copy(update={"revision": next_rev})

        self._ensure_workspace_dir(to_write.workspace_name)
        self._config_dir.mkdir(parents=True, exist_ok=True)
        payload = (
            json.dumps(to_write.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")

        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self._config_dir,
                prefix=f".{config.instance_id}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                tmp.write(payload)
                tmp.flush()
                os.fsync(tmp.fileno())

            os.chmod(tmp_path, _FILE_MODE)
            os.replace(tmp_path, target)
            tmp_path = None
            _fsync_dir(self._config_dir)
        except Exception:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
            raise

        self._last_revisions[config.instance_id] = next_rev
        self._save_revisions()
        log.info(
            "recorder_config.written",
            instance_id=config.instance_id,
            revision=next_rev,
            profile_slug=config.profile_slug,
            workspace_name=config.workspace_name,
        )
        return True

    def remove(self, instance_id: str) -> bool:
        """Remove ``<instance_id>.json`` if present and ``fsync`` the directory."""
        target = self.config_path(instance_id)
        if not target.exists() and not target.is_symlink():
            return False

        existing = self._read_existing(target)
        if existing is not None:
            self._last_revisions[instance_id] = max(
                self._last_revisions.get(instance_id, 0),
                existing.revision,
            )

        target.unlink()
        _fsync_dir(self._config_dir)
        self._save_revisions()
        log.info("recorder_config.removed", instance_id=instance_id)
        return True

    def sync(
        self,
        desired: Iterable[RecorderConfig],
        *,
        preserve_ids: frozenset[str] = frozenset(),
        remove_orphans: bool = True,
        overwrite_existing: bool = True,
    ) -> ConfigSyncResult:
        """Reconcile the directory so it holds exactly *desired* (plus *preserve_ids*).

        When *desired* is empty and ``config_dir`` does not exist yet, nothing is
        created on disk.  When *remove_orphans* is ``False`` (e.g. hardware scan
        failed), existing files are never removed.  When *overwrite_existing* is
        ``False`` (or an ID is in *preserve_ids*), existing files on disk are
        never overwritten even if the desired config differs (K-01).
        Per-microphone I/O failures are isolated so other microphones are still
        written or removed.
        """
        desired_list = list(desired)
        if not desired_list and not self._config_dir.is_dir():
            return ConfigSyncResult(
                written=frozenset(),
                removed=frozenset(),
                unchanged=frozenset(),
                failed=frozenset(),
            )

        written: set[str] = set()
        unchanged: set[str] = set()
        failed: set[str] = set()
        desired_ids: set[str] = set()

        for cfg in desired_list:
            desired_ids.add(cfg.instance_id)
            try:
                if (not overwrite_existing or cfg.instance_id in preserve_ids) and self.config_path(
                    cfg.instance_id
                ).exists():
                    unchanged.add(cfg.instance_id)
                    continue
                if self.write_if_changed(cfg):
                    written.add(cfg.instance_id)
                else:
                    unchanged.add(cfg.instance_id)
            except (OSError, ValueError) as exc:
                failed.add(cfg.instance_id)
                log.warning(
                    "recorder_config.write_failed",
                    instance_id=cfg.instance_id,
                    error=str(exc),
                )

        removed: set[str] = set()
        if self._config_dir.is_dir():
            try:
                entries = sorted(self._config_dir.iterdir())
            except OSError as exc:
                log.warning(
                    "recorder_config.list_failed",
                    config_dir=str(self._config_dir),
                    error=str(exc),
                )
                entries = []

            stale_removed = False
            for entry in entries:
                if entry.name.startswith("."):
                    if entry.name.endswith(".tmp"):
                        try:
                            if stat.S_ISREG(entry.lstat().st_mode):
                                entry.unlink()
                                stale_removed = True
                                log.warning("recorder_config.stale_tmp_removed", name=entry.name)
                        except OSError as exc:
                            log.warning(
                                "recorder_config.stale_tmp_remove_failed",
                                name=entry.name,
                                error=str(exc),
                            )
                    continue

                if not remove_orphans or entry.suffix != ".json":
                    continue
                inst_id = entry.stem
                if inst_id in desired_ids or inst_id in preserve_ids:
                    continue
                if not _INSTANCE_ID_RE.fullmatch(inst_id) or status_dir_name(inst_id) is None:
                    log.warning("recorder_config.ignoring_unexpected_file", name=entry.name)
                    continue
                try:
                    if self.remove(inst_id):
                        removed.add(inst_id)
                except (OSError, ValueError) as exc:
                    failed.add(inst_id)
                    log.warning(
                        "recorder_config.remove_failed",
                        instance_id=inst_id,
                        error=str(exc),
                    )

            if stale_removed:
                with contextlib.suppress(OSError):
                    _fsync_dir(self._config_dir)

        return ConfigSyncResult(
            written=frozenset(written),
            removed=frozenset(removed),
            unchanged=frozenset(unchanged),
            failed=frozenset(failed),
        )
