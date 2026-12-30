"""Step 7: Stage slot B image, ``host/`` from ``persistence.tsv``, models, state, and R4 checks.

Implements ADR-0044 §5.6 row 7 and brief requirements R3, R4, R13, R14, and R17:
- Runs while the station records (never stops Recorders or ``silvasonic.target``).
- Verifies bundle CMS signature and image digests via ``silvasonic_slot.bundle``.
- Streams ``boot.img.zst`` and ``root.img.zst`` into slot B at workers' I/O weight
  (``IOWeight=50`` via ``silvasonic_slot``), syncs, and reads back SHA-256.
- Seeds ``machine-id`` into ``data/host/machine-id`` and ``<root-b>/etc/machine-id``.
- Creates relative symlinks ``silvasonic -> var/lib/silvasonic`` and
  ``identity -> etc/silvasonic`` on ``data`` (A-32).
- Populates ``host/`` strictly by dispatching every row of ``deploy/image/persistence.tsv``
  with numeric UID/GID resolved from the IMAGE's ``/etc/passwd`` and ``/etc/group``;
  any unknown row is an error, never silently skipped.
- Migrates today's login account (``silvasonic``, R14) keys to
  ``host/ssh/authorized_keys/station``, creates ``host/home/station`` owned by the
  image's ``station`` UID/GID (1000:1000), copies nothing else from the old home,
  lists old-home files by name and size only, and lists unreferenced files under
  ``/etc/silvasonic`` by name only (never content).
- Writes ``update/state.json`` via ``silvasonic_slot.state.write_state_durable`` with
  the full ``SlotRecord`` fields (R13) so ``silvasonic-slot activate`` and ``rollback``
  accept it directly.
- Proves pre-activation readiness (R4) before any slot B activation.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from _convert import gpt, memroot, slot_bridge
from _convert.common import (
    ConvertError,
    KillHook,
    PreconditionError,
    StateStore,
    atomic_copy_file,
    atomic_write_bytes,
    emit_kill_point,
    fingerprint_from_table,
    fsync_directory,
    get_disk_size_bytes,
    invalidate_steps_after,
    require_copies_verified,
    require_no_later_step_active_or_proven,
    require_no_later_step_proven,
    require_step_proven,
    sha256_file,
    under_root,
    utc_now_iso,
    verify_disk_fingerprint,
)

DEFAULT_ROOT_B_MOUNT = Path("/run/silvasonic-convert/mnt-root-b")

_MACHINE_ID_RE = re.compile(r"\A[0-9a-f]{32}\Z")
_REGDOM_RE = re.compile(r"(?:^|\s)cfg80211\.ieee80211_regdom=([A-Za-z]{2})(?:\s|$)")

#: Non-persistent persistence.tsv kinds that intentionally carry no data_rel.
_NON_DATA_KINDS: frozenset[str] = frozenset({"image", "volatile", "absent"})

#: Persistent persistence.tsv kinds that carry a data_rel (L4).
_DATA_KINDS: frozenset[str] = frozenset(
    {"bind", "data_only", "config_path", "oneshot", "seeded", "converted_unused"}
)

#: Exact set of ``data_rel`` paths that Step 7 knows how to stage (R3).
_KNOWN_DATA_RELS: frozenset[str] = frozenset(
    {
        "silvasonic",
        "identity",
        "update",
        "update-spool",
        "host/NetworkManager/system-connections",
        "host/NetworkManager/state",
        "host/rfkill",
        "host/wifi-country",
        "host/ssh",
        "host/ssh/authorized_keys",
        "host/home",
        "host/hostname",
        "host/timezone",
        "host/machine-id",
        "host/journal",
        "host/timesync",
        "host/caddy",
    }
)

#: Known identity files/prefixes under /etc/silvasonic carried for image units (ADR-0056 §2.1).
_KNOWN_IDENTITY_RELS: frozenset[str] = frozenset(
    {
        "station.env",
        "gateway.env",
        "fleet.env",
        "credentials/encryption-key",
        "credentials/fleet-token",
        "network-helper.enabled",
    }
)

ChownFn = Callable[[Path, int, int], None]
OwnerFn = Callable[[Path], tuple[int, int]]


@dataclass(frozen=True)
class VerificationFinding:
    """One R4 pre-activation finding naming what is missing and what the operator does."""

    code: str
    missing: str
    action: str

    @property
    def message(self) -> str:
        """Human-readable single-line summary."""
        return f"[{self.code}] {self.missing} -> Action: {self.action}"

    def to_dict(self) -> dict[str, str]:
        """Serialize to JSON-compatible dict."""
        return {"code": self.code, "missing": self.missing, "action": self.action}


def _default_chown(path: Path, uid: int, gid: int) -> None:
    os.lchown(path, uid, gid)


def _default_owner(path: Path) -> tuple[int, int]:
    st = os.lstat(path)
    return int(st.st_uid), int(st.st_gid)


def _validate_persistence_rows(rows: Sequence[slot_bridge.PersistenceRow]) -> None:
    """Refuse any persistence.tsv row that Step 7 does not explicitly handle (R3)."""
    unknown: list[str] = []
    for row in rows:
        if not row.data_rel:
            if row.kind not in _NON_DATA_KINDS:
                unknown.append(
                    f"row {row.row_number} ({row.adr_item!r}): unexpected kind {row.kind!r} "
                    "without data_rel"
                )
        elif row.kind not in _DATA_KINDS:
            unknown.append(
                f"row {row.row_number} ({row.adr_item!r}): unexpected kind {row.kind!r} "
                f"for data_rel {row.data_rel!r}"
            )
        elif row.data_rel not in _KNOWN_DATA_RELS:
            unknown.append(
                f"row {row.row_number} ({row.adr_item!r}): unknown data_rel {row.data_rel!r} "
                f"(kind={row.kind!r})"
            )
    if unknown:
        raise PreconditionError(
            "persistence.tsv contains row(s) this conversion step does not know how to stage "
            "(refusing to leave any row out silently): " + "; ".join(unknown)
        )


def _resolve_image_ids(
    row: slot_bridge.PersistenceRow,
    image_passwd: dict[str, tuple[int, int, str]],
    image_group: dict[str, int],
) -> tuple[int, int]:
    """Resolve ``(uid, gid)`` for *row* strictly from the image's passwd/group (R3)."""
    if row.owner not in image_passwd:
        raise PreconditionError(
            f"account {row.owner!r} required by persistence.tsv ({row.data_rel}) "
            "not found in slot B /etc/passwd"
        )
    if row.group not in image_group:
        raise PreconditionError(
            f"group {row.group!r} required by persistence.tsv ({row.data_rel}) "
            "not found in slot B /etc/group"
        )
    return image_passwd[row.owner][0], image_group[row.group]


def _detect_today_login_account(
    root: Path, station_user: str = "silvasonic"
) -> tuple[str, Path, Path | None]:
    """Identify today's login account, its home dir, and its ``authorized_keys`` file (R14)."""
    passwd_map = slot_bridge.parse_passwd_map(under_root(root, "/etc/passwd"))
    # Prefer the station user when it has authorized_keys (R14: silvasonic IS today's login user).
    if station_user in passwd_map:
        home_rel = passwd_map[station_user][2]
        home_dir = under_root(root, home_rel)
        ak = home_dir / ".ssh" / "authorized_keys"
        if ak.is_file():
            return station_user, home_dir, ak

    # Fallback: first non-root human account with ~/.ssh/authorized_keys.
    for name, (uid, _gid, home_rel) in sorted(passwd_map.items()):
        if uid == 0:
            continue
        home_dir = under_root(root, home_rel)
        ak = home_dir / ".ssh" / "authorized_keys"
        if ak.is_file():
            return name, home_dir, ak

    if station_user in passwd_map:
        home_dir = under_root(root, passwd_map[station_user][2])
        return station_user, home_dir, None
    return station_user, under_root(root, f"/home/{station_user}"), None


def _list_old_home_entries(home_dir: Path) -> list[dict[str, Any]]:
    """List files in today's login home by relative path and byte size only (never content, R14)."""
    if not home_dir.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(home_dir):
        dirnames.sort()
        filenames.sort()
        cur = Path(dirpath)
        for name in filenames:
            p = cur / name
            rel = p.relative_to(home_dir).as_posix()
            if rel == ".ssh/authorized_keys":
                continue
            try:
                st = p.lstat()
                size = int(st.st_size) if stat.S_ISREG(st.st_mode) else 0
            except OSError:
                size = 0
            entries.append({"path": rel, "size_bytes": size})
    return entries


