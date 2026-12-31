"""Parser for ``deploy/image/persistence.tsv`` and rootless ``data`` tree stager.

Derives the complete directory tree of the ``data`` partition with numeric
owner, group, and mode as pure data so callers can materialize and apply
ownership without host root (ADR-0057 §2.2, §2.4, §2.5). Standard library only.
"""

from __future__ import annotations

import csv
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from silvasonic_layout.table import LayoutError

#: Default location of the single-source-of-truth persistence table in this repo.
DEFAULT_PERSISTENCE_TSV: Path = Path(__file__).resolve().parents[2] / "image" / "persistence.tsv"

#: Required TSV column names in ``deploy/image/persistence.tsv``.
REQUIRED_COLUMNS: frozenset[str] = frozenset(
    {
        "adr_item",
        "kind",
        "data_rel",
        "target_path",
        "owner",
        "group",
        "mode",
        "mount_dep_units",
        "notes",
    }
)

#: Closed set of recognized ``kind`` values in ``persistence.tsv``.
VALID_PERSISTENCE_KINDS: frozenset[str] = frozenset(
    {
        "bind",
        "data_only",
        "config_path",
        "oneshot",
        "seeded",
        "converted_unused",
        "image",
        "volatile",
        "absent",
    }
)

_DIRECTORY_KINDS: frozenset[str] = frozenset({"bind", "data_only", "config_path"})
_FILE_KINDS: frozenset[str] = frozenset({"oneshot", "seeded"})
_NON_DATA_KINDS: frozenset[str] = frozenset({"image", "volatile", "absent"})

#: Login operator home directory under ``host/home`` (ADR-0044 §5.3, ADR-0057 §2.5).
STATION_HOME_REL: str = "host/home/station"
STATION_HOME_ACCOUNT: str = "station"
STATION_HOME_MODE: int = 0o750


class PersistenceError(LayoutError, ValueError):
    """Raised when ``persistence.tsv`` or a row passed to ``stage_data_tree`` is invalid."""


