"""Atomic presence-only worker activation markers (ADR-0042 §2.5, Rulings E-1, B-9).

The Controller's sole lever over native analysis workers (``birdnet``, ``bats``)
is the presence or absence of ``<worker_markers_dir>/<worker>.enabled``:

- **Enabled (absent -> present):** Atomically write a sibling temporary file,
  ``fsync`` it, set mode ``0644``, ``os.replace`` onto ``<worker>.enabled``,
  and ``fsync`` the directory.  The single compact JSON line inside is strictly
  for a human inspecting the directory; workers never open or parse it.  An
  already-present marker is never rewritten on idle cycles.
- **Disabled (present -> absent):** Unlink ``<worker>.enabled`` and ``fsync``
  the directory.  Never leave a file on disk saying ``"disabled"`` or
  ``"enabled": false``.
- **Never talks to systemd**, never starts/stops/restarts processes, and never
  tracks restart back-off.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from silvasonic.core.database.models.system import Module
from silvasonic.core.paths import worker_markers_dir as default_worker_markers_dir
from silvasonic.core.worker_marker import marker_path as core_marker_path
from sqlalchemy import select

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger()

#: Native analysis worker modules activated via presence-only marker files.
WORKER_MODULES: tuple[str, ...] = ("birdnet", "bats")

_FILE_MODE = 0o644


def _fsync_dir(directory: Path) -> None:
    """Flush directory entry metadata (rename/unlink) to stable storage."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(directory, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class MarkerSyncResult:
    """Outcome of one ``WorkerMarkerStore.sync()`` pass."""

    created: frozenset[str]
    removed: frozenset[str]
    unchanged: frozenset[str]
    failed: frozenset[str] = frozenset()


@dataclass(frozen=True)
class WorkerModuleStates:
    """Resolved database state for managed native worker modules."""

    enabled: frozenset[str]
    disabled: frozenset[str]
    missing: frozenset[str]