def _list_unreferenced_identity_files(root: Path, slot_b_root: Path | None) -> list[str]:
    """Return relative names under ``/etc/silvasonic`` not read by image units (names only, R3)."""
    id_dir = under_root(root, "/etc/silvasonic")
    if not id_dir.is_dir():
        return []

    referenced: set[str] = set(_KNOWN_IDENTITY_RELS)
    if slot_b_root is not None and slot_b_root.is_dir():
        for rel in _extract_unit_identity_references(slot_b_root):
            referenced.add(rel)

    unreferenced: list[str] = []
    for dirpath, dirnames, filenames in os.walk(id_dir):
        dirnames.sort()
        filenames.sort()
        cur = Path(dirpath)
        for name in filenames:
            p = cur / name
            rel = p.relative_to(id_dir).as_posix()
            # Recorder per-mic overrides under recorder/ are recognized identity config
            if rel in referenced or rel.startswith("recorder/"):
                continue
            unreferenced.append(rel)
    return sorted(unreferenced)


def _extract_unit_identity_references(slot_b_root: Path) -> set[str]:
    """Scan systemd units in *slot_b_root* for paths below ``/etc/silvasonic/``."""
    refs: set[str] = set()
    pattern = re.compile(r"/etc/silvasonic/([A-Za-z0-9._/@-]+)")
    for base_rel in ("etc/systemd/system", "usr/lib/systemd/system"):
        base = slot_b_root / base_rel
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if p.is_symlink() or not p.is_file():
                continue
            if not (p.name.endswith((".service", ".timer", ".conf", ".target"))):
                continue
            with contextlib.suppress(OSError):
                text = p.read_text(encoding="utf-8", errors="replace")
                for m in pattern.finditer(text):
                    refs.add(m.group(1).strip())
    return refs


def _read_wifi_country(root: Path) -> str | None:
    """Extract 2-letter Wi-Fi regulatory domain from today's boot cmdline or /proc/cmdline."""
    for rel in ("/boot/firmware/cmdline.txt", "/proc/cmdline"):
        p = under_root(root, rel)
        if p.is_file():
            m = _REGDOM_RE.search(p.read_text(encoding="utf-8", errors="replace"))
            if m is not None:
                return m.group(1).upper()
    return None


def _read_timezone(root: Path) -> str:
    tz_file = under_root(root, "/etc/timezone")
    if tz_file.is_file():
        val = tz_file.read_text(encoding="utf-8", errors="replace").strip()
        if val:
            return val
    localtime = under_root(root, "/etc/localtime")
    if localtime.is_symlink():
        target = os.readlink(localtime)
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1].strip()
    return "UTC"


def _copy_dir_tree_with_owner(
    src_dir: Path,
    dst_dir: Path,
    *,
    uid: int,
    gid: int,
    dir_mode: int,
    chown_fn: ChownFn,
    file_mode_override: int | None = None,
    hook: KillHook | None = None,
    hook_prefix: str | None = None,
) -> int:
    """Copy regular files and subdirectories from *src_dir* into *dst_dir* with image UID/GID."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(dst_dir, dir_mode)
    chown_fn(dst_dir, uid, gid)
    copied = 0
    if not src_dir.is_dir():
        return copied
    for dirpath, dirnames, filenames in os.walk(src_dir):
        dirnames.sort()
        filenames.sort()
        cur = Path(dirpath)
        rel_dir = cur.relative_to(src_dir)
        target_dir = dst_dir / rel_dir if rel_dir != Path(".") else dst_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        if rel_dir != Path("."):
            src_dmode = stat.S_IMODE(cur.lstat().st_mode)
            os.chmod(target_dir, src_dmode)
            chown_fn(target_dir, uid, gid)
        for name in filenames:
            src = cur / name
            if src.is_symlink() or not src.is_file():
                continue
            dst = target_dir / name
            src_mode = (
                file_mode_override
                if file_mode_override is not None
                else stat.S_IMODE(src.lstat().st_mode)
            )
            prefix = f"{hook_prefix}:{name}" if hook_prefix else "atomic"
            atomic_copy_file(src, dst, mode=src_mode, hook=hook, hook_prefix=prefix)
            chown_fn(dst, uid, gid)
            copied += 1
    return copied


def _estimate_dir_bytes(path: Path) -> int:
    if not path.is_dir():
        return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        cur = Path(dirpath)
        for name in filenames:
            with contextlib.suppress(OSError):
                st = (cur / name).lstat()
                if stat.S_ISREG(st.st_mode):
                    total += int(st.st_size)
    return total


def _ensure_relative_symlink(link_path: Path, target_rel: str, *, hook: KillHook | None) -> None:
    """Atomically ensure *link_path* is a symlink pointing to *target_rel*."""
    if link_path.is_symlink():
        if os.readlink(link_path) == target_rel:
            return
        link_path.unlink()
    elif link_path.exists():
        raise PreconditionError(
            f"expected {link_path} to be absent or a symlink to {target_rel!r}, "
            "but a real file/directory already stands there"
        )
    emit_kill_point(hook, f"step7.link.before:{link_path.name}")
    os.symlink(target_rel, link_path)
    fsync_directory(link_path.parent)
    emit_kill_point(hook, f"step7.link.after:{link_path.name}")


def _write_machine_id_to_slot_root(
    slot_root: Path, machine_id_value: str, *, hook: KillHook | None
) -> None:
    """Write ``<slot_root>/etc/machine-id`` (0444) durably before first boot (R13, A-23)."""
    dst = slot_root / "etc" / "machine-id"
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() and not dst.is_symlink():
        with contextlib.suppress(OSError):
            os.chmod(dst, 0o644)
    atomic_write_bytes(
        dst,
        f"{machine_id_value}\n".encode("ascii"),
        mode=0o444,
        hook=hook,
        hook_prefix="step7.slot_machine_id",
    )


def _stream_slot_b_images(
    *,
    bundle_path: Path,
    manifest: Any,
    boot_b_part_path: Path,
    root_b_part_path: Path,
    bundle_mod: Any,
    switcher_mod: Any,
    systemd_io_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None,
    slot_bin: Path | None,
    hook: KillHook | None,
    hook_prefix: str = "step7",
) -> None:
    """Write both compressed slot images into slot B at workers' I/O weight and read back SHA."""
    for label, member, target, exp_size, exp_sha in (
        ("boot", "boot.img.zst", boot_b_part_path, manifest.boot_size_bytes, manifest.boot_sha256),
        ("root", "root.img.zst", root_b_part_path, manifest.root_size_bytes, manifest.root_sha256),
    ):
        emit_kill_point(hook, f"{hook_prefix}.before_{label}_write")
        if systemd_io_runner is not None and slot_bin is not None:
            cmd = switcher_mod.build_slot_write_systemd_run_cmd(
                slot_bin=slot_bin,
                bundle_path=bundle_path,
                member_name=member,
                target_path=target,
                expected_size=exp_size,
                expected_sha256=exp_sha,
            )
            proc = systemd_io_runner(cmd)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
                raise ConvertError(
                    f"IOWeight={switcher_mod.WORKER_IO_WEIGHT} stream failed for {member}: {detail}"
                )
        else:
            print(
                f"WARNING: streaming {member} UNWEIGHTED "
                f"(no IOWeight={switcher_mod.WORKER_IO_WEIGHT} systemd-run runner available)"
            )
            bundle_mod.stream_decompress_member_to_device(
                bundle_path,
                member,
                target,
                expected_size=exp_size,
                expected_sha256=exp_sha,
            )
        emit_kill_point(hook, f"{hook_prefix}.after_{label}_write")
        # Independent read-back verification (page cache dropped inside hash_partition_prefix)
        actual_sha = bundle_mod.hash_partition_prefix(target, exp_size)
        if actual_sha != exp_sha:
            raise ConvertError(
                f"{label}-b read-back SHA-256 mismatch: got {actual_sha}, expected {exp_sha}"
            )
        emit_kill_point(hook, f"{hook_prefix}.after_{label}_verify")


