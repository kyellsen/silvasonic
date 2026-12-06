"""What FFmpeg says on its stderr: classified, counted and logged at its level.

FFmpeg runs with the ``level`` log flag, so each line carries its level:
``[alsa @ 0x55d0] [warning] ALSA buffer xrun.``, and with the ``repeat``
flag: the ffmpeg tool otherwise prints a line that repeats the one before
it only once and counts the rest into "Last message repeated N times",
printed when a different line comes (libavutil's ``AV_LOG_SKIP_REPEATED``).
That fits rc.1, where three losses left one counted line (2026-12-06).  A
summary line from a run without the flag still counts N more of its line.

Warnings and errors go to the log at warning level, at most ``LOG_BURST``
lines per ``LOG_WINDOW_S`` (the rest are counted and the next logged line
says how many), and into the state the heartbeat and the health detail
show: counts, the last line and its time.  An overrun (``xrun``/``overrun``)
is lost input audio and is counted on its own as well.

One warning says nothing about the recording and is logged at info level
only, neither counted nor kept as the last line: the input's
``Guessed Channel Layout``.  FFmpeg 7.1 prints it once per start for every
input that names its channel count but not their layout, which every ALSA
device does (``libavdevice/alsa_dec.c``) and so does a WAV file.  Only
7.1's wording is matched, the FFmpeg of the Recorder image; 6.1 words it
``Guessed Channel Layout for Input Stream #0.0 : mono`` and still counts.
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
_REPEATED = re.compile(r"^Last message repeated (?P<times>\d+) times?$")
_ERROR_LEVELS = frozenset({"error", "fatal", "panic"})
_QUIET_LEVELS = frozenset({"trace", "debug", "verbose", "info"})
#: Warnings that say nothing about the recording, matched on the text
#: without its level tag: ``[aist#0:0/pcm_s16le @ 0x55d6] Guessed Channel Layout: mono``.
_KNOWN_WARNINGS = (
    re.compile(r"^\[aist#\d+:\d+/[\w-]+(?: @ 0x[0-9a-f]+)?\] Guessed Channel Layout: [\w. ()+-]+$"),
)

#: Lines of warning level or worse logged per window; the rest are counted.
LOG_BURST = 10
LOG_WINDOW_S = 60.0
#: Lines kept for ``recent()`` (health and the watchdog's diagnosis).
RECENT_LINES = 100
#: Characters of a line kept for the log, ``recent()`` and the heartbeat's
#: ``last_line``: FFmpeg's stderr has no length limit, the status files the
#: API reads stop at 64 KiB.
MAX_LINE_CHARS = 400


def shorten(text: str) -> str:
    """``text``, cut to :data:`MAX_LINE_CHARS` with a marker that says how much is missing."""
    if len(text) <= MAX_LINE_CHARS:
        return text
    cut = len(text) - MAX_LINE_CHARS
    return f"{text[:MAX_LINE_CHARS]}… [+{cut} chars]"


def with_log_flags(loglevel: str) -> str:
    """Return FFmpeg's ``-loglevel`` value with the ``repeat`` and ``level`` flags set."""
    *flags, level = loglevel.split("+")
    for flag in ("level", "repeat"):
        if flag not in flags:
            flags.insert(0, flag)
    return "+".join([*flags, level])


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
        self._last_overrun = False
        # "Last message repeated" repeats the line printed before it, which
        # may be one that is not counted.
        self._last_counted = False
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
        repeated = _REPEATED.match(line)
        if repeated is not None:
            self._feed_repeats(int(repeated["times"]))
            return
        match = _LEVEL.match(line)
        # A line without a level tag comes from an FFmpeg run without the
        # flag; at the default `-loglevel warning` it is a warning or worse.
        level = match["level"] if match else "warning"
        if level in _QUIET_LEVELS:
            with self._lock:
                self._last_counted = False
            log.debug("ffmpeg.stderr", level=level, line=line)
            return
        # Without the level tag: "[alsa @ 0x55d0] ALSA buffer xrun."
        text = line[: match.start("level") - 1] + line[match.end() :] if match else line
        if level == "warning" and any(known.match(text) for known in _KNOWN_WARNINGS):
            with self._lock:
                self._last_counted = False
            log.info("ffmpeg.known_warning", level=level, line=shorten(text))
            return
        lowered = text.lower()
        overrun = "xrun" in lowered or "overrun" in lowered
        text = shorten(text)  # classified on the whole line, kept shortened
        with self._lock:
            if level in _ERROR_LEVELS:
                self._errors += 1
            else:
                self._warnings += 1
            if overrun:
                self._overruns += 1
            self._last_level = level
            self._last_line = text
            self._last_overrun = overrun
            self._last_counted = True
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

    def _feed_repeats(self, times: int) -> None:
        """Count ``times`` more of the last line, which FFmpeg did not print again."""
        with self._lock:
            level, text, overrun = self._last_level, self._last_line, self._last_overrun
            if level is None or text is None or not self._last_counted:
                return
            if level in _ERROR_LEVELS:
                self._errors += times
            else:
                self._warnings += times
            if overrun:
                self._overruns += times
            self._last_at = self._now()
            suppressed = self._take_log_slot()
        if overrun and self._stats is not None:
            for _ in range(times):
                self._stats.record_overrun()
        if suppressed is None:
            return
        event = "ffmpeg.error" if level in _ERROR_LEVELS else "ffmpeg.warning"
        extra: dict[str, Any] = {"suppressed": suppressed} if suppressed else {}
        log.warning(event, level=level, line=text, overrun=overrun, repeated=times, **extra)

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
