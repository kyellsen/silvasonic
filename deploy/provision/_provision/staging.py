"""In-memory ``0700`` staged tree and ownership manifest for one station (ADR-0057 §2.5, §2.8).

Builds every item of ADR-0057 §2.5 whose maker is ``writer`` inside a ``0700``
directory on an in-memory filesystem (``tmpfs``/``ramfs``, defaulting to
``/dev/shm``), imports ``silvasonic_layout``, ``silvasonic_slot``, and
``deploy/native/install.py`` (abp4) without copying their code, records every
directory and file's numeric owner, group, and mode in a pure-data manifest,
and removes the staged tree on every exit path (normal exit, exception,
``atexit``, and ``SIGTERM``/``SIGINT``/``SIGHUP``).
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import stat
import tempfile
import threading
import time
import uuid
from collections.abc import Generator, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import FrameType, ModuleType
from typing import Any, Literal

from _provision import (
    DEFAULT_PERSISTENCE_TSV,
    ensure_repo_import_paths,
    load_abp4_install_module,
)
from _provision.batch import BatchSpec, StationSpec
from _provision.bundle_cache import PreparedBundle
from _provision.ledger import generate_uuid7, utc_now_iso
from _provision.secrets import (
    GatewayLoginSecret,
    SecretRedactor,
    WifiSecret,
    run_clean_subprocess,
)

ensure_repo_import_paths()

from silvasonic_layout import persistence  # noqa: E402
from silvasonic_slot import autoboot, provisioned, state  # noqa: E402

#: Default in-memory directory for staging station secrets and trees.
DEFAULT_STAGING_BASE: Path = Path("/dev/shm")

#: Filesystem types accepted as in-memory storage (never disk-backed).
_IN_MEMORY_FS_TYPES: frozenset[str] = frozenset({"tmpfs", "ramfs"})

#: SSH host key algorithms generated per device (matching ``50-silvasonic.conf``).
SSH_HOST_KEY_ALGORITHMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ed25519", ()),
    ("ecdsa", ("-b", "256")),
    ("rsa", ("-b", "3072")),
)

#: Signals trapped to guarantee staged secret removal on abrupt termination (F7).
_CLEANUP_SIGNALS: tuple[signal.Signals, ...] = (
    signal.SIGTERM,
    signal.SIGINT,
    signal.SIGHUP,
    signal.SIGQUIT,
    signal.SIGUSR1,
    signal.SIGALRM,
)

_STAGING_DIR_PID_RE: re.Pattern[str] = re.compile(r"^silvasonic-(?:provision|bootloader)-(\d+)-")
_OCTAL_ESCAPE_RE: re.Pattern[str] = re.compile(r"\\([0-7]{3})")
_SSH_FP_RE: re.Pattern[str] = re.compile(r"\b(SHA256:[A-Za-z0-9+/=]+)\b")

#: Re-entrant: the signal handler runs in the main thread, which may hold it.
_ACTIVE_LOCK = threading.RLock()
_ACTIVE_STAGING_DIRS: set[Path] = set()
_PREV_SIGNAL_HANDLERS: dict[signal.Signals, Any] = {}
_ATEXIT_REGISTERED = False


class StagingError(RuntimeError):
    """Raised when staging preconditions, in-memory verification, or file generation fails."""


@dataclass(frozen=True)
class DataManifestEntry:
    """Numeric ownership and mode of one directory or file under ``data/``."""

    rel_path: str
    kind: Literal["dir", "file"]
    owner: str
    group: str
    uid: int
    gid: int
    mode: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary (zero secret content)."""
        return {
            "rel_path": self.rel_path,
            "kind": self.kind,
            "owner": self.owner,
            "group": self.group,
            "uid": self.uid,
            "gid": self.gid,
            "mode": f"{self.mode:04o}",
        }


@dataclass(frozen=True)
class DataManifest:
    """Complete pure-data ownership and mode manifest for ``data/``."""

    entries: tuple[DataManifestEntry, ...]

    def by_path(self) -> dict[str, DataManifestEntry]:
        """Return entries indexed by relative POSIX path (``""`` is ``data/`` root)."""
        return {entry.rel_path: entry for entry in self.entries}

    def to_dict(self) -> dict[str, Any]:
        """Serialize the full manifest for ND3's privileged writer child."""
        return {
            "schema_version": 1,
            "entries": [entry.to_dict() for entry in self.entries],
        }


@dataclass(frozen=True)
class StagedModelFile:
    """Verified on-disk cached model file to be written directly by ``writer_child`` (M1)."""

    rel_path: str
    src_path: Path
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class StagedStation:
    """Active in-memory staged tree and metadata for one station."""

    root_dir: Path
    bootsel_dir: Path
    data_dir: Path
    station_id: str
    machine_id: str
    ssh_host_key_fingerprints: Mapping[str, str]
    manifest: DataManifest
    ssh_host_public_keys: Mapping[str, str] = field(default_factory=dict)
    model_files: tuple[StagedModelFile, ...] = ()


@dataclass(frozen=True)
class StagedFleetCredentials:
    """Active in-memory ``0700`` staged ``fleet.env`` and ``fleet-token`` for ``enrol`` (R8)."""

    root_dir: Path
    fleet_env_path: Path
    fleet_token_path: Path


def _unescape_mountinfo_path(raw: str) -> str:
    return _OCTAL_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 8)), raw)