def _stage_models(
    *,
    root: Path,
    models: Sequence[Any],
    models_source_dir: Path | None,
    silvasonic_uid: int,
    silvasonic_gid: int,
    chown_fn: ChownFn,
    hook: KillHook | None,
) -> list[dict[str, Any]]:
    """Ensure every bundle-pinned model exists under ``data/silvasonic/models/`` at its hash."""
    models_dst_root = under_root(root, "/var/lib/silvasonic/models")
    models_dst_root.mkdir(parents=True, exist_ok=True)
    chown_fn(models_dst_root, silvasonic_uid, silvasonic_gid)

    staged: list[dict[str, Any]] = []
    for model in models:
        mid = model.id if hasattr(model, "id") else str(model["id"])
        mpath = model.path if hasattr(model, "path") else str(model["path"])
        msha = model.sha256 if hasattr(model, "sha256") else str(model["sha256"])
        dst = models_dst_root / mpath
        dst_resolved = dst.resolve(strict=False)
        if not dst_resolved.is_relative_to(models_dst_root.resolve()):
            raise PreconditionError(f"model path escapes models directory: {mpath!r}")

        if dst.is_file() and not dst.is_symlink() and sha256_file(dst) == msha:
            staged.append({"id": mid, "path": mpath, "status": "present"})
            continue

        if models_source_dir is not None:
            cand = models_source_dir / mpath
            if cand.is_file() and sha256_file(cand) == msha:
                dst.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(
                    dst, cand.read_bytes(), mode=0o644, hook=hook, hook_prefix=f"step7.model:{mid}"
                )
                chown_fn(dst, silvasonic_uid, silvasonic_gid)
                staged.append({"id": mid, "path": mpath, "status": "copied"})
                continue

        staged.append({"id": mid, "path": mpath, "status": "missing_or_mismatch"})
    return staged


def _parse_slot_sshd_config(slot_b_root: Path) -> tuple[list[str], str, list[str]]:
    """Extract ``(host_keys, authorized_keys_file, allow_users)`` from slot B's sshd config."""
    host_keys: list[str] = []
    auth_keys_file = "/data/host/ssh/authorized_keys/%u"
    allow_users: list[str] = []
    conf = slot_b_root / "etc/ssh/sshd_config.d/50-silvasonic.conf"
    if conf.is_file():
        for raw in conf.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split()
            key = parts[0].lower()
            if key == "hostkey" and len(parts) >= 2:
                host_keys.append(parts[1])
            elif key == "authorizedkeysfile" and len(parts) >= 2:
                auth_keys_file = parts[1]
            elif key == "allowusers" and len(parts) >= 2:
                allow_users.extend(parts[1:])
    if not host_keys:
        host_keys = [
            "/data/host/ssh/ssh_host_ed25519_key",
            "/data/host/ssh/ssh_host_ecdsa_key",
            "/data/host/ssh/ssh_host_rsa_key",
        ]
    if not allow_users:
        allow_users = ["station"]
    return host_keys, auth_keys_file, allow_users


def _map_slot_path_to_data(data_root: Path, slot_path: str) -> Path:
    """Translate a path as seen inside slot B to its physical location on *data_root*."""
    if slot_path.startswith("/data/"):
        return data_root / slot_path.removeprefix("/data/")
    if slot_path.startswith("/etc/silvasonic/"):
        return data_root / "identity" / slot_path.removeprefix("/etc/silvasonic/")
    if slot_path == "/etc/silvasonic":
        return data_root / "identity"
    if slot_path.startswith("/var/lib/silvasonic/"):
        return data_root / "silvasonic" / slot_path.removeprefix("/var/lib/silvasonic/")
    if slot_path == "/var/lib/silvasonic":
        return data_root / "silvasonic"
    return data_root / slot_path.lstrip("/")


def _collect_unit_credential_requirements(
    slot_b_root: Path, data_root: Path
) -> list[tuple[str, str, bool]]:
    """Return ``[(unit_name, slot_path, is_secret)]`` for credentials and required env files."""
    reqs: list[tuple[str, str, bool]] = []
    seen: set[tuple[str, str]] = set()
    for base_rel in ("etc/systemd/system", "usr/lib/systemd/system"):
        base = slot_b_root / base_rel
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_symlink() or not p.is_file():
                continue
            if not p.name.endswith((".service", ".conf")):
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            conditions: list[str] = []
            entries: list[tuple[str, bool]] = []
            for raw in text.splitlines():
                line = raw.strip()
                if not line or line.startswith(("#", ";")) or "=" not in line:
                    continue
                k, v = (part.strip() for part in line.split("=", 1))
                if k == "ConditionPathExists":
                    conditions.append(v)
                elif k in ("LoadCredential", "LoadCredentialEncrypted") and ":" in v:
                    _cred_name, cred_path = v.split(":", 1)
                    entries.append((cred_path.strip(), True))
                elif k == "EnvironmentFile" and v and not v.startswith("-"):
                    # Non-secret EnvironmentFiles such as fleet.env are written 0640 root:station
                    # by migrate_station.py; gateway.env holds Caddy login hash and stays 0600 (M2).
                    entries.append((v, v.endswith("/gateway.env")))
                elif k == "EnvironmentFile" and v.endswith("/gateway.env"):
                    # Caddy gateway.env is required on every Stage 2 station (accept_station.py)
                    entries.append((v.lstrip("-"), True))

            # Skip units gated off by ConditionPathExists that is not satisfied on this station
            gated_off = False
            for cond in conditions:
                negated = cond.startswith("!")
                cpath = _map_slot_path_to_data(data_root, cond.lstrip("!"))
                exists = cpath.exists()
                if (negated and exists) or (not negated and not exists):
                    gated_off = True
                    break
            if gated_off:
                continue

            unit_label = p.parent.name if p.name.endswith(".conf") else p.name
            for target, is_secret in entries:
                key = (unit_label, target)
                if key not in seen:
                    seen.add(key)
                    reqs.append((unit_label, target, is_secret))
    return reqs


