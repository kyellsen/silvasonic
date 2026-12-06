"""What FFmpeg says on its stderr: classified, counted and logged at its level.

FFmpeg runs with the ``level`` log flag, so each line carries its level:
``[alsa @ 0x55d0] [warning] ALSA buffer xrun.``.  Warnings and errors go to
the log at warning level, at most ``LOG_BURST`` lines per ``LOG_WINDOW_S``
(the rest are counted and the next logged line says how many), and into the
state the heartbeat and the health detail show: counts, the last line and its
time.  An overrun (``xrun``/``overrun``) is lost input audio and is counted
on its own as well.
"""

from __future__ import annotations

import datetime
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from silvasonic.recorder.recording_stats import RecordingStats

log = structlog.get_logger()

_LEVEL = re.compile(
    r"^(?:\[[^\]]+\] )?\[(?P<level>trace|debug|verbose|info|warning|error|fatal|panic)\] "
)
_ERROR_LEVELS = frozenset({"error", "fatal", "panic"})
_QUIET_LEVELS = frozenset({"trace", "debug", "verbose", "info"})

#: Lines of warning level or worse logged per window; the rest are counted.
LOG_BURST = 10
LOG_WINDOW_S = 60.0
#: Lines kept for ``recent()`` (health and the watchdog's diagnosis).
RECENT_LINES = 100


def with_level_flag(loglevel: str) -> str:
    """Return FFmpeg's ``-loglevel`` value with the ``level`` flag set."""
    parts = loglevel.split("+")
    return loglevel if "level" in parts else f"level+{loglevel}"


class FFmpegLog:
    """Classify, count and log the stderr lines of one pipeline's FFmpeg runs.

    Counts and the last line cover the pipeline's lifetime, every watchdog
    restart included; ``recent()`` holds the warnings and errors of the
    current run.
    """

    def __init__(
        self,
        stats: RecordingStats | None = None,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(datetime.UTC),
    ) -> None:
        """Start with nothing seen."""
        self._stats = stats
        self._monotonic = monotonic
        self._now = now
        self._lock = threading.Lock()
        self._warnings = 0
        self._errors = 0
        self._overruns = 0
        self._last_level: str | None = None
        self._last_line: str | None = None
        self._last_at: datetime.datetime | None = None
        self._recent: deque[str] = deque(maxlen=RECENT_LINES)
        self._window_start = float("-inf")
        self._logged_in_window = 0
        self._suppressed = 0

    def new_run(self) -> None:
        """Forget the lines of the previous run; the counts stay."""
        with self._lock:
            self._recent.clear()

    def feed(self, line: str) -> None:
        """Take one stderr line of FFmpeg."""
        line = line.strip()
        if not line:
            return
        match = _LEVEL.match(line)
        # A line without a level tag comes from an FFmpeg run without the
        # flag; at the default `-loglevel warning` it is a warning or worse.
        level = match["level"] if match else "warning"
        if level in _QUIET_LEVELS:
            log.debug("ffmpeg.stderr", level=level, line=line)
            return
        # Without the level tag: "[alsa @ 0x55d0] ALSA buffer xrun."
        text = line[: match.start("level") - 1] + line[match.end() :] if match else line
        lowered = text.lower()
        overrun = "xrun" in lowered or "overrun" in lowered
        with self._lock:
            if level in _ERROR_LEVELS:
                self._errors += 1
            else:
                self._warnings += 1
            if overrun:
                self._overruns += 1
            self._last_level = level
            self._last_line = text
            self._last_at = self._now()
            self._recent.append(text)
            suppressed = self._take_log_slot()
        if overrun and self._stats is not None:
            self._stats.record_overrun()
        if suppressed is None:
            return
        event = "ffmpeg.error" if level in _ERROR_LEVELS else "ffmpeg.warning"
        extra: dict[str, Any] = {"suppressed": suppressed} if suppressed else {}
        log.warning(event, level=level, line=text, overrun=overrun, **extra)

    def _take_log_slot(self) -> int | None:
        """Whether this line may be logged (lock held).

        Returns:
            ``None`` if not; otherwise the lines suppressed since the last
            logged one.
        """
        now = self._monotonic()
        if now - self._window_start >= LOG_WINDOW_S:
            self._window_start = now
            self._logged_in_window = 0
        if self._logged_in_window >= LOG_BURST:
            self._suppressed += 1
            return None
        self._logged_in_window += 1
        suppressed, self._suppressed = self._suppressed, 0
        return suppressed

    def recent(self) -> list[str]:
        """Warnings and errors of the current run, oldest first."""
        with self._lock:
            return list(self._recent)

    def snapshot(self) -> dict[str, Any]:
        """Counts and the last line, for the heartbeat."""
        with self._lock:
            return {
                "warnings": self._warnings,
                "errors": self._errors,
                "overruns": self._overruns,
                "last_level": self._last_level,
                "last_line": self._last_line,
                "last_at": self._last_at.isoformat() if self._last_at else None,
            }

    def summary(self) -> str:
        """One line for the health detail."""
        with self._lock:
            text = (
                f"ffmpeg warnings: {self._warnings}, errors: {self._errors}, "
                f"overruns: {self._overruns}"
            )
            if self._last_at is not None and self._last_line is not None:
                text += f", last {self._last_at:%Y-%m-%dT%H:%M:%SZ}: {self._last_line[:160]}"
            return text