def is_in_memory_path(path: Path) -> bool:
    """Return True iff *path* resides on a ``tmpfs`` or ``ramfs`` mount."""
    resolved = path.resolve()
    target_str = str(resolved)
    mountinfo = Path("/proc/self/mountinfo")
    if not mountinfo.is_file():
        return False

    best_len = -1
    best_fstype = ""
    for line in mountinfo.read_text(encoding="utf-8", errors="replace").splitlines():
        if " - " not in line:
            continue
        left, right = line.split(" - ", 1)
        left_fields = left.split()
        right_fields = right.split()
        if len(left_fields) < 5 or not right_fields:
            continue
        mount_point = _unescape_mountinfo_path(left_fields[4])
        fs_type = right_fields[0]
        if mount_point == "/":
            matches = target_str.startswith("/")
        else:
            matches = target_str == mount_point or target_str.startswith(mount_point + "/")
        if matches and len(mount_point) >= best_len:
            best_len = len(mount_point)
            best_fstype = fs_type
    return best_fstype in _IN_MEMORY_FS_TYPES


def _force_rmtree(target: Path) -> None:
    """Remove *target* recursively even if staged files inside are read-only (e.g. 0444)."""
    if not target.exists() and not target.is_symlink():
        return

    def _handle_error(_func: Any, path_str: str, _exc: Any) -> None:
        with contextlib.suppress(OSError):
            p = Path(path_str)
            os.chmod(p.parent, 0o700)
            if p.exists() and not p.is_symlink():
                os.chmod(p, 0o700 if p.is_dir() else 0o600)

    for _ in range(2):
        with contextlib.suppress(OSError):
            shutil.rmtree(target, onexc=_handle_error)
        if not target.exists():
            return
    shutil.rmtree(target, ignore_errors=True)


def _cleanup_all_active() -> None:
    with _ACTIVE_LOCK:
        targets = list(_ACTIVE_STAGING_DIRS)
        _ACTIVE_STAGING_DIRS.clear()
    for target in targets:
        _force_rmtree(target)


def _signal_cleanup_handler(signum: int, frame: FrameType | None) -> None:
    if signum == signal.SIGINT:
        # Let Python unwind via KeyboardInterrupt so callers' pre-write refusal cleanup
        # (token revocation, ledger refused mark) runs and the staging context manager
        # removes its directory in finally (F4). Restore previous handler first so a
        # second Ctrl-C during cleanup terminates promptly (atexit still sweeps dirs).
        prev = _PREV_SIGNAL_HANDLERS.get(signal.SIGINT, signal.default_int_handler)
        with contextlib.suppress(OSError, ValueError):
            signal.signal(signal.SIGINT, prev if callable(prev) else signal.SIG_DFL)
        if callable(prev):
            prev(signum, frame)
        raise KeyboardInterrupt
    _cleanup_all_active()
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)


def _register_active_dir(path: Path) -> None:
    global _ATEXIT_REGISTERED
    with _ACTIVE_LOCK:
        was_empty = len(_ACTIVE_STAGING_DIRS) == 0
        _ACTIVE_STAGING_DIRS.add(path)
        if not _ATEXIT_REGISTERED:
            atexit.register(_cleanup_all_active)
            _ATEXIT_REGISTERED = True
        if was_empty and threading.current_thread() is threading.main_thread():
            for sig in _CLEANUP_SIGNALS:
                _PREV_SIGNAL_HANDLERS[sig] = signal.getsignal(sig)
                signal.signal(sig, _signal_cleanup_handler)


def _unregister_and_remove_dir(path: Path) -> None:
    try:
        _force_rmtree(path)
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_STAGING_DIRS.discard(path)
            if (
                not _ACTIVE_STAGING_DIRS
                and _PREV_SIGNAL_HANDLERS
                and threading.current_thread() is threading.main_thread()
            ):
                for sig, prev in list(_PREV_SIGNAL_HANDLERS.items()):
                    with contextlib.suppress(OSError, ValueError):
                        signal.signal(sig, prev)
                _PREV_SIGNAL_HANDLERS.clear()


def sweep_stale_staging_dirs(staging_base: Path = DEFAULT_STAGING_BASE) -> list[Path]:
    """Remove leftover ``silvasonic-provision-<pid>-*`` dirs owned by us whose PID is dead (F7)."""
    removed: list[Path] = []
    if not staging_base.is_dir() or not is_in_memory_path(staging_base):
        return removed
    my_uid = os.geteuid()
    my_pid = os.getpid()
    try:
        entries = list(staging_base.iterdir())
    except OSError:
        return removed
    for entry in entries:
        match = _STAGING_DIR_PID_RE.match(entry.name)
        if match is None:
            continue
        pid = int(match.group(1))
        if pid <= 0 or pid == my_pid:
            continue
        try:
            st = os.lstat(entry)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != my_uid:
            continue
        try:
            os.kill(pid, 0)
            continue
        except ProcessLookupError:
            pass
        except PermissionError:
            continue
        _force_rmtree(entry)
        if not entry.exists():
            removed.append(entry)
    return removed