def verify_slot_b_ready(
    *,
    root: Path,
    slot_b_root: Path,
    models: Sequence[Any] = (),
    data_dir: Path | None = None,
    slot_lib_dir: Path | None = None,
    owner_fn: OwnerFn = _default_owner,
) -> list[VerificationFinding]:
    """Prove slot B will find everything it needs before activation (R4).

    Checks:
    1. Release in slot B equals the running station's release.
    2. Schema heads are equal (slot B == station == live SQLite database).
    3. Station account numeric UID/GID equals the image's number and owns data root.
    4. Every credential loaded by slot B's units exists at its new place on ``data``.
    5. Every model's file and SHA-256 hash matches.
    6. SSH host keys and login key exist with modes OpenSSH accepts, and
       ``host/home/station`` belongs to the image's ``station`` UID/GID.
    7. Switcher units pass ``validate_slot_root_units`` and slot B ``/etc/machine-id``
       matches ``data/host/machine-id``.
    """
    data_root = data_dir if data_dir is not None else root
    findings: list[VerificationFinding] = []

    # 1. Release equality
    station_rel, station_sh = slot_bridge.read_release_info(root)
    image_rel, image_sh = slot_bridge.read_release_info(slot_b_root)
    if station_rel is None or image_rel is None or station_rel != image_rel:
        findings.append(
            VerificationFinding(
                code="release_mismatch",
                missing=(
                    f"station release ({station_rel!r}) does not equal slot B image release "
                    f"({image_rel!r})"
                ),
                action=(
                    "Update today's station on the tarball path to the exact release in the "
                    "bundle (or supply a bundle built from today's station release), then re-run "
                    "step 7."
                ),
            )
        )

    # 2. Schema heads equal (station, image, and live DB)
    confirm_mod = slot_bridge.load_slot_module("confirm", slot_lib_dir=slot_lib_dir)
    db_path = data_root / "silvasonic" / "database" / "silvasonic.db"
    db_ver: int | None = None
    if db_path.is_file():
        try:
            db_ver = confirm_mod.read_station_db_schema_version(db_path)
        except Exception as exc:
            findings.append(
                VerificationFinding(
                    code="database_unreadable",
                    missing=f"cannot read station database schema version at {db_path}: {exc}",
                    action="Verify SQLite database health and ownership before activating slot B.",
                )
            )
    if (
        station_sh is None
        or image_sh is None
        or station_sh != image_sh
        or (db_ver is not None and db_ver != image_sh)
    ):
        findings.append(
            VerificationFinding(
                code="schema_head_mismatch",
                missing=(
                    f"schema heads differ (station={station_sh!r}, image={image_sh!r}, "
                    f"live_db={db_ver!r})"
                ),
                action=(
                    "Ensure today's station has migrated to the image release's schema head and "
                    "rebuild or re-stage a matching slot bundle."
                ),
            )
        )

    # 3. Station account numeric UID/GID matches image
    try:
        st_passwd = slot_bridge.parse_passwd_map(under_root(root, "/etc/passwd"))
        im_passwd = slot_bridge.parse_passwd_map(slot_b_root / "etc/passwd")
        st_group = slot_bridge.parse_group_map(under_root(root, "/etc/group"))
        im_group = slot_bridge.parse_group_map(slot_b_root / "etc/group")
    except PreconditionError as exc:
        findings.append(
            VerificationFinding(
                code="passwd_unreadable",
                missing=str(exc),
                action="Ensure both the station and slot B root contain valid /etc/passwd & group.",
            )
        )
        im_passwd = {}
        im_group = {}
        st_passwd = {}
        st_group = {}

    if "silvasonic" in im_passwd and "silvasonic" in st_passwd:
        im_uid, im_gid = (
            im_passwd["silvasonic"][0],
            im_group.get("silvasonic", im_passwd["silvasonic"][1]),
        )
        st_uid, st_gid = (
            st_passwd["silvasonic"][0],
            st_group.get("silvasonic", st_passwd["silvasonic"][1]),
        )
        if (st_uid, st_gid) != (im_uid, im_gid):
            findings.append(
                VerificationFinding(
                    code="station_uid_mismatch",
                    missing=(
                        f"station account 'silvasonic' has {st_uid}:{st_gid}, "
                        f"but slot B image expects {im_uid}:{im_gid}"
                    ),
                    action="Run `step2 --apply` to migrate the station account to UID/GID 450.",
                )
            )
        data_root_target = (data_root / "silvasonic").resolve(strict=False)
        if data_root_target.exists():
            actual_owner = owner_fn(data_root_target)
            if actual_owner != (im_uid, im_gid):
                findings.append(
                    VerificationFinding(
                        code="data_root_owner_mismatch",
                        missing=(
                            f"data root {data_root_target} is owned by {actual_owner[0]}:"
                            f"{actual_owner[1]}, expected {im_uid}:{im_gid}"
                        ),
                        action=(
                            "Run `step2 --apply` (or chown /var/lib/silvasonic to "
                            f"{im_uid}:{im_gid}) before activating slot B."
                        ),
                    )
                )
    else:
        findings.append(
            VerificationFinding(
                code="station_account_missing",
                missing="account 'silvasonic' missing from station or slot B /etc/passwd",
                action="Check step 2 completion and slot B image integrity.",
            )
        )

    # 4. Every credential loaded by slot B's units exists at its new place under data/
    for unit_name, slot_path, is_secret in _collect_unit_credential_requirements(
        slot_b_root, data_root
    ):
        phys = _map_slot_path_to_data(data_root, slot_path)
        expected_mode_str = "0600" if is_secret else "0640"
        if not phys.is_file():
            findings.append(
                VerificationFinding(
                    code="credential_missing",
                    missing=f"credential/env {slot_path} loaded by {unit_name} missing at {phys}",
                    action=(
                        f"Create or restore {slot_path} (mode {expected_mode_str}) "
                        "under /etc/silvasonic before activating slot B."
                    ),
                )
            )
            continue
        st = phys.stat()
        if st.st_size == 0:
            findings.append(
                VerificationFinding(
                    code="credential_empty",
                    missing=f"credential/env {slot_path} loaded by {unit_name} is empty at {phys}",
                    action=f"Populate {slot_path} with a valid non-empty value.",
                )
            )
        mode = stat.S_IMODE(st.st_mode)
        forbidden_mask = 0o077 if is_secret else 0o027
        if mode & forbidden_mask:
            findings.append(
                VerificationFinding(
                    code="credential_mode",
                    missing=(
                        f"credential/env {slot_path} has overly permissive mode {oct(mode)} "
                        f"(loaded by {unit_name})"
                    ),
                    action=f"Run `chmod {expected_mode_str} {phys}` to restrict permissions.",
                )
            )

    # 5. Models' hashes match
    models_root = data_root / "silvasonic" / "models"
    for model in models:
        mid = model.id if hasattr(model, "id") else str(model["id"])
        mpath = model.path if hasattr(model, "path") else str(model["path"])
        msha = model.sha256 if hasattr(model, "sha256") else str(model["sha256"])
        msize = model.size_bytes if hasattr(model, "size_bytes") else model.get("size_bytes")
        phys = models_root / mpath
        if not phys.is_file() or phys.is_symlink():
            findings.append(
                VerificationFinding(
                    code="model_mismatch",
                    missing=f"required model {mid!r} missing at {phys}",
                    action=(
                        f"Copy the pinned model file to {phys} (or pass --models-dir to step7) "
                        f"with SHA-256 {msha}."
                    ),
                )
            )
            continue
        if msize is not None and phys.stat().st_size != int(msize):
            findings.append(
                VerificationFinding(
                    code="model_mismatch",
                    missing=(
                        f"model {mid!r} at {phys} size {phys.stat().st_size} != expected {msize}"
                    ),
                    action=f"Replace {phys} with the pinned model matching SHA-256 {msha}.",
                )
            )
            continue
        actual_sha = sha256_file(phys)
        if actual_sha != msha:
            findings.append(
                VerificationFinding(
                    code="model_mismatch",
                    missing=f"model {mid!r} at {phys} SHA-256 {actual_sha} != expected {msha}",
                    action=f"Replace {phys} with the pinned model matching SHA-256 {msha}.",
                )
            )

    # 6. SSH host keys, login key, and home/station modes and ownership
    host_keys, auth_keys_tpl, allow_users = _parse_slot_sshd_config(slot_b_root)
    ssh_dir = data_root / "host" / "ssh"
    if not ssh_dir.is_dir():
        findings.append(
            VerificationFinding(
                code="ssh_dir_missing",
                missing=f"SSH host directory missing at {ssh_dir}",
                action="Re-run `step7 --apply` to copy SSH host keys into host/ssh.",
            )
        )
    else:
        ssh_dir_mode = stat.S_IMODE(ssh_dir.stat().st_mode)
        if ssh_dir_mode & 0o022:
            findings.append(
                VerificationFinding(
                    code="ssh_dir_mode",
                    missing=f"{ssh_dir} is group/world-writable ({oct(ssh_dir_mode)})",
                    action=f"Run `chmod 0755 {ssh_dir}`.",
                )
            )

    for hk in host_keys:
        phys = _map_slot_path_to_data(data_root, hk)
        if not phys.is_file() or phys.is_symlink():
            findings.append(
                VerificationFinding(
                    code="ssh_host_key_missing",
                    missing=f"SSH host key {hk} missing at {phys}",
                    action=f"Copy /etc/ssh/{phys.name} to {phys} with mode 0600 and owner 0:0.",
                )
            )
            continue
        mode = stat.S_IMODE(phys.stat().st_mode)
        owner = owner_fn(phys)
        if mode != 0o600 or owner != (0, 0):
            findings.append(
                VerificationFinding(
                    code="ssh_host_key_mode",
                    missing=(
                        f"SSH host key {phys} has mode {oct(mode)} owner {owner[0]}:{owner[1]} "
                        "(sshd requires 0600 root:root)"
                    ),
                    action=f"Run `chown 0:0 {phys} && chmod 0600 {phys}`.",
                )
            )

    station_uid = im_passwd["station"][0] if "station" in im_passwd else 1000
    station_gid = im_group.get("station", 1000)
    for user in allow_users:
        ak_slot = auth_keys_tpl.replace("%u", user)
        ak_phys = _map_slot_path_to_data(data_root, ak_slot)
        if not ak_phys.is_file() or ak_phys.is_symlink():
            findings.append(
                VerificationFinding(
                    code="ssh_login_key_missing",
                    missing=f"SSH authorized_keys for login user {user!r} missing at {ak_phys}",
                    action=(
                        f"Copy the operator's SSH public key to {ak_phys} "
                        "(mode 0644 root:root or 0600 station:station)."
                    ),
                )
            )
            continue
        ak_text = ak_phys.read_text(encoding="utf-8", errors="replace")
        valid_lines = [
            ln.strip()
            for ln in ak_text.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        if not valid_lines:
            findings.append(
                VerificationFinding(
                    code="ssh_login_key_empty",
                    missing=f"SSH authorized_keys at {ak_phys} contains no public keys",
                    action=f"Add at least one SSH public key line to {ak_phys}.",
                )
            )
        ak_mode = stat.S_IMODE(ak_phys.stat().st_mode)
        ak_owner = owner_fn(ak_phys)
        owner_ok = ak_owner in ((0, 0), (station_uid, station_gid))
        if (ak_mode & 0o022) != 0 or not owner_ok:
            findings.append(
                VerificationFinding(
                    code="ssh_login_key_mode",
                    missing=(
                        f"SSH authorized_keys {ak_phys} has mode {oct(ak_mode)} "
                        f"owner {ak_owner[0]}:{ak_owner[1]} (sshd StrictModes rejects writable "
                        "or foreign-owned authorized_keys)"
                    ),
                    action=f"Run `chown 0:0 {ak_phys} && chmod 0644 {ak_phys}`.",
                )
            )

    st_home = data_root / "host" / "home" / "station"
    if not st_home.is_dir():
        findings.append(
            VerificationFinding(
                code="station_home_missing",
                missing=f"login home directory missing at {st_home}",
                action=(
                    f"Create {st_home} owned by {station_uid}:{station_gid} (mode 0750) "
                    "by re-running step 7."
                ),
            )
        )
    else:
        home_owner = owner_fn(st_home)
        if home_owner != (station_uid, station_gid):
            findings.append(
                VerificationFinding(
                    code="station_home_owner",
                    missing=(
                        f"{st_home} is owned by {home_owner[0]}:{home_owner[1]}, "
                        f"expected {station_uid}:{station_gid}"
                    ),
                    action=f"Run `chown {station_uid}:{station_gid} {st_home}`.",
                )
            )

    # 7. Switcher units and slot B machine-id
    units_mod = slot_bridge.load_slot_module("units", slot_lib_dir=slot_lib_dir)
    unit_issues = units_mod.validate_slot_root_units(slot_b_root)
    for issue in unit_issues:
        findings.append(
            VerificationFinding(
                code="slot_unit_invalid",
                missing=f"slot B unit contract violation: {issue}",
                action=(
                    "Rebuild the slot bundle with valid silvasonic-slot-* units and re-run step 7."
                ),
            )
        )

    host_mid_path = data_root / "host" / "machine-id"
    slot_mid_path = slot_b_root / "etc" / "machine-id"
    if not host_mid_path.is_file() or not slot_mid_path.is_file():
        findings.append(
            VerificationFinding(
                code="machine_id_missing",
                missing=(
                    f"machine-id missing (host={host_mid_path.is_file()}, "
                    f"slot_b={slot_mid_path.is_file()})"
                ),
                action="Re-run `step7 --apply` so machine-id is written to host/ and slot B.",
            )
        )
    elif (
        host_mid_path.read_text(encoding="utf-8").strip()
        != slot_mid_path.read_text(encoding="utf-8").strip()
    ):
        findings.append(
            VerificationFinding(
                code="machine_id_mismatch",
                missing="slot B /etc/machine-id differs from data/host/machine-id",
                action="Re-run `step7 --apply` to re-seed slot B /etc/machine-id.",
            )
        )

    return findings


def _stage_conversion_tool_beside_state(
    state_dir: Path,
    *,
    slot_lib_dir: Path | None,
    persistence_path: Path,
    hook: KillHook | None = None,
) -> None:
    """Copy self-contained ``convert.py``, ``_convert/``, ``slot/``, ``persistence.tsv`` (LF12).

    In an A/B image slot there is no git checkout; staging the conversion tool beside
    ``state.json`` at ``/silvasonic-convert`` (seen as ``/data/silvasonic-convert`` from a
    slot) lets every command from Step 8 onwards run from one stable absolute path.
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    src_convert_dir = Path(__file__).resolve().parents[1]
    src_resolved = src_convert_dir.resolve()
    dst_resolved = state_dir.resolve()

    emit_kill_point(hook, "step7.before_stage_tool")
    if src_resolved != dst_resolved:
        shutil.copy2(src_convert_dir / "convert.py", state_dir / "convert.py")
        os.chmod(state_dir / "convert.py", 0o755)
        dst_pkg = state_dir / "_convert"
        if dst_pkg.exists():
            shutil.rmtree(dst_pkg)
        shutil.copytree(
            src_convert_dir / "_convert",
            dst_pkg,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )

    # Copy silvasonic_slot library (and CLI binary if present) under state_dir/slot/
    lib_dir = slot_bridge.find_slot_lib_dir(slot_lib_dir)
    src_slot_pkg = (lib_dir / "silvasonic_slot").resolve()
    dst_slot_lib = state_dir / "slot" / "usr" / "local" / "libexec"
    dst_slot_pkg = dst_slot_lib / "silvasonic_slot"
    if src_slot_pkg != dst_slot_pkg.resolve():
        dst_slot_lib.mkdir(parents=True, exist_ok=True)
        if dst_slot_pkg.exists():
            shutil.rmtree(dst_slot_pkg)
        shutil.copytree(
            src_slot_pkg,
            dst_slot_pkg,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    slot_bin = slot_bridge.find_slot_bin()
    if slot_bin is not None:
        dst_bin = state_dir / "slot" / "usr" / "local" / "sbin" / "silvasonic-slot"
        if slot_bin.resolve() != dst_bin.resolve():
            dst_bin.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(slot_bin, dst_bin)
            os.chmod(dst_bin, 0o755)

    dst_tsv = state_dir / "persistence.tsv"
    if persistence_path.resolve() != dst_tsv.resolve():
        shutil.copy2(persistence_path, dst_tsv)
    fsync_directory(state_dir)
    emit_kill_point(hook, "step7.after_stage_tool")


def run_step7(
    *,
    root: Path,
    disk_path: Path,
    boot_b_part_path: Path,
    root_b_part_path: Path,
    bundle_path: Path,
    keyring_path: Path,
    state_dir: Path,
    platform: str = "rpi5-arm64",
    persistence_path: Path | None = None,
    models_source_dir: Path | None = None,
    slot_lib_dir: Path | None = None,
    slot_bin: Path | None = None,
    slot_b_root_dir: Path | None = None,
    dt_root: Path | None = None,
    systemd_io_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    allow_unweighted_io: bool = False,
    free_space_fn: Callable[[Path], int] | None = None,
    chown_fn: ChownFn = _default_chown,
    owner_fn: OwnerFn = _default_owner,
    now_utc: dt.datetime | None = None,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Execute or preview Step 7 while the station keeps recording (R3, R4, R13, R14, R17)."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 6)
    require_no_later_step_proven(state, 7)

    # L4: refuse if device tree shows we are running inside slot B or a tryboot trial.
    dt_available = dt_root is not None or (
        Path("/proc/device-tree/chosen/bootloader/partition").is_file()
        or Path("/run/silvasonic-dt/chosen/bootloader/partition").is_file()
    )
    if dt_available:
        booted_part, is_trial = slot_bridge.read_raw_dt_boot_info(dt_root)
        if booted_part != 3 or is_trial:
            raise PreconditionError(
                f"step 7 must run on today's system (partition 3, tryboot=False); "
                f"found partition={booted_part}, tryboot={is_trial}"
            )

    rec_fp = state.get("disk_fingerprint", {})
    sector_size = int(rec_fp.get("sector_size", 512))
    table = gpt.parse_disk_table(disk_path, sector_size=sector_size)
    if table.table_type != "gpt" or len(table.partitions) < 6:
        raise PreconditionError("step 7 requires the 6-partition GPT from steps 5-6")
    verify_disk_fingerprint(state, fingerprint_from_table(disk_path, table))

    # Load and strictly validate persistence.tsv BEFORE any write (R3)
    tsv_path = slot_bridge.find_persistence_tsv(persistence_path)
    p_rows = slot_bridge.load_persistence_rows(tsv_path)
    _validate_persistence_rows(p_rows)

    # Verify bundle signature & images through the switcher (R3)
    bundle_mod = slot_bridge.load_slot_module("bundle", slot_lib_dir=slot_lib_dir)
    state_mod = slot_bridge.load_slot_module("state", slot_lib_dir=slot_lib_dir)
    switcher_mod = slot_bridge.load_slot_module("switcher", slot_lib_dir=slot_lib_dir)

    # L12 & M2: refuse when data/update/state.json already marks slot B or an image slot A
    # committed (catches running step 7 from slot B even without DT). Do NOT block on a
    # leftover pending_trial while confirmed_slot=='a' and slot_a.kind=='legacy': today's
    # legacy system runs no slot guard, so every returned Step 8 trial leaves pending_trial
    # set until rewritten by step 7 or removed by step7-rollback (DT gate above already
    # refuses partition != 3 or tryboot=True).
    slot_st_pre = state_mod.read_state(root / "update" / "state.json")
    if slot_st_pre is not None and (
        slot_st_pre.confirmed_slot == "b" or slot_st_pre.slots["a"].kind == "image"
    ):
        raise PreconditionError(
            f"refusing step 7: slot state shows slot B or an image slot is committed "
            f"(confirmed_slot={slot_st_pre.confirmed_slot!r}, "
            f"slot_a.kind={slot_st_pre.slots['a'].kind!r}); roll back first"
        )

    try:
        manifest = bundle_mod.verify_and_read_bundle(
            bundle_path,
            keyring_path=keyring_path,
            now_utc=now_utc or dt.datetime.now(dt.UTC),
            clock_synced=True,
            work_dir=state_dir,
        )
        bundle_mod.verify_bundle_images(bundle_path, manifest)
    except bundle_mod.BundleVerificationError as exc:
        raise PreconditionError(f"bundle verification failed ({exc.code}): {exc}") from exc

    if manifest.platform != platform:
        raise PreconditionError(
            f"bundle platform {manifest.platform!r} does not match expected platform {platform!r}"
        )

    # L4: fail early before streaming multi-GB images when bundle release != station release.
    station_rel_pre, _station_sh_pre = slot_bridge.read_release_info(root)
    if station_rel_pre is not None and manifest.release != station_rel_pre:
        raise PreconditionError(
            f"bundle release {manifest.release!r} does not match station release "
            f"{station_rel_pre!r}; update today's station or supply a matching bundle before step 7"
        )

    # Check slot B partitions exist, are unmounted, and fit both images
    proc_mounts = under_root(root, "/proc/mounts")
    for label, part_path, needed in (
        ("boot-b", boot_b_part_path, manifest.boot_size_bytes),
        ("root-b", root_b_part_path, manifest.root_size_bytes),
    ):
        if not part_path.exists():
            raise PreconditionError(f"slot B partition {label} not found at {part_path}")
        if memroot.is_device_mounted(part_path, proc_mounts=proc_mounts):
            raise PreconditionError(f"refusing to write slot B: {label} ({part_path}) is mounted")
        part_bytes = get_disk_size_bytes(part_path)
        if part_bytes < needed:
            raise PreconditionError(
                f"partition {label} size ({part_bytes} B) < image size ({needed} B)"
            )

    # Check free room on data partition (copied host/ files + 3x DB migration backup)
    db_path = under_root(root, "/var/lib/silvasonic/database/silvasonic.db")
    db_bytes = db_path.stat().st_size if db_path.is_file() else 0
    wal_path = db_path.with_name(db_path.name + "-wal")
    wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0
    host_copy_bytes = sum(
        _estimate_dir_bytes(under_root(root, p))
        for p in (
            "/etc/NetworkManager/system-connections",
            "/var/lib/NetworkManager",
            "/var/lib/systemd/rfkill",
            "/var/lib/systemd/timesync",
            "/var/lib/caddy",
            "/var/log/journal",
            "/etc/ssh",
        )
    )
    needed_data_bytes = host_copy_bytes + switcher_mod.MIGRATION_SPACE_FACTOR * (
        db_bytes + wal_bytes
    )
    avail_bytes = (
        free_space_fn(root) if free_space_fn is not None else int(shutil.disk_usage(root).free)
    )
    if avail_bytes < needed_data_bytes:
        raise PreconditionError(
            f"insufficient free space on data: need {needed_data_bytes} bytes, "
            f"available {avail_bytes} bytes"
        )

    # Machine-id check
    mid_src = under_root(root, "/etc/machine-id")
    if not mid_src.is_file():
        raise PreconditionError(f"station /etc/machine-id not found at {mid_src}")
    machine_id_val = mid_src.read_text(encoding="utf-8").strip().lower()
    if not _MACHINE_ID_RE.match(machine_id_val):
        raise PreconditionError(f"malformed /etc/machine-id: {machine_id_val!r}")

    # R14: Identify today's login account and old home contents (name + size only!)
    station_user_name = str(state.get("station_user", {}).get("name") or "silvasonic")
    login_user, login_home, login_ak_path = _detect_today_login_account(
        root, station_user=station_user_name
    )
    old_home_entries = _list_old_home_entries(login_home)
    unreferenced_id_files = _list_unreferenced_identity_files(root, slot_b_root_dir)

    # Resolve IOWeight runner BEFORE rendering the plan so the plan never falsely claims
    # IOWeight=50 when streaming will run unweighted (Review 3 L2).
    resolved_slot_bin = slot_bridge.find_slot_bin(slot_bin)
    io_runner = (
        systemd_io_runner
        if systemd_io_runner is not None
        else slot_bridge.make_slot_write_runner(slot_bin=resolved_slot_bin)
    )
    io_weighted = io_runner is not None and resolved_slot_bin is not None
    io_desc = (
        f"at IOWeight={switcher_mod.WORKER_IO_WEIGHT} (via systemd-run)"
        if io_weighted
        else (
            f"UNWEIGHTED (direct write; IOWeight={switcher_mod.WORKER_IO_WEIGHT} "
            "unavailable without root + systemd-run + silvasonic-slot; "
            "requires --allow-unweighted-io on --apply)"
        )
    )

    plan = [
        f"Step 7 plan (while the station keeps recording) for bundle {bundle_path.name}:",
        f"  - Verified CMS signature and images: release={manifest.release}, "
        f"platform={manifest.platform}, schema_head={manifest.schema_head}",
        f"  - Stream boot.img ({manifest.boot_size_bytes} B) -> {boot_b_part_path} and "
        f"root.img ({manifest.root_size_bytes} B) -> {root_b_part_path} {io_desc}, "
        "sync, and verify SHA-256 read-back",
        "  - Write /etc/machine-id into slot B root and data/host/machine-id",
        "  - Create relative links on data: silvasonic -> var/lib/silvasonic, "
        "identity -> etc/silvasonic",
        f"  - Populate host/ from {tsv_path.name} ({len(p_rows)} rows, direct copy at normal "
        "I/O weight; only the two slot images above are IOWeight=50) using numeric UID/GID "
        "from slot B image",
        f"  - NOTICE (sign-in change): today's login account is {login_user!r}; on the A/B image "
        "you will sign in as 'station' (UID 1000). Keys are copied to "
        "host/ssh/authorized_keys/station and an empty host/home/station (1000:1000) is created.",
        "  - Nothing else from the old home is copied automatically. Files in old home "
        f"({login_home}) by name and size:",
    ]
    if old_home_entries:
        for item in old_home_entries:
            plan.append(f"      {item['path']} ({item['size_bytes']} bytes)")
    else:
        plan.append("      (none)")
    if unreferenced_id_files:
        plan.append("  - Files under /etc/silvasonic not carried by any image row (names only):")
        for rel in unreferenced_id_files:
            plan.append(f"      {rel}")
    plan.append("  - Write data/update/state.json naming slot A as today's legacy system")
    plan.append("  - Run R4 pre-activation verification on slot B")

    for line in plan:
        print(line)

    if not apply:
        return {
            "status": "dry_run",
            "plan": plan,
            "release": manifest.release,
            "schema_head": manifest.schema_head,
            "io_weighted": io_weighted,
            "login_user_before": login_user,
            "login_user_after": "station",
            "old_home_entries": old_home_entries,
            "unreferenced_identity_files": unreferenced_id_files,
        }

    if not io_weighted and not allow_unweighted_io:
        raise PreconditionError(
            f"refusing unweighted slot B image write while station is recording: "
            f"IOWeight={switcher_mod.WORKER_IO_WEIGHT} systemd-run runner is unavailable "
            "(ensure root + systemd-run + silvasonic-slot, or pass --allow-unweighted-io "
            "in non-systemd test environments)"
        )

    # 1. Stream both images into slot B (at workers' I/O weight when runner available)
    _stream_slot_b_images(
        bundle_path=bundle_path,
        manifest=manifest,
        boot_b_part_path=boot_b_part_path,
        root_b_part_path=root_b_part_path,
        bundle_mod=bundle_mod,
        switcher_mod=switcher_mod,
        systemd_io_runner=io_runner,
        slot_bin=resolved_slot_bin,
        hook=hook,
        hook_prefix="step7",
    )

    # 2. Mount root-b rw to write machine-id and read image passwd/group + verify R4
    @contextlib.contextmanager
    def _open_root_b() -> Any:
        if slot_b_root_dir is not None:
            yield slot_b_root_dir
            return
        with slot_bridge.mount_partition(
            root_b_part_path,
            fstype="ext4",
            mountpoint=DEFAULT_ROOT_B_MOUNT,
            writable=True,
        ) as mnt:
            yield mnt

    with _open_root_b() as mounted_root_b:
        # Write machine-id into slot B BEFORE its first boot (R13)
        _write_machine_id_to_slot_root(mounted_root_b, machine_id_val, hook=hook)

        image_passwd = slot_bridge.parse_passwd_map(mounted_root_b / "etc/passwd")
        image_group = slot_bridge.parse_group_map(mounted_root_b / "etc/group")

        # Recompute unreferenced /etc/silvasonic files against the real slot B units
        unreferenced_id_files = _list_unreferenced_identity_files(root, mounted_root_b)

        # 3. Populate every persistent row of persistence.tsv with IMAGE numeric UID/GID
        host_dir = root / "host"
        host_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(host_dir, 0o755)
        chown_fn(host_dir, 0, 0)

        for row in p_rows:
            if not row.data_rel:
                continue
            uid, gid = _resolve_image_ids(row, image_passwd, image_group)
            mode = row.mode if row.mode is not None else 0o755
            rel = row.data_rel
            dst = root / rel

            if rel == "silvasonic":
                _ensure_relative_symlink(dst, "var/lib/silvasonic", hook=hook)
            elif rel == "identity":
                _ensure_relative_symlink(dst, "etc/silvasonic", hook=hook)
            elif rel in ("update", "update-spool"):
                dst.mkdir(parents=True, exist_ok=True)
                os.chmod(dst, mode)
                chown_fn(dst, uid, gid)
            elif rel == "host/NetworkManager/system-connections":
                _copy_dir_tree_with_owner(
                    under_root(root, "/etc/NetworkManager/system-connections"),
                    dst,
                    uid=uid,
                    gid=gid,
                    dir_mode=mode,
                    chown_fn=chown_fn,
                    file_mode_override=0o600,
                    hook=hook,
                    hook_prefix="step7.nm_conn",
                )
            elif rel == "host/NetworkManager/state":
                _copy_dir_tree_with_owner(
                    under_root(root, "/var/lib/NetworkManager"),
                    dst,
                    uid=uid,
                    gid=gid,
                    dir_mode=mode,
                    chown_fn=chown_fn,
                    hook=hook,
                    hook_prefix="step7.nm_state",
                )
            elif rel == "host/rfkill":
                _copy_dir_tree_with_owner(
                    under_root(root, "/var/lib/systemd/rfkill"),
                    dst,
                    uid=uid,
                    gid=gid,
                    dir_mode=mode,
                    chown_fn=chown_fn,
                    hook=hook,
                    hook_prefix="step7.rfkill",
                )
            elif rel == "host/wifi-country":
                cc = _read_wifi_country(root)
                if cc is not None:
                    atomic_write_bytes(
                        dst, f"{cc}\n".encode("ascii"), mode=mode, hook=hook, hook_prefix="step7.cc"
                    )
                    chown_fn(dst, uid, gid)
            elif rel == "host/ssh":
                dst.mkdir(parents=True, exist_ok=True)
                os.chmod(dst, mode)
                chown_fn(dst, uid, gid)
                ssh_src = under_root(root, "/etc/ssh")
                if ssh_src.is_dir():
                    for key_file in sorted(ssh_src.glob("ssh_host_*_key*")):
                        if key_file.is_symlink() or not key_file.is_file():
                            continue
                        kmode = 0o644 if key_file.name.endswith(".pub") else 0o600
                        kdst = dst / key_file.name
                        atomic_write_bytes(
                            kdst,
                            key_file.read_bytes(),
                            mode=kmode,
                            hook=hook,
                            hook_prefix=f"step7.ssh:{key_file.name}",
                        )
                        chown_fn(kdst, uid, gid)
            elif rel == "host/ssh/authorized_keys":
                dst.mkdir(parents=True, exist_ok=True)
                os.chmod(dst, mode)
                chown_fn(dst, uid, gid)
                if login_ak_path is not None and login_ak_path.is_file():
                    ak_dst = dst / "station"
                    atomic_write_bytes(
                        ak_dst,
                        login_ak_path.read_bytes(),
                        mode=0o644,
                        hook=hook,
                        hook_prefix="step7.station_keys",
                    )
                    chown_fn(ak_dst, 0, 0)
            elif rel == "host/home":
                dst.mkdir(parents=True, exist_ok=True)
                os.chmod(dst, mode)
                chown_fn(dst, uid, gid)
                if "station" not in image_passwd or "station" not in image_group:
                    raise PreconditionError("image lacks 'station' account in /etc/passwd or group")
                st_uid = image_passwd["station"][0]
                st_gid = image_group["station"]
                st_home = dst / "station"
                st_home.mkdir(parents=True, exist_ok=True)
                os.chmod(st_home, 0o750)
                chown_fn(st_home, st_uid, st_gid)
            elif rel == "host/hostname":
                hn_src = under_root(root, "/etc/hostname")
                hn = (
                    hn_src.read_text(encoding="utf-8", errors="replace").strip()
                    if hn_src.is_file()
                    else "silvasonic"
                )
                atomic_write_bytes(
                    dst, f"{hn}\n".encode(), mode=mode, hook=hook, hook_prefix="step7.host"
                )
                chown_fn(dst, uid, gid)
            elif rel == "host/timezone":
                tz = _read_timezone(root)
                atomic_write_bytes(
                    dst, f"{tz}\n".encode(), mode=mode, hook=hook, hook_prefix="step7.timezone"
                )
                chown_fn(dst, uid, gid)
            elif rel == "host/machine-id":
                atomic_write_bytes(
                    dst,
                    f"{machine_id_val}\n".encode("ascii"),
                    mode=mode,
                    hook=hook,
                    hook_prefix="step7.host_machine_id",
                )
                chown_fn(dst, uid, gid)
            elif rel == "host/journal":
                _copy_dir_tree_with_owner(
                    under_root(root, "/var/log/journal"),
                    dst,
                    uid=uid,
                    gid=gid,
                    dir_mode=mode,
                    chown_fn=chown_fn,
                    hook=hook,
                    hook_prefix="step7.journal",
                )
            elif rel == "host/timesync":
                _copy_dir_tree_with_owner(
                    under_root(root, "/var/lib/systemd/timesync"),
                    dst,
                    uid=uid,
                    gid=gid,
                    dir_mode=mode,
                    chown_fn=chown_fn,
                    hook=hook,
                    hook_prefix="step7.timesync",
                )
            elif rel == "host/caddy":
                _copy_dir_tree_with_owner(
                    under_root(root, "/var/lib/caddy"),
                    dst,
                    uid=uid,
                    gid=gid,
                    dir_mode=mode,
                    chown_fn=chown_fn,
                    hook=hook,
                    hook_prefix="step7.caddy",
                )
            else:
                raise PreconditionError(f"unhandled persistence.tsv data_rel: {rel!r}")

        # 4. Models where the image looks for them (data/silvasonic/models/)
        silv_uid = image_passwd["silvasonic"][0]
        silv_gid = image_group["silvasonic"]
        models_staged = _stage_models(
            root=root,
            models=manifest.models,
            models_source_dir=models_source_dir,
            silvasonic_uid=silv_uid,
            silvasonic_gid=silv_gid,
            chown_fn=chown_fn,
            hook=hook,
        )

        # 5. Write data/update/state.json via switcher's durable writer with ALL R13 fields
        station_rel, station_sh = slot_bridge.read_release_info(root)
        now_iso = state_mod.utc_now_iso(now_utc)
        slot_state = state_mod.SlotState(
            confirmed_slot="a",
            slots={
                "a": state_mod.SlotRecord(
                    slot="a",
                    status="confirmed",
                    kind="legacy",
                    confirmed_once=True,
                    release=station_rel,
                    platform=platform,
                    schema_head=station_sh,
                ),
                "b": state_mod.SlotRecord(
                    slot="b",
                    status="written",
                    kind="image",
                    confirmed_once=False,
                    release=manifest.release,
                    platform=manifest.platform,
                    schema_head=manifest.schema_head,
                    built_at=manifest.built_at,
                    boot_size_bytes=manifest.boot_size_bytes,
                    boot_sha256=manifest.boot_sha256,
                    root_size_bytes=manifest.root_size_bytes,
                    root_sha256=manifest.root_sha256,
                    bundle_name=manifest.bundle_name,
                    bundle_sha256=manifest.bundle_sha256,
                ),
            },
            pending_trial=None,
            last_updated_at=now_iso,
        )
        state_mod.write_state_durable(
            root / "update" / "state.json",
            slot_state,
            kill_hook=hook,
            before_point="step7.before_slot_state",
            after_point="step7.after_slot_state",
        )

        # 6. Run R4 pre-activation check on slot B
        findings = verify_slot_b_ready(
            root=root,
            slot_b_root=mounted_root_b,
            models=manifest.models,
            data_dir=root,
            slot_lib_dir=slot_lib_dir,
            owner_fn=owner_fn,
        )

    if findings:
        for f in findings:
            print(f"PRE-ACTIVATION FINDING: {f.message}")
        raise PreconditionError(
            "slot B pre-activation verification failed with "
            f"{len(findings)} finding(s): " + "; ".join(f.message for f in findings)
        )

    # 7. Stage self-contained conversion tool beside state.json so slots need no checkout (LF12)
    _stage_conversion_tool_beside_state(
        state_dir,
        slot_lib_dir=slot_lib_dir,
        persistence_path=tsv_path,
        hook=hook,
    )

    state["step7"] = {
        "bundle_name": manifest.bundle_name,
        "bundle_sha256": manifest.bundle_sha256,
        "release": manifest.release,
        "platform": manifest.platform,
        "schema_head": manifest.schema_head,
        "built_at": manifest.built_at,
        "boot_size_bytes": manifest.boot_size_bytes,
        "boot_sha256": manifest.boot_sha256,
        "root_size_bytes": manifest.root_size_bytes,
        "root_sha256": manifest.root_sha256,
        "models": [
            {
                "id": m.id,
                "path": m.path,
                "sha256": m.sha256,
                "size_bytes": m.size_bytes,
            }
            for m in manifest.models
        ],
        "login_user_before": login_user,
        "login_user_after": "station",
        "old_home_entries": old_home_entries,
        "unreferenced_identity_files": unreferenced_id_files,
        "completed_at": utc_now_iso(),
    }
    state["steps"]["7"] = {
        "status": "proven",
        "completed_at": utc_now_iso(),
        "release": manifest.release,
        "bundle_sha256": manifest.bundle_sha256,
    }
    store.save(state, hook=hook)
    return {
        "status": "proven",
        "release": manifest.release,
        "schema_head": manifest.schema_head,
        "io_weighted": io_weighted,
        "models_staged": models_staged,
        "old_home_entries": old_home_entries,
        "unreferenced_identity_files": unreferenced_id_files,
    }


def run_step7_rollback(
    *,
    root: Path,
    disk_path: Path,
    state_dir: Path,
    dt_root: Path | None = None,
    slot_lib_dir: Path | None = None,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Way back from Step 7: remove the two symlinks, ``host/``, and ``update/`` (idempotent)."""
    store = StateStore(state_dir)
    state = store.load()
    require_no_later_step_active_or_proven(state, 7, action="roll back step 7")
    rec_fp = state.get("disk_fingerprint", {})
    sector_size = int(rec_fp.get("sector_size", 512))
    table = gpt.parse_disk_table(disk_path, sector_size=sector_size)
    verify_disk_fingerprint(state, fingerprint_from_table(disk_path, table))

    # L7, M1b & M2: inspect switcher state & live DT — never delete links/host/update under a
    # committed/running image slot! After step10-rollback has already deleted autoboot.txt
    # (returning the station to partition 1), allow step7-rollback when booted on partition 1.
    # On today's legacy slot A (confirmed_slot=='a', kind=='legacy'), a leftover pending_trial
    # from a returned Step 8 trial is expected (legacy slot A runs no guard); live DT below
    # still refuses partition 4 or tryboot=True.
    step10_rolled_back = state.get("steps", {}).get("10", {}).get("status") == "rolled_back"
    state_mod = slot_bridge.load_slot_module("state", slot_lib_dir=slot_lib_dir)
    slot_st = state_mod.read_state(root / "update" / "state.json")
    if (
        slot_st is not None
        and not step10_rolled_back
        and (slot_st.confirmed_slot == "b" or slot_st.slots["a"].kind == "image")
    ):
        raise PreconditionError(
            f"refusing step7-rollback: slot state shows slot B or an image slot is committed "
            f"(confirmed_slot={slot_st.confirmed_slot!r}, "
            f"slot_a.kind={slot_st.slots['a'].kind!r}); roll back slot B first"
        )
    dt_available = dt_root is not None or (
        Path("/proc/device-tree/chosen/bootloader/partition").is_file()
        or Path("/run/silvasonic-dt/chosen/bootloader/partition").is_file()
    )
    if dt_available:
        booted_part, is_trial = slot_bridge.read_raw_dt_boot_info(dt_root)
        if step10_rolled_back and (booted_part != 1 or is_trial):
            raise PreconditionError(
                f"refusing step7-rollback after step10-rollback while booted on partition "
                f"{booted_part} (tryboot={is_trial}); reboot into partition 1 first"
            )
        if booted_part == 4 or is_trial:
            raise PreconditionError(
                f"refusing step7-rollback while running in slot B / trial "
                f"(partition={booted_part}, tryboot={is_trial})"
            )

    plan = [
        f"Step 7 rollback plan for {root}:",
        "  - Remove symlink silvasonic (ONLY if symlink; never touch var/lib/silvasonic)",
        "  - Remove symlink identity (ONLY if symlink; never touch etc/silvasonic)",
        "  - Remove the entire host/ and update/ directories "
        "(including update-log.jsonl and state.json)",
        "  - Leave slot B partitions unused (nothing points to them)",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    for link_name in ("silvasonic", "identity"):
        p = root / link_name
        if p.is_symlink():
            emit_kill_point(hook, f"step7_rollback.before_unlink:{link_name}")
            p.unlink()
            fsync_directory(root)
            emit_kill_point(hook, f"step7_rollback.after_unlink:{link_name}")
        elif p.exists():
            raise PreconditionError(
                f"refusing to remove {p}: it is not a symlink (step 11 may have exchanged it)"
            )

    for dir_name in ("host", "update"):
        d = root / dir_name
        if d.is_dir() and not d.is_symlink():
            emit_kill_point(hook, f"step7_rollback.before_rmtree:{dir_name}")
            shutil.rmtree(d)
            fsync_directory(root)
            emit_kill_point(hook, f"step7_rollback.after_rmtree:{dir_name}")

    state["steps"]["7"] = {
        "status": "rolled_back",
        "rolled_back_at": utc_now_iso(),
    }
    invalidate_steps_after(state, 7)
    store.save(state, hook=hook)
    return {"status": "rolled_back"}
