"""Service status as files in the station's runtime directory (ADR-0041 §5).

Every service writes its heartbeat to ``<runtime>/<instance_id>/status.json``,
a directory in memory (``/run/silvasonic`` on a station, or
``$XDG_RUNTIME_DIR/silvasonic`` on a developer host, mounted at
``SILVASONIC_RUNTIME_PATH`` in a container).  The writer replaces the file
atomically, so a reader never sees half of it, and never lets a failure reach
the service: a heartbeat is best-effort.

A reader lists the directory and judges each status by when it last
*changed*, on its own monotonic clock (:class:`Freshness`).  Without a
runtime path, nothing is written and nothing is read.
"""

from __future__ import annotations

import os
import re
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import structlog
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = structlog.get_logger()

#: The file of one instance's status inside its directory.
STATUS_FILE = "status.json"

#: Where a container finds the runtime directory, by convention.
CONTAINER_RUNTIME_PATH = Path("/run/silvasonic")

#: The largest status file a reader reads; a heartbeat is a few KiB.
MAX_STATUS_BYTES = 64 * 1024

# A directory name the instance id can be used as unchanged: no separator, no
# leading dot, nothing a shell or a bind mount would read differently.
_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class RuntimeSettings(BaseSettings):
    """Where this process finds the runtime directory, if anywhere."""

    model_config = SettingsConfigDict(env_prefix="", case_sensitive=True)

    #: The runtime directory as this process sees it; unset, status stays
    #: in Redis alone.
    SILVASONIC_RUNTIME_PATH: Path | None = None


def status_dir_name(instance_id: str) -> str | None:
    """The directory name of ``instance_id``, or ``None`` if it cannot be one."""
    return instance_id if _SAFE_NAME.fullmatch(instance_id) else None


class StatusFileWriter:
    """Writes one instance's status file; never raises."""

    def __init__(self, directory: Path) -> None:
        """Write into ``directory``, the instance's own (created if missing)."""
        self._directory = directory
        self._failing = False
        self._too_large = False

    @classmethod
    def for_instance(cls, runtime_path: Path | None, instance_id: str) -> StatusFileWriter | None:
        """The writer of ``instance_id`` under ``runtime_path``, or ``None``."""
        if runtime_path is None:
            return None
        name = status_dir_name(instance_id)
        if name is None:
            logger.warning("status_file_disabled", reason="instance_id", instance_id=instance_id)
            return None
        return cls(runtime_path / name)

    @property
    def path(self) -> Path:
        """The status file this writer replaces."""
        return self._directory / STATUS_FILE

    def write(self, document: str) -> bool:
        """Replace the status file with ``document``; ``False`` if that failed.

        The instance's directory is created if the runtime directory exists
        but it does not (a Tier 1 service of ``compose.yml`` may mount the
        whole directory); the runtime directory itself is never created, so
        a missing mount stays visible as a failure instead of a file that
        only this container can see.  A failure is logged once until a
        write succeeds again.  So is a document over
        :data:`MAX_STATUS_BYTES`: it is written, but a reader leaves it out.
        """
        data = document.encode("utf-8")
        self._note_size(len(data))
        temporary = self._directory / f".{STATUS_FILE}.tmp"
        try:
            if not self._directory.is_dir():
                self._directory.mkdir()
            temporary.write_bytes(data)
            os.replace(temporary, self.path)
        except OSError as exc:
            if not self._failing:
                logger.warning("status_file_write_failed", path=str(self.path), error=str(exc))
            self._failing = True
            return False
        if self._failing:
            logger.info("status_file_write_recovered", path=str(self.path))
        self._failing = False
        return True

    def _note_size(self, size: int) -> None:
        """Log once when a document grows past what a reader reads."""
        too_large = size > MAX_STATUS_BYTES
        if too_large and not self._too_large:
            logger.warning(
                "status_file_too_large", path=str(self.path), size=size, limit=MAX_STATUS_BYTES
            )
        self._too_large = too_large


@dataclass(frozen=True)
class StatusFile:
    """One status file as a reader found it."""

    #: The directory's name: the instance id of the service that writes it.
    instance: str
    document: bytes
    #: The file's modification time, as ``stat`` reports it.
    mtime_ns: int


def _read_regular_file(path: Path) -> tuple[bytes, int] | None:
    """A status file's bytes and mtime, or ``None`` if it is no plain, small file.

    The directories are written by other containers: a link is not
    followed, a FIFO or device not read (and, opened without blocking, never
    waited on), and a file over :data:`MAX_STATUS_BYTES` is left out.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_STATUS_BYTES:
            return None
        document = os.read(fd, MAX_STATUS_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(document) > MAX_STATUS_BYTES:
        return None
    return document, info.st_mtime_ns


def read_status_files(runtime_path: Path) -> list[StatusFile]:
    """Every instance's status file under ``runtime_path``.

    An instance whose file is missing, cannot be read, or is no plain file
    of at most :data:`MAX_STATUS_BYTES` is left out.

    Raises:
        OSError: the runtime directory itself cannot be listed.
    """
    found: list[StatusFile] = []
    for entry in os.scandir(runtime_path):
        if not entry.is_dir(follow_symlinks=False) or status_dir_name(entry.name) is None:
            continue
        read = _read_regular_file(Path(entry.path) / STATUS_FILE)
        if read is not None:
            found.append(StatusFile(entry.name, *read))
    return found


class Freshness:
    """How long ago each status file last changed, on this reader's own clock.

    The wall clock of a station without a battery-backed clock jumps when it
    is first synchronised; comparing a file's modification time with it
    would then call every service stale at once (ADR-0041 §2).  So a change
    is timed with the monotonic clock.  The modification time says when, but
    only within what this reader knows for sure: a file seen for the first
    time is no older than its mtime says and no younger than now; a file that
    changed since the last look changed no earlier than that look.  So a
    reader that looks seldom, as the API does between requests, never calls a
    file fresh that was last written long before it looked again.
    """

    def __init__(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        """Time with ``monotonic``; ``wall`` only ages a file seen first."""
        self._monotonic = monotonic
        self._wall = wall
        self._seen: dict[str, tuple[int, float]] = {}
        self._last_look: float | None = None

    def ages(self, files: list[StatusFile]) -> dict[str, float]:
        """Seconds since each file last changed, by instance; forgets the rest."""
        now = self._monotonic()
        since_last_look = None if self._last_look is None else now - self._last_look
        seen: dict[str, tuple[int, float]] = {}
        ages: dict[str, float] = {}
        for status in files:
            previous = self._seen.get(status.instance)
            if previous is not None and previous[0] == status.mtime_ns:
                changed_at = previous[1]
            else:
                age = max(0.0, self._wall() - status.mtime_ns / 1e9)
                if previous is not None and since_last_look is not None:
                    # Changed since the last look: not before it, whatever
                    # the wall clock did meanwhile.
                    age = min(age, since_last_look)
                changed_at = now - age
            seen[status.instance] = (status.mtime_ns, changed_at)
            ages[status.instance] = now - changed_at
        self._seen = seen
        self._last_look = now
        return ages