def verify_staged_identity_dir(
    staging_root: Path,
    data_dir: Path,
    identity_dir: Path,
) -> None:
    """Enforce chief_1 L2: staged tree exists, is ours, and is ``0700`` before abp4 runs.

    ``abp4``'s identity writers silently create a missing ``--identity-dir`` and
    all its ancestors. Calling this check before every identity writer ensures
    we refuse any missing, symlinked, foreign-owned, or loosely-moded directory.
    """
    my_uid = os.geteuid()
    for label, path, require_0700 in (
        ("staging root", staging_root, True),
        ("staged data dir", data_dir, True),
        ("staged identity dir", identity_dir, False),
    ):
        try:
            st = os.lstat(path)
        except FileNotFoundError as exc:
            raise StagingError(f"{label} does not exist before identity write: {path}") from exc
        except OSError as exc:
            raise StagingError(f"cannot stat {label} {path}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise StagingError(f"refusing symlink {label}: {path}")
        if not stat.S_ISDIR(st.st_mode):
            raise StagingError(f"{label} is not a directory: {path}")
        if st.st_uid != my_uid:
            raise StagingError(
                f"{label} {path} is owned by uid {st.st_uid}, expected current uid {my_uid}"
            )
        mode = stat.S_IMODE(st.st_mode)
        if require_0700 and mode != 0o700:
            raise StagingError(
                f"{label} {path} must have mode 0700 before writing secrets, got {mode:04o}"
            )
    if data_dir.parent != staging_root or identity_dir.parent != data_dir:
        raise StagingError("staged identity directory is not directly inside staged data tree")


def _write_staged_file(path: Path, data: bytes, *, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
    finally:
        os.close(fd)


def _format_yaml_float(value: float) -> str:
    """Format a finite float without scientific notation for YAML 1.1 safety (F12)."""
    if value == 0.0:
        return "0.0"
    rendered = f"{value:.12f}".rstrip("0")
    if rendered.endswith("."):
        rendered += "0"
    return rendered


def build_hardware_expected_dict(station: StationSpec) -> dict[str, Any]:
    """Build the ``hardware_expected`` object written into ``update/provisioned.json`` (R4)."""
    return {
        "ram_gib_min": station.hardware.ram_gib_min,
        "fan": station.hardware.fan,
        "medium": station.hardware.medium,
        "network": list(station.hardware.network),
        "power": station.hardware.power,
        "microphone_profile": station.microphone_profile,
    }


def _render_station_seed_yml(station: StationSpec) -> bytes:
    """Render ``identity/station-seed.yml`` without ``language`` (ADR-0057 §2.3, §2.5)."""

    def _yaml_scalar(value: str | float | None) -> str:
        if value is None:
            return "null"
        if isinstance(value, str):
            # Escape U+2028/U+2029 so YAML 1.1 parsers (PyYAML) never fold them as line breaks (L8).
            return (
                json.dumps(value, ensure_ascii=False)
                .replace("\u2028", "\\u2028")
                .replace("\u2029", "\\u2029")
            )
        return _format_yaml_float(value)

    lines = [
        "# Generated by silvasonic provision (ADR-0057 §2.5)",
        "schema_version: 1",
        "station:",
        f"  name: {_yaml_scalar(station.name)}",
        f"  latitude: {_yaml_scalar(station.latitude)}",
        f"  longitude: {_yaml_scalar(station.longitude)}",
        f"  timezone: {_yaml_scalar(station.timezone)}",
        f"microphone_profile: {_yaml_scalar(station.microphone_profile)}",
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _render_update_env(batch_spec: BatchSpec, station: StationSpec) -> bytes:
    """Render ``identity/update.env`` (ADR-0057 §2.8, up2 R11)."""
    mode = station.update_mode or batch_spec.update_mode
    window = station.update_window or batch_spec.update_window
    tz = station.timezone or "UTC"
    lines = [
        f"SILVASONIC_UPDATE_URL={batch_spec.update_url}",
        f"SILVASONIC_UPDATE_CHANNEL={batch_spec.update_channel}",
        f"SILVASONIC_UPDATE_GROUP={batch_spec.group}",
        f"SILVASONIC_UPDATE_MODE={mode}",
        f"SILVASONIC_UPDATE_WINDOW={window}",
        f"SILVASONIC_UPDATE_TIMEZONE={tz}",
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _escape_glib_keyfile_string(value: str) -> str:
    """Escape a string value per GLib ``GKeyFile`` rules used by NetworkManager (F3)."""
    out: list[str] = []
    leading = True
    for ch in value:
        if leading and ch == " ":
            out.append(r"\s")
            continue
        leading = False
        if ch == "\\":
            out.append(r"\\")
        elif ch == "\n":
            out.append(r"\n")
        elif ch == "\r":
            out.append(r"\r")
        elif ch == "\t":
            out.append(r"\t")
        else:
            out.append(ch)
    return "".join(out)


def _encode_nm_wifi_ssid(ssid: str) -> str:
    r"""Encode ``[wifi] ssid`` unambiguously as a UTF-8 byte list for libnm (R0/L3).

    NetworkManager's keyfile parser interprets some strings (digits/semicolons/spaces
    or backslash-semicolon sequences) differently from GLib keyfile strings. Always
    emitting the decimal UTF-8 byte list closes the entire ambiguity class.
    """
    return ";".join(str(b) for b in ssid.encode("utf-8")) + ";"


def _render_nm_wifi_profile(wifi: WifiSecret) -> bytes:
    """Render one NetworkManager ``.nmconnection`` profile with a fresh random UUID."""
    conn_uuid = str(uuid.uuid4())
    lines = [
        "[connection]",
        "id=silvasonic-wifi",
        f"uuid={conn_uuid}",
        "type=wifi",
        "autoconnect=true",
        "",
        "[wifi]",
        "mode=infrastructure",
        f"ssid={_encode_nm_wifi_ssid(wifi.ssid)}",
        "",
        "[wifi-security]",
        f"key-mgmt={wifi.key_mgmt}",
        f"psk={_escape_glib_keyfile_string(wifi.psk)}",
        "",
        "[ipv4]",
        "method=auto",
        "",
        "[ipv6]",
        "method=auto",
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _generate_ssh_host_keys(
    ssh_dir: Path,
    *,
    redactor: SecretRedactor,
) -> tuple[dict[str, str], dict[str, str]]:
    """Generate ed25519, ecdsa, and rsa host key pairs, fingerprints, and public key lines."""
    ssh_keygen = shutil.which("ssh-keygen")
    if ssh_keygen is None:
        raise StagingError("ssh-keygen is required to generate SSH host keys")
    fingerprints: dict[str, str] = {}
    public_keys: dict[str, str] = {}
    for algo, extra_args in SSH_HOST_KEY_ALGORITHMS:
        priv_path = ssh_dir / f"ssh_host_{algo}_key"
        pub_path = ssh_dir / f"ssh_host_{algo}_key.pub"
        gen = run_clean_subprocess(
            [ssh_keygen, "-q", "-t", algo, *extra_args, "-N", "", "-C", "", "-f", str(priv_path)],
            redactor=redactor,
        )
        if gen.returncode != 0 or not priv_path.is_file() or not pub_path.is_file():
            err = redactor.redact(gen.stderr.decode("utf-8", errors="replace").strip())
            raise StagingError(f"ssh-keygen failed for {algo}: {err}")
        os.chmod(priv_path, 0o600)
        os.chmod(pub_path, 0o644)
        # Register private key text so it can never leak into any diagnostic or ledger.
        redactor.register(priv_path.read_text(encoding="utf-8", errors="replace"))
        pub_parts = pub_path.read_text(encoding="utf-8").strip().split()
        if len(pub_parts) < 2:
            raise StagingError(f"cannot parse public key line for {algo} host key")
        public_keys[algo] = f"{pub_parts[0]} {pub_parts[1]}"

        fp_proc = run_clean_subprocess(
            [ssh_keygen, "-lf", str(pub_path), "-E", "sha256"],
            redactor=redactor,
        )
        if fp_proc.returncode != 0:
            err = redactor.redact(fp_proc.stderr.decode("utf-8", errors="replace").strip())
            raise StagingError(f"ssh-keygen -lf failed for {algo}: {err}")
        match = _SSH_FP_RE.search(fp_proc.stdout.decode("utf-8", errors="replace"))
        if match is None:
            raise StagingError(f"cannot parse SHA256 fingerprint for {algo} host key")
        fingerprints[algo] = match.group(1)
    return fingerprints, public_keys


def _stage_verified_models(
    data_dir: Path,
    prepared: PreparedBundle,
    *,
    accounts: persistence.AccountMap,
    entries: dict[str, DataManifestEntry],
    copy_into_data_dir: bool = True,
) -> tuple[StagedModelFile, ...]:
    """Create ``silvasonic/models/`` dirs and either stage or reference cached models (M1)."""
    silv_uid = accounts.resolve_uid("silvasonic", context="silvasonic/models")
    silv_gid = accounts.resolve_gid("silvasonic", context="silvasonic/models")

    models_rel = "silvasonic/models"
    (data_dir / models_rel).mkdir(parents=True, exist_ok=True)
    entries[models_rel] = DataManifestEntry(
        rel_path=models_rel,
        kind="dir",
        owner="silvasonic",
        group="silvasonic",
        uid=silv_uid,
        gid=silv_gid,
        mode=0o755,
    )

    chunk_bytes = 1024 * 1024  # Bounded 1 MiB streaming copy buffer (mass1 R8).
    staged_models: list[StagedModelFile] = []
    for asset in prepared.release_models:
        src = prepared.models_dir / asset.path
        if not src.is_file() or src.is_symlink():
            raise StagingError(f"verified model file missing from cache: {asset.path}")

        rel_file = f"{models_rel}/{asset.path}"
        parts = PurePosixPath(rel_file).parts
        cur = ""
        for part in parts[:-1]:
            cur = f"{cur}/{part}" if cur else part
            if cur not in entries:
                (data_dir / cur).mkdir(parents=True, exist_ok=True)
                entries[cur] = DataManifestEntry(
                    rel_path=cur,
                    kind="dir",
                    owner="silvasonic",
                    group="silvasonic",
                    uid=silv_uid,
                    gid=silv_gid,
                    mode=0o755,
                )

        if copy_into_data_dir:
            dst_path = data_dir / rel_file
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            total_len = 0
            dst_fd = os.open(
                dst_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o644,
            )
            try:
                os.fchmod(dst_fd, 0o644)
                with src.open("rb") as src_fh:
                    while True:
                        chunk = src_fh.read(chunk_bytes)
                        if not chunk:
                            break
                        digest.update(chunk)
                        total_len += len(chunk)
                        view = memoryview(chunk)
                        written = 0
                        while written < len(view):
                            written += os.write(dst_fd, view[written:])
                os.fsync(dst_fd)
            finally:
                os.close(dst_fd)
            if asset.size_bytes is not None and total_len != asset.size_bytes:
                raise StagingError(
                    f"cached model {asset.path} size mismatch: {total_len} != {asset.size_bytes}"
                )
            if digest.hexdigest() != asset.sha256:
                raise StagingError(f"cached model {asset.path} SHA-256 mismatch")
        else:
            # M1: leave zero model bytes in /dev/shm; writer_child verifies SHA-256 & writes
            # directly from the on-disk cache into ext4 via debugfs -w.
            total_len = src.stat().st_size
            if asset.size_bytes is not None and total_len != asset.size_bytes:
                raise StagingError(
                    f"cached model {asset.path} size mismatch: {total_len} != {asset.size_bytes}"
                )

        staged_models.append(
            StagedModelFile(
                rel_path=rel_file,
                src_path=src.resolve(),
                sha256=asset.sha256,
                size_bytes=total_len,
            )
        )
        entries[rel_file] = DataManifestEntry(
            rel_path=rel_file,
            kind="file",
            owner="silvasonic",
            group="silvasonic",
            uid=silv_uid,
            gid=silv_gid,
            mode=0o644,
        )
    return tuple(staged_models)


def _stage_gateway_env(
    install_mod: ModuleType,
    *,
    staging_root: Path,
    data_dir: Path,
    identity_dir: Path,
    gateway_login: GatewayLoginSecret,
    redactor: SecretRedactor,
) -> None:
    """Write ``identity/gateway.env`` through imported ``abp4`` helpers."""
    verify_staged_identity_dir(staging_root, data_dir, identity_dir)
    if gateway_login.password is not None:
        redactor.register(gateway_login.password)
        install_mod.set_gateway_login(
            identity_dir,
            password=gateway_login.password,
            user=gateway_login.user,
            address=None,
            dry_run=False,
            allow_unprivileged=True,
        )
        return

    if gateway_login.password_hash is None:
        raise StagingError("gateway_login requires either password_hash or password")
    redactor.register(gateway_login.password_hash)
    validated_user: str = install_mod._validate_gateway_user(gateway_login.user)
    cleaned_hash = gateway_login.password_hash.strip()
    if install_mod._BCRYPT_HASH_RE.fullmatch(cleaned_hash) is None:
        raise StagingError("gateway_login password_hash is not a valid bcrypt hash")
    payload = (
        f"SILVASONIC_GATEWAY_USER={validated_user}\n"
        f"SILVASONIC_GATEWAY_PASSWORD_HASH={cleaned_hash}\n"
    ).encode()
    install_mod._atomic_write_identity_bytes(
        identity_dir / "gateway.env",
        payload,
        mode=0o600,
        uid=0,
        gid=0,
    )


@contextlib.contextmanager
def stage_station(
    batch_spec: BatchSpec,
    station: StationSpec,
    *,
    prepared: PreparedBundle,
    gateway_login: GatewayLoginSecret,
    wifi: WifiSecret | None = None,
    fleet_token: str | None = None,
    fleet_report_interval_s: float | None = None,
    existing_station_id: str | None = None,
    include_provisioned_mark: bool = True,
    copy_models_into_data_dir: bool = True,
    staging_base: Path = DEFAULT_STAGING_BASE,
    persistence_tsv: Path = DEFAULT_PERSISTENCE_TSV,
    redactor: SecretRedactor | None = None,
) -> Generator[StagedStation]:
    """Stage one complete station tree in ``0700`` RAM storage and clean up on every exit."""
    active_redactor = redactor if redactor is not None else SecretRedactor()
    active_redactor.register_many(
        [
            gateway_login.password_hash,
            gateway_login.password,
            wifi.psk if wifi is not None else None,
            fleet_token,
        ]
    )

    if station.wifi is not None and wifi is None:
        raise StagingError(
            f"station {station.name!r} sets wifi={station.wifi!r} but no WifiSecret was provided"
        )
    if not staging_base.is_dir():
        raise StagingError(f"staging base directory does not exist: {staging_base}")
    if not is_in_memory_path(staging_base):
        raise StagingError(
            f"refusing to stage secrets on non-in-memory path {staging_base} "
            "(expected tmpfs/ramfs such as /dev/shm)"
        )

    sweep_stale_staging_dirs(staging_base)
    staging_root = Path(
        tempfile.mkdtemp(prefix=f"silvasonic-provision-{os.getpid()}-", dir=str(staging_base))
    )
    _register_active_dir(staging_root)
    try:
        os.chmod(staging_root, 0o700)
        bootsel_dir = staging_root / "bootsel"
        data_dir = staging_root / "data"
        os.mkdir(bootsel_dir, 0o700)
        os.mkdir(data_dir, 0o700)
        os.chmod(bootsel_dir, 0o700)
        os.chmod(data_dir, 0o700)

        # 1. bootsel/autoboot.txt (imported from silvasonic_slot.autoboot)
        _write_staged_file(bootsel_dir / "autoboot.txt", autoboot.AUTOBOOT_CONTENT_A, mode=0o644)

        # 2. Base directory tree from silvasonic_layout + deploy/image/persistence.tsv
        accounts = prepared.accounts
        root_uid = accounts.resolve_uid("root", context="staging")
        root_gid = accounts.resolve_gid("root", context="staging")
        silv_gid = accounts.resolve_gid("silvasonic", context="staging")
        ts_uid = accounts.resolve_uid("systemd-timesync", context="staging")
        ts_gid = accounts.resolve_gid("systemd-timesync", context="staging")

        rows = persistence.load_persistence_table(persistence_tsv)
        tree_manifest = persistence.stage_data_tree(rows, accounts, target_dir=data_dir)
        # Keep staged data_dir 0700 in RAM while recording final 0755 in the manifest.
        os.chmod(data_dir, 0o700)

        entries: dict[str, DataManifestEntry] = {
            spec.rel_path: DataManifestEntry(
                rel_path=spec.rel_path,
                kind="dir",
                owner=spec.owner,
                group=spec.group,
                uid=spec.uid,
                gid=spec.gid,
                mode=spec.mode,
            )
            for spec in tree_manifest.directories
        }

        def _reg_file(rel: str, *, owner: str, group: str, uid: int, gid: int, mode: int) -> None:
            entries[rel] = DataManifestEntry(
                rel_path=rel,
                kind="file",
                owner=owner,
                group=group,
                uid=uid,
                gid=gid,
                mode=mode,
            )

        def _reg_dir(rel: str, *, owner: str, group: str, uid: int, gid: int, mode: int) -> None:
            entries[rel] = DataManifestEntry(
                rel_path=rel,
                kind="dir",
                owner=owner,
                group=group,
                uid=uid,
                gid=gid,
                mode=mode,
            )

        # 3. update/state.json and update/provisioned.json (imported from silvasonic_slot)
        now_iso = utc_now_iso()
        bm = prepared.bundle_manifest
        slot_state = state.SlotState(
            confirmed_slot="a",
            slots={
                "a": state.SlotRecord(
                    slot="a",
                    status="confirmed",
                    kind="image",
                    confirmed_once=True,
                    release=bm.release,
                    platform=bm.platform,
                    schema_head=bm.schema_head,
                    built_at=bm.built_at,
                    boot_size_bytes=bm.boot_size_bytes,
                    boot_sha256=bm.boot_sha256,
                    root_size_bytes=bm.root_size_bytes,
                    root_sha256=bm.root_sha256,
                    bundle_name=bm.bundle_name,
                    bundle_sha256=bm.bundle_sha256,
                ),
                "b": state.SlotRecord(
                    slot="b",
                    status="written",
                    kind="image",
                    confirmed_once=False,
                    release=bm.release,
                    platform=bm.platform,
                    schema_head=bm.schema_head,
                    built_at=bm.built_at,
                    boot_size_bytes=bm.boot_size_bytes,
                    boot_sha256=bm.boot_sha256,
                    root_size_bytes=bm.root_size_bytes,
                    root_sha256=bm.root_sha256,
                    bundle_name=bm.bundle_name,
                    bundle_sha256=bm.bundle_sha256,
                ),
            },
            last_updated_at=now_iso,
        )
        state.write_state_durable(data_dir / "update" / "state.json", slot_state)
        _reg_file(
            "update/state.json",
            owner="root",
            group="root",
            uid=root_uid,
            gid=root_gid,
            mode=0o600,
        )

        if include_provisioned_mark:
            mark = provisioned.ProvisionedMark(
                microphones_expected=station.microphones_expected,
                hardware_expected=build_hardware_expected_dict(station),
                state="pending",
                provisioned_at=now_iso,
                updated_at=now_iso,
            )
            provisioned.write_provisioned_mark_durable(
                data_dir / "update" / "provisioned.json", mark
            )
            _reg_file(
                "update/provisioned.json",
                owner="root",
                group="root",
                uid=root_uid,
                gid=root_gid,
                mode=0o600,
            )

        # 4. silvasonic/models/ with verified models from cache (or references when M1 off-RAM)
        staged_models = _stage_verified_models(
            data_dir,
            prepared,
            accounts=accounts,
            entries=entries,
            copy_into_data_dir=copy_models_into_data_dir,
        )

        # 5. identity/* via imported abp4 commands (with chief_1 L1 & L2 guards)
        install_mod = load_abp4_install_module()
        identity_dir = data_dir / "identity"
        target_station_id = (
            existing_station_id if existing_station_id is not None else generate_uuid7()
        )

        verify_staged_identity_dir(staging_root, data_dir, identity_dir)
        id_result: dict[str, Any] = install_mod.init_identity(
            identity_dir,
            station_id=target_station_id,
            db_path=None,
            db_owner=None,
            use_runuser=False,
            dry_run=False,
            allow_unprivileged=True,
        )
        station_id = str(id_result["station_id"])
        enc_key_path = identity_dir / "credentials" / "encryption-key"
        active_redactor.register(enc_key_path.read_text(encoding="ascii").strip())
        _reg_dir(
            "identity/credentials",
            owner="root",
            group="root",
            uid=root_uid,
            gid=root_gid,
            mode=0o700,
        )
        _reg_file(
            "identity/station-id",
            owner="root",
            group="root",
            uid=root_uid,
            gid=root_gid,
            mode=0o644,
        )
        _reg_file(
            "identity/credentials/encryption-key",
            owner="root",
            group="root",
            uid=root_uid,
            gid=root_gid,
            mode=0o600,
        )

        # identity/station-seed.yml
        _write_staged_file(
            identity_dir / "station-seed.yml",
            _render_station_seed_yml(station),
            mode=0o644,
        )
        _reg_file(
            "identity/station-seed.yml",
            owner="root",
            group="root",
            uid=root_uid,
            gid=root_gid,
            mode=0o644,
        )

        # identity/gateway.env
        _stage_gateway_env(
            install_mod,
            staging_root=staging_root,
            data_dir=data_dir,
            identity_dir=identity_dir,
            gateway_login=gateway_login,
            redactor=active_redactor,
        )
        _reg_file(
            "identity/gateway.env",
            owner="root",
            group="root",
            uid=root_uid,
            gid=root_gid,
            mode=0o600,
        )

        # identity/fleet.env + identity/credentials/fleet-token (only when both URL and token exist)
        if batch_spec.fleet_url is not None and fleet_token is not None:
            verify_staged_identity_dir(staging_root, data_dir, identity_dir)
            # chief_1 L1 guard: pass EVERY value explicitly on every call to set_fleet.
            install_mod.set_fleet(
                identity_dir,
                url=batch_spec.fleet_url,
                token=fleet_token,
                report_interval_s=fleet_report_interval_s,
                allow_http=False,
                disable=False,
                station_gid=silv_gid,
                dry_run=False,
                allow_unprivileged=True,
            )
            _reg_file(
                "identity/fleet.env",
                owner="root",
                group="silvasonic",
                uid=root_uid,
                gid=silv_gid,
                mode=0o640,
            )
            _reg_file(
                "identity/credentials/fleet-token",
                owner="root",
                group="root",
                uid=root_uid,
                gid=root_gid,
                mode=0o600,
            )

        # identity/update.env (ADR-0057 §2.8, up2 R11)
        _write_staged_file(
            identity_dir / "update.env",
            _render_update_env(batch_spec, station),
            mode=0o644,
        )
        _reg_file(
            "identity/update.env",
            owner="root",
            group="root",
            uid=root_uid,
            gid=root_gid,
            mode=0o644,
        )

        # identity/network-helper.enabled (optional, via abp4 set_network_helper)
        if station.network_helper:
            verify_staged_identity_dir(staging_root, data_dir, identity_dir)
            install_mod.set_network_helper(
                identity_dir,
                enabled=True,
                dry_run=False,
                allow_unprivileged=True,
            )
            _reg_file(
                "identity/network-helper.enabled",
                owner="root",
                group="root",
                uid=root_uid,
                gid=root_gid,
                mode=0o644,
            )

        # identity/station.env (optional, only if batch sets operator keys)
        if station.station_env:
            st_env_payload = ("\n".join(f"{k}={v}" for k, v in station.station_env) + "\n").encode(
                "utf-8"
            )
            _write_staged_file(identity_dir / "station.env", st_env_payload, mode=0o640)
            _reg_file(
                "identity/station.env",
                owner="root",
                group="silvasonic",
                uid=root_uid,
                gid=silv_gid,
                mode=0o640,
            )

        # 6. host/machine-id (32 random lowercase hex digits, 0444 root:root)
        machine_id = secrets.token_hex(16)
        _write_staged_file(
            data_dir / "host" / "machine-id",
            f"{machine_id}\n".encode("ascii"),
            mode=0o444,
        )
        _reg_file(
            "host/machine-id",
            owner="root",
            group="root",
            uid=root_uid,
            gid=root_gid,
            mode=0o444,
        )

        # 7. host/ssh: three host key pairs
        ssh_dir = data_dir / "host" / "ssh"
        fingerprints, public_keys = _generate_ssh_host_keys(ssh_dir, redactor=active_redactor)
        for algo, _ in SSH_HOST_KEY_ALGORITHMS:
            _reg_file(
                f"host/ssh/ssh_host_{algo}_key",
                owner="root",
                group="root",
                uid=root_uid,
                gid=root_gid,
                mode=0o600,
            )
            _reg_file(
                f"host/ssh/ssh_host_{algo}_key.pub",
                owner="root",
                group="root",
                uid=root_uid,
                gid=root_gid,
                mode=0o644,
            )

        # 8. host/ssh/authorized_keys/station (empty file means no login)
        key_lines: list[str] = []
        for pub_file in station.ssh_keys:
            for line in pub_file.read_text(encoding="utf-8").splitlines():
                cleaned = line.strip()
                if cleaned and not cleaned.startswith("#"):
                    key_lines.append(cleaned)
        ak_bytes = ("\n".join(key_lines) + "\n").encode("utf-8") if key_lines else b""
        _write_staged_file(
            data_dir / "host" / "ssh" / "authorized_keys" / "station",
            ak_bytes,
            mode=0o644,
        )
        _reg_file(
            "host/ssh/authorized_keys/station",
            owner="root",
            group="root",
            uid=root_uid,
            gid=root_gid,
            mode=0o644,
        )

        # 9. host/hostname
        _write_staged_file(
            data_dir / "host" / "hostname",
            f"{station.host}\n".encode(),
            mode=0o644,
        )
        _reg_file(
            "host/hostname",
            owner="root",
            group="root",
            uid=root_uid,
            gid=root_gid,
            mode=0o644,
        )

        # 10. host/NetworkManager/system-connections (if wifi set) and host/wifi-country
        if wifi is not None:
            nm_rel = "host/NetworkManager/system-connections/silvasonic-wifi.nmconnection"
            _write_staged_file(data_dir / nm_rel, _render_nm_wifi_profile(wifi), mode=0o600)
            _reg_file(
                nm_rel,
                owner="root",
                group="root",
                uid=root_uid,
                gid=root_gid,
                mode=0o600,
            )
        if station.wifi_country is not None:
            _write_staged_file(
                data_dir / "host" / "wifi-country",
                f"{station.wifi_country}\n".encode("ascii"),
                mode=0o644,
            )
            _reg_file(
                "host/wifi-country",
                owner="root",
                group="root",
                uid=root_uid,
                gid=root_gid,
                mode=0o644,
            )

        # 11. host/timesync/clock stamped with bench's time (ADR-0057 §2.5, N-6)
        clock_path = data_dir / "host" / "timesync" / "clock"
        _write_staged_file(clock_path, b"", mode=0o644)
        now_s = time.time()
        os.utime(clock_path, (now_s, now_s))
        _reg_file(
            "host/timesync/clock",
            owner="systemd-timesync",
            group="systemd-timesync",
            uid=ts_uid,
            gid=ts_gid,
            mode=0o644,
        )

        # Verify 1-to-1 bijection between staged files/dirs under data/ (plus on-disk
        # model_files written directly into ext4 by writer_child under M1) and manifest entries.
        deferred_model_rels = (
            {m.rel_path for m in staged_models} if not copy_models_into_data_dir else set()
        )
        disk_rels: set[str] = {""}
        for p in data_dir.rglob("*"):
            disk_rels.add(p.relative_to(data_dir).as_posix())
        if (disk_rels | deferred_model_rels) != set(entries) or (disk_rels & deferred_model_rels):
            extra_disk = sorted(disk_rels - set(entries))
            extra_manifest = sorted(set(entries) - (disk_rels | deferred_model_rels))
            overlap = sorted(disk_rels & deferred_model_rels)
            raise StagingError(
                f"staged data tree / manifest mismatch: disk_only={extra_disk}, "
                f"manifest_only={extra_manifest}, deferred_overlap={overlap}"
            )

        ordered_entries = tuple(
            entries[k]
            for k in sorted(entries, key=lambda p: (0 if not p else len(PurePosixPath(p).parts), p))
        )

        yield StagedStation(
            root_dir=staging_root,
            bootsel_dir=bootsel_dir,
            data_dir=data_dir,
            station_id=station_id,
            machine_id=machine_id,
            ssh_host_key_fingerprints=fingerprints,
            manifest=DataManifest(entries=ordered_entries),
            ssh_host_public_keys=public_keys,
            model_files=staged_models if not copy_models_into_data_dir else (),
        )
    finally:
        _unregister_and_remove_dir(staging_root)


@contextlib.contextmanager
def private_staging_dir(
    *,
    prefix: str = "silvasonic-provision-",
    staging_base: Path = DEFAULT_STAGING_BASE,
) -> Generator[Path]:
    """Create a ``0700`` in-memory staging directory cleaned up on exit or signal."""
    if not staging_base.is_dir():
        raise StagingError(f"staging base directory does not exist: {staging_base}")
    if not is_in_memory_path(staging_base):
        raise StagingError(
            f"refusing to create staging directory on non-in-memory path {staging_base} "
            "(expected tmpfs/ramfs such as /dev/shm)"
        )

    sweep_stale_staging_dirs(staging_base)
    staging_root = Path(tempfile.mkdtemp(prefix=f"{prefix}{os.getpid()}-", dir=str(staging_base)))
    _register_active_dir(staging_root)
    try:
        os.chmod(staging_root, 0o700)
        yield staging_root
    finally:
        _unregister_and_remove_dir(staging_root)


@contextlib.contextmanager
def stage_fleet_credentials(
    *,
    fleet_url: str,
    fleet_token: str,
    silvasonic_gid: int,
    staging_base: Path = DEFAULT_STAGING_BASE,
    redactor: SecretRedactor | None = None,
) -> Generator[StagedFleetCredentials]:
    """Stage ``identity/fleet.env`` and ``identity/credentials/fleet-token`` in ``0700`` RAM."""
    active_redactor = redactor if redactor is not None else SecretRedactor()
    active_redactor.register(fleet_token)

    if not staging_base.is_dir():
        raise StagingError(f"staging base directory does not exist: {staging_base}")
    if not is_in_memory_path(staging_base):
        raise StagingError(
            f"refusing to stage secrets on non-in-memory path {staging_base} "
            "(expected tmpfs/ramfs such as /dev/shm)"
        )

    sweep_stale_staging_dirs(staging_base)
    staging_root = Path(
        tempfile.mkdtemp(prefix=f"silvasonic-provision-{os.getpid()}-", dir=str(staging_base))
    )
    _register_active_dir(staging_root)
    try:
        os.chmod(staging_root, 0o700)
        data_dir = staging_root / "data"
        identity_dir = data_dir / "identity"
        creds_dir = identity_dir / "credentials"
        os.mkdir(data_dir, 0o700)
        os.chmod(data_dir, 0o700)
        os.mkdir(identity_dir, 0o700)
        os.mkdir(creds_dir, 0o700)

        install_mod = load_abp4_install_module()
        verify_staged_identity_dir(staging_root, data_dir, identity_dir)
        install_mod.set_fleet(
            identity_dir,
            url=fleet_url,
            token=fleet_token,
            report_interval_s=None,
            allow_http=False,
            disable=False,
            station_gid=silvasonic_gid,
            dry_run=False,
            allow_unprivileged=True,
        )
        yield StagedFleetCredentials(
            root_dir=staging_root,
            fleet_env_path=identity_dir / "fleet.env",
            fleet_token_path=creds_dir / "fleet-token",
        )
    finally:
        _unregister_and_remove_dir(staging_root)