class WorkerMarkerStore:
    """Atomic, directory-confined store for presence-only worker marker files."""

    def __init__(
        self,
        markers_dir: Path | None = None,
        *,
        managed_workers: Iterable[str] = WORKER_MODULES,
    ) -> None:
        """Manage presence-only markers inside *markers_dir*.

        When *markers_dir* is ``None``, resolves via
        :func:`silvasonic.core.paths.worker_markers_dir`.
        """
        self._markers_dir = markers_dir if markers_dir is not None else default_worker_markers_dir()
        workers = tuple(dict.fromkeys(managed_workers))
        for worker in workers:
            core_marker_path(worker, self._markers_dir)
        self._managed_workers = workers

    @property
    def markers_dir(self) -> Path:
        """Directory holding ``<worker>.enabled`` marker files."""
        return self._markers_dir

    @property
    def managed_workers(self) -> tuple[str, ...]:
        """Worker module names managed by this store."""
        return self._managed_workers

    def path_for(self, worker: str) -> Path:
        """Return the confined path ``<markers_dir>/<worker>.enabled``."""
        candidate = core_marker_path(worker, self._markers_dir)
        root = self._markers_dir.resolve()
        if candidate.is_symlink():
            msg = f"Invalid worker marker path for {worker!r}: symlinks are refused"
            raise ValueError(msg)
        if candidate.resolve().parent != root:
            msg = f"Invalid worker marker path for {worker!r}: resolved path escapes {root}"
            raise ValueError(msg)
        return candidate

    def enable(self, worker: str) -> bool:
        """Ensure ``<worker>.enabled`` exists atomically.

        Returns ``True`` only on the absent -> present transition; returns
        ``False`` without writing when the marker is already present.
        """
        target = self.path_for(worker)
        if target.is_file():
            return False
        if target.exists():
            msg = f"Worker marker path {target} exists and is not a regular file"
            raise OSError(msg)

        self._markers_dir.mkdir(parents=True, exist_ok=True)
        updated_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        payload = (json.dumps({"contract_version": 1, "updated_at": updated_at}) + "\n").encode(
            "utf-8"
        )

        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self._markers_dir,
                prefix=f".{worker}.",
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
            _fsync_dir(self._markers_dir)
        except Exception:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
            raise

        log.info("worker_markers.enabled", worker=worker, path=str(target))
        return True

    def disable(self, worker: str) -> bool:
        """Remove ``<worker>.enabled`` if present and ``fsync`` the directory.

        Returns ``True`` if a marker file was removed, ``False`` if already absent.
        """
        target = self.path_for(worker)
        if not target.exists():
            return False
        if not target.is_file():
            msg = f"Worker marker path {target} is not a regular file"
            raise OSError(msg)

        try:
            target.unlink()
        except FileNotFoundError:
            return False
        _fsync_dir(self._markers_dir)
        log.info("worker_markers.disabled", worker=worker, path=str(target))
        return True

    def sync(
        self,
        enabled_workers: Iterable[str],
        *,
        preserve_workers: Iterable[str] = (),
    ) -> MarkerSyncResult:
        """Reconcile presence-only marker files for all managed workers.

        Unknown modules (such as ``cloud_sync``) are ignored.  Workers listed
        in *preserve_workers* (e.g. missing rows in ``modules``) are left
        completely untouched on disk (neither created nor unlinked).  When no
        worker is enabled and ``markers_dir`` does not exist yet, nothing is
        created on disk.  Per-worker I/O or confinement errors are isolated so
        sibling workers are still synchronized.
        """
        managed_set = frozenset(self._managed_workers)
        preserve_set = frozenset(preserve_workers) & managed_set
        enabled_set = (frozenset(enabled_workers) & managed_set) - preserve_set

        if not enabled_set and not self._markers_dir.is_dir():
            return MarkerSyncResult(
                created=frozenset(),
                removed=frozenset(),
                unchanged=managed_set,
                failed=frozenset(),
            )

        created: set[str] = set()
        removed: set[str] = set()
        unchanged: set[str] = set()
        failed: set[str] = set()

        for worker in self._managed_workers:
            if worker in preserve_set:
                unchanged.add(worker)
                continue
            try:
                if worker in enabled_set:
                    if self.enable(worker):
                        created.add(worker)
                    else:
                        unchanged.add(worker)
                elif self.disable(worker):
                    removed.add(worker)
                else:
                    unchanged.add(worker)
            except (OSError, ValueError) as exc:
                failed.add(worker)
                log.warning(
                    "worker_markers.sync_failed",
                    worker=worker,
                    error=str(exc),
                )

        if self._markers_dir.is_dir():
            self._cleanup_stale_tmp_files()

        return MarkerSyncResult(
            created=frozenset(created),
            removed=frozenset(removed),
            unchanged=frozenset(unchanged),
            failed=frozenset(failed),
        )

    def _cleanup_stale_tmp_files(self) -> None:
        """Remove leftover ``.*.tmp`` crash artifacts inside ``markers_dir``."""
        try:
            entries = sorted(self._markers_dir.iterdir())
        except OSError:
            return
        stale_removed = False
        for entry in entries:
            if not (entry.name.startswith(".") and entry.name.endswith(".tmp")):
                continue
            try:
                if stat.S_ISREG(entry.lstat().st_mode):
                    entry.unlink()
                    stale_removed = True
                    log.warning("worker_markers.stale_tmp_removed", name=entry.name)
            except OSError as exc:
                log.warning(
                    "worker_markers.stale_tmp_remove_failed",
                    name=entry.name,
                    error=str(exc),
                )
        if stale_removed:
            with contextlib.suppress(OSError):
                _fsync_dir(self._markers_dir)


async def evaluate_worker_module_states(
    session: AsyncSession,
    *,
    managed_workers: Iterable[str] = WORKER_MODULES,
) -> WorkerModuleStates:
    """Query enabled/disabled/missing states for managed workers in ``modules``.

    A missing row is treated as "no information" (not disabled) so callers keep
    any existing marker file untouched.  Database exceptions intentionally
    propagate so callers preserve all markers on read failures (K-01).
    """
    managed_set = frozenset(managed_workers)
    stmt = select(Module).where(Module.id.in_(managed_set))
    result = await session.execute(stmt)
    enabled: set[str] = set()
    disabled: set[str] = set()
    for mod in result.scalars().all():
        mod_id = str(mod.id)
        if mod_id not in managed_set:
            continue
        if mod.enabled:
            enabled.add(mod_id)
        else:
            disabled.add(mod_id)
    missing = managed_set - enabled - disabled
    return WorkerModuleStates(
        enabled=frozenset(enabled),
        disabled=frozenset(disabled),
        missing=frozenset(missing),
    )


async def evaluate_enabled_workers(
    session: AsyncSession,
    *,
    managed_workers: Iterable[str] = WORKER_MODULES,
) -> frozenset[str]:
    """Query enabled native worker modules from the ``modules`` table."""
    states = await evaluate_worker_module_states(session, managed_workers=managed_workers)
    return states.enabled