@dataclass(frozen=True)
class AccountMap:
    """Mapping from fixed account and group names to numeric UIDs and GIDs."""

    uids: Mapping[str, int]
    gids: Mapping[str, int]

    def resolve_uid(self, owner: str, *, context: str = "") -> int:
        """Return numeric UID for *owner*, or raise ``PersistenceError``."""
        if owner not in self.uids:
            prefix = f"{context}: " if context else ""
            raise PersistenceError(f"{prefix}unknown owner {owner!r} (known: {sorted(self.uids)})")
        return self.uids[owner]

    def resolve_gid(self, group: str, *, context: str = "") -> int:
        """Return numeric GID for *group*, or raise ``PersistenceError``."""
        if group not in self.gids:
            prefix = f"{context}: " if context else ""
            raise PersistenceError(f"{prefix}unknown group {group!r} (known: {sorted(self.gids)})")
        return self.gids[group]

    @classmethod
    def from_passwd_group(cls, passwd_text: str, group_text: str) -> AccountMap:
        """Build an ``AccountMap`` from Unix ``/etc/passwd`` and ``/etc/group`` contents."""
        uids: dict[str, int] = {}
        for line_no, raw in enumerate(passwd_text.splitlines(), start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(":")
            if len(parts) < 3 or not parts[0] or not parts[2].isdigit():
                raise PersistenceError(f"malformed /etc/passwd line {line_no}: {raw!r}")
            uids[parts[0]] = int(parts[2])

        gids: dict[str, int] = {}
        for line_no, raw in enumerate(group_text.splitlines(), start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(":")
            if len(parts) < 3 or not parts[0] or not parts[2].isdigit():
                raise PersistenceError(f"malformed /etc/group line {line_no}: {raw!r}")
            gids[parts[0]] = int(parts[2])

        return cls(uids=uids, gids=gids)


#: Fixed numeric accounts pinned across A/B slot images (ADR-0044 §5.3, A-24).
DEFAULT_ACCOUNTS: AccountMap = AccountMap(
    uids={
        "root": 0,
        "silvasonic": 450,
        "caddy": 451,
        "systemd-timesync": 452,
        "silvasonic-update-fetch": 454,
        "station": 1000,
    },
    gids={
        "root": 0,
        "silvasonic": 450,
        "caddy": 451,
        "systemd-timesync": 452,
        "systemd-journal": 453,
        "silvasonic-update-fetch": 454,
        "station": 1000,
    },
)


@dataclass(frozen=True)
class PersistenceRow:
    """One validated row of ``deploy/image/persistence.tsv``."""

    adr_item: str
    kind: str
    data_rel: str
    target_path: str
    owner: str
    group: str
    mode: int | None
    mount_dep_units: tuple[str, ...]
    notes: str


@dataclass(frozen=True)
class DirectorySpec:
    """One directory in the staged ``data`` tree with its numeric ownership and mode."""

    rel_path: str
    owner: str
    group: str
    uid: int
    gid: int
    mode: int


RowAction = Literal["mkdir", "file_parent", "ignored_non_data", "skipped_unused"]


@dataclass(frozen=True)
class RowDecision:
    """Explicit staging disposition for one ``persistence.tsv`` row."""

    adr_item: str
    kind: str
    data_rel: str
    action: RowAction


@dataclass(frozen=True)
class DataTreeManifest:
    """Pure-data directory manifest produced by ``stage_data_tree``."""

    directories: tuple[DirectorySpec, ...]
    decisions: tuple[RowDecision, ...]

    def by_path(self) -> dict[str, DirectorySpec]:
        """Return directories indexed by relative POSIX path (``""`` is ``/data``)."""
        return {entry.rel_path: entry for entry in self.directories}


def _normalize_data_rel(raw: str, *, context: str) -> str:
    """Validate and normalize a relative path below ``/data``."""
    stripped = raw.strip()
    if not stripped:
        return ""
    if stripped.startswith("/"):
        raise PersistenceError(f"{context}: data_rel must be relative, got {raw!r}")
    trimmed = stripped.rstrip("/")
    if not trimmed or any(part in ("", ".", "..") for part in trimmed.split("/")):
        raise PersistenceError(f"{context}: unsafe path component in data_rel {raw!r}")
    posix = PurePosixPath(trimmed)
    if not posix.parts or any(part in ("", ".", "..") for part in posix.parts):
        raise PersistenceError(f"{context}: unsafe path component in data_rel {raw!r}")
    return posix.as_posix()


def load_persistence_table(path: Path = DEFAULT_PERSISTENCE_TSV) -> tuple[PersistenceRow, ...]:
    """Load and validate ``deploy/image/persistence.tsv``."""
    if not path.is_file():
        raise PersistenceError(f"persistence table not found: {path}")
    numbered_lines: list[tuple[int, str]] = [
        (line_no, line)
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not numbered_lines:
        raise PersistenceError(f"persistence table {path} is empty")

    header_line_no, header_line = numbered_lines[0]
    fieldnames = next(csv.reader([header_line], delimiter="\t"))
    if not REQUIRED_COLUMNS.issubset(set(fieldnames)):
        raise PersistenceError(f"{path}:{header_line_no}: missing required columns: {fieldnames!r}")

    rows: list[PersistenceRow] = []
    for line_no, raw_line in numbered_lines[1:]:
        raw = next(csv.DictReader([header_line, raw_line], delimiter="\t"))
        adr_item = (raw["adr_item"] or "").strip()
        kind = (raw["kind"] or "").strip()
        context = f"{path}:{line_no} ({adr_item or 'unnamed'})"
        if not adr_item:
            raise PersistenceError(f"{context}: empty adr_item")
        if kind not in VALID_PERSISTENCE_KINDS:
            raise PersistenceError(
                f"{context}: unknown persistence kind {kind!r} "
                f"(valid: {sorted(VALID_PERSISTENCE_KINDS)})"
            )
        data_rel = _normalize_data_rel(raw["data_rel"] or "", context=context)
        target_path = (raw["target_path"] or "").strip()
        owner = (raw["owner"] or "").strip()
        group = (raw["group"] or "").strip()
        mode_raw = (raw["mode"] or "").strip()
        dep_raw = (raw["mount_dep_units"] or "").strip()
        notes = (raw["notes"] or "").strip()

        mode: int | None = None
        if mode_raw:
            try:
                mode = int(mode_raw, 8)
            except ValueError as exc:
                raise PersistenceError(f"{context}: invalid octal mode {mode_raw!r}") from exc
            if not (0 <= mode <= 0o7777):
                raise PersistenceError(f"{context}: mode out of range {mode_raw!r}")

        dep_units = tuple(unit.strip() for unit in dep_raw.split(",") if unit.strip())
        rows.append(
            PersistenceRow(
                adr_item=adr_item,
                kind=kind,
                data_rel=data_rel,
                target_path=target_path,
                owner=owner,
                group=group,
                mode=mode,
                mount_dep_units=dep_units,
                notes=notes,
            )
        )
    return tuple(rows)


def stage_data_tree(
    rows: Sequence[PersistenceRow],
    accounts: AccountMap = DEFAULT_ACCOUNTS,
    *,
    target_dir: Path | None = None,
) -> DataTreeManifest:
    """Derive the ``data`` directory manifest from *rows* and *accounts* without root.

    Every row is explicitly handled or refused by name; an unknown ``kind``
    raises ``PersistenceError``. When *target_dir* is provided, every directory
    in the manifest is created under *target_dir* without calling ``os.chown``
    (callers apply numeric ownership and modes from the returned manifest).
    """
    root_uid = accounts.resolve_uid("root", context="data root")
    root_gid = accounts.resolve_gid("root", context="data root")

    dirs: dict[str, DirectorySpec] = {
        "": DirectorySpec("", "root", "root", root_uid, root_gid, 0o755),
    }
    explicit_dirs: set[str] = set()
    file_paths: dict[str, str] = {}
    seen_bind_targets: set[str] = set()
    decisions: list[RowDecision] = []

    def _ensure_intermediate(rel_path: str, *, context: str) -> None:
        parts = PurePosixPath(rel_path).parts
        cur = ""
        for part in parts:
            cur = f"{cur}/{part}" if cur else part
            if cur in file_paths:
                raise PersistenceError(
                    f"{context}: path {rel_path!r} conflicts with file entry "
                    f"{cur!r} ({file_paths[cur]})"
                )
            dirs.setdefault(cur, DirectorySpec(cur, "root", "root", root_uid, root_gid, 0o755))

    def _register_dir(
        rel_path: str,
        *,
        owner: str,
        group: str,
        mode: int,
        context: str,
    ) -> None:
        if rel_path in explicit_dirs:
            raise PersistenceError(f"{context}: duplicate directory entry {rel_path!r}")
        if rel_path in file_paths:
            raise PersistenceError(
                f"{context}: directory {rel_path!r} conflicts with file entry "
                f"{file_paths[rel_path]}"
            )
        parent = PurePosixPath(rel_path).parent.as_posix()
        if parent and parent != ".":
            _ensure_intermediate(parent, context=context)
        uid = accounts.resolve_uid(owner, context=context)
        gid = accounts.resolve_gid(group, context=context)
        dirs[rel_path] = DirectorySpec(rel_path, owner, group, uid, gid, mode)
        explicit_dirs.add(rel_path)

    for idx, row in enumerate(rows, start=1):
        context = f"row {idx} ({row.adr_item or 'unnamed'})"
        if row.kind not in VALID_PERSISTENCE_KINDS:
            raise PersistenceError(
                f"{context}: unknown persistence kind {row.kind!r} "
                f"(valid: {sorted(VALID_PERSISTENCE_KINDS)})"
            )

        rel = _normalize_data_rel(row.data_rel, context=context)

        if row.kind in _NON_DATA_KINDS:
            if rel:
                raise PersistenceError(
                    f"{context}: kind {row.kind!r} must not declare data_rel {rel!r}"
                )
            decisions.append(RowDecision(row.adr_item, row.kind, rel, "ignored_non_data"))
            continue

        if row.kind == "converted_unused":
            # Recorded during live conversion only; never created on fresh media (ADR-0057 §2.5).
            if not rel:
                raise PersistenceError(f"{context}: converted_unused row requires data_rel")
            decisions.append(RowDecision(row.adr_item, row.kind, rel, "skipped_unused"))
            continue

        if row.kind in _FILE_KINDS:
            if not rel:
                raise PersistenceError(f"{context}: {row.kind!r} row requires data_rel")
            if row.mode is None:
                raise PersistenceError(f"{context}: {row.kind!r} row requires octal mode")
            if row.kind == "seeded" and not row.target_path.startswith("/"):
                raise PersistenceError(
                    f"{context}: seeded row requires an absolute target_path, "
                    f"got {row.target_path!r}"
                )
            if rel in file_paths:
                raise PersistenceError(
                    f"{context}: duplicate file entry {rel!r} (already declared by "
                    f"{file_paths[rel]})"
                )
            if rel in dirs:
                raise PersistenceError(
                    f"{context}: file {rel!r} conflicts with existing directory entry"
                )
            # Validate declared owner/group exist even though the file itself is written later.
            accounts.resolve_uid(row.owner, context=context)
            accounts.resolve_gid(row.group, context=context)
            parent = PurePosixPath(rel).parent.as_posix()
            if parent and parent != ".":
                _ensure_intermediate(parent, context=context)
            file_paths[rel] = context
            decisions.append(RowDecision(row.adr_item, row.kind, rel, "file_parent"))
            continue

        if row.kind in _DIRECTORY_KINDS:
            if not rel:
                raise PersistenceError(f"{context}: {row.kind!r} row requires data_rel")
            if row.mode is None:
                raise PersistenceError(f"{context}: {row.kind!r} row requires octal mode")
            if row.kind == "bind":
                if not row.target_path.startswith("/"):
                    raise PersistenceError(
                        f"{context}: bind row requires an absolute target_path, "
                        f"got {row.target_path!r}"
                    )
                if row.target_path in seen_bind_targets:
                    raise PersistenceError(
                        f"{context}: duplicate bind target_path {row.target_path!r}"
                    )
                seen_bind_targets.add(row.target_path)

            _register_dir(
                rel,
                owner=row.owner,
                group=row.group,
                mode=row.mode,
                context=context,
            )
            if rel == "host/home":
                _register_dir(
                    STATION_HOME_REL,
                    owner=STATION_HOME_ACCOUNT,
                    group=STATION_HOME_ACCOUNT,
                    mode=STATION_HOME_MODE,
                    context=f"{context} (station home)",
                )
            decisions.append(RowDecision(row.adr_item, row.kind, rel, "mkdir"))
            continue

        raise PersistenceError(f"{context}: unhandled persistence kind {row.kind!r}")

    ordered_dirs = tuple(
        dirs[key]
        for key in sorted(dirs, key=lambda p: (0 if not p else len(PurePosixPath(p).parts), p))
    )

    if target_dir is not None:
        target_dir.mkdir(parents=True, exist_ok=True)
        for spec in ordered_dirs:
            if spec.rel_path:
                (target_dir / spec.rel_path).mkdir(parents=True, exist_ok=True)

    return DataTreeManifest(
        directories=ordered_dirs,
        decisions=tuple(decisions),
    )
