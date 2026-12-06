"""Unit tests for silvasonic.recorder.ffmpeg_log: FFmpeg's stderr, classified and counted."""

from __future__ import annotations

import datetime
from unittest.mock import MagicMock, patch

import pytest
from silvasonic.recorder import ffmpeg_log
from silvasonic.recorder.ffmpeg_log import (
    LOG_BURST,
    LOG_WINDOW_S,
    MAX_LINE_CHARS,
    FFmpegLog,
    with_log_flags,
)

_AT = datetime.datetime(2026, 12, 6, 13, 22, 19, tzinfo=datetime.UTC)


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


@pytest.mark.unit
class TestLevelFlag:
    def test_the_flags_are_added_once(self) -> None:
        assert with_log_flags("warning") == "repeat+level+warning"
        assert with_log_flags("level+warning") == "repeat+level+warning"
        assert with_log_flags("repeat+level+info") == "repeat+level+info"


@pytest.mark.unit
class TestRepeats:
    """A collapsed repeat still counts (rc.1: every xrun after the first went unseen)."""

    def test_a_summary_line_counts_its_repeats(self) -> None:
        stats = MagicMock()
        seen = FFmpegLog(stats, now=lambda: _AT)

        with patch.object(ffmpeg_log, "log") as log:
            seen.feed("[alsa @ 0x55d0] [warning] ALSA buffer xrun.")
            seen.feed("    Last message repeated 2 times")

        snapshot = seen.snapshot()
        assert (snapshot["warnings"], snapshot["overruns"]) == (3, 3)
        assert stats.record_overrun.call_count == 3
        assert log.warning.call_args.kwargs["repeated"] == 2
        assert snapshot["last_line"] == "[alsa @ 0x55d0] ALSA buffer xrun."

    def test_a_summary_line_counts_an_error_as_error(self) -> None:
        seen = FFmpegLog()
        seen.feed("[out#0 @ 0x1] [error] Error writing trailer")
        seen.feed("Last message repeated 1 times")
        assert (seen.snapshot()["errors"], seen.snapshot()["overruns"]) == (2, 0)

    def test_a_summary_line_without_a_line_before_counts_nothing(self) -> None:
        seen = FFmpegLog()
        seen.feed("    Last message repeated 4 times")
        assert seen.snapshot()["warnings"] == seen.snapshot()["errors"] == 0


@pytest.mark.unit
class TestClassification:
    """Each line counts by the level FFmpeg gave it (overrun finding, 2026-12-06)."""

    def test_an_xrun_is_a_logged_warning_and_an_overrun(self) -> None:
        stats = MagicMock()
        seen = FFmpegLog(stats, now=lambda: _AT)

        with patch.object(ffmpeg_log, "log") as log:
            seen.feed("[alsa @ 0x55d0] [warning] ALSA buffer xrun.\n")

        log.warning.assert_called_once_with(
            "ffmpeg.warning",
            level="warning",
            line="[alsa @ 0x55d0] ALSA buffer xrun.",
            overrun=True,
        )
        stats.record_overrun.assert_called_once_with()
        assert seen.snapshot() == {
            "warnings": 1,
            "errors": 0,
            "overruns": 1,
            "last_level": "warning",
            "last_line": "[alsa @ 0x55d0] ALSA buffer xrun.",
            "last_at": "2026-12-06T13:22:19+00:00",
        }
        assert seen.summary() == (
            "ffmpeg warnings: 1, errors: 0, overruns: 1, "
            "last 2026-12-06T13:22:19Z: [alsa @ 0x55d0] ALSA buffer xrun."
        )

    @pytest.mark.parametrize("level", ["error", "fatal", "panic"])
    def test_errors_are_counted_as_errors(self, level: str) -> None:
        seen = FFmpegLog()
        with patch.object(ffmpeg_log, "log") as log:
            seen.feed(f"[{level}] Error writing trailer: No space left on device")

        assert seen.snapshot()["errors"] == 1
        assert log.warning.call_args.args[0] == "ffmpeg.error"

    def test_quieter_lines_stay_at_debug(self) -> None:
        seen = FFmpegLog()
        with patch.object(ffmpeg_log, "log") as log:
            seen.feed("[info] Stream mapping:")
            seen.feed("   ")

        log.warning.assert_not_called()
        assert seen.snapshot()["warnings"] == 0
        assert seen.recent() == []

    def test_a_line_without_a_level_counts_as_a_warning(self) -> None:
        seen = FFmpegLog()
        with patch.object(ffmpeg_log, "log"):
            seen.feed("Guessed Channel Layout: mono")
        assert seen.snapshot()["warnings"] == 1


@pytest.mark.unit
class TestKnownWarnings:
    """The input's guessed channel layout is no finding (gate run 35, rc.2: warnings=1)."""

    # Printed by the FFmpeg 7.1.6 of the Recorder image for the mock's WAV file;
    # an ALSA input prints the same with its own codec, e.g. pcm_s24le.
    REAL = "[aist#0:0/pcm_s16le @ 0x55d63e0c4ec0] [warning] Guessed Channel Layout: mono"

    @pytest.mark.parametrize(
        "line",
        [
            REAL,
            "[aist#0:0/pcm_s24le @ 0x5f1a] [warning] Guessed Channel Layout: stereo",
            "[aist#1:0/pcm_s32le] [warning] Guessed Channel Layout: 5.1(side)",
        ],
    )
    def test_it_is_logged_at_info_and_not_counted(self, line: str) -> None:
        seen = FFmpegLog(now=lambda: _AT)
        with patch.object(ffmpeg_log, "log") as log:
            seen.feed(line)
            seen.feed("Last message repeated 3 times")  # repeats the known line

        log.warning.assert_not_called()
        assert log.info.call_args.args[0] == "ffmpeg.known_warning"
        assert seen.snapshot() == {
            "warnings": 0,
            "errors": 0,
            "overruns": 0,
            "last_level": None,
            "last_line": None,
            "last_at": None,
        }
        assert seen.recent() == []

    @pytest.mark.parametrize(
        "line",
        [
            # An output stream's, not the input's
            "[aost#0:0/pcm_s16le @ 0x55d6] [warning] Guessed Channel Layout: mono",
            # Another component
            "[alsa @ 0x55d6] [warning] Guessed Channel Layout: mono",
            # The same words with more after them
            "[aist#0:0/pcm_s16le @ 0x55d6] [warning] Guessed Channel Layout: mono; corrupt",
            # The same line at error level
            "[aist#0:0/pcm_s16le @ 0x55d6] [error] Guessed Channel Layout: mono",
            # Another warning of the input
            "[aist#0:0/pcm_s16le @ 0x55d6] [warning] Guessed Channel Layout for input failed",
        ],
    )
    def test_a_similar_line_still_counts(self, line: str) -> None:
        seen = FFmpegLog()
        with patch.object(ffmpeg_log, "log") as log:
            seen.feed(line)

        assert seen.snapshot()["warnings"] + seen.snapshot()["errors"] == 1
        assert log.warning.called

    def test_a_repeat_after_it_does_not_count_the_line_before(self) -> None:
        seen = FFmpegLog()
        with patch.object(ffmpeg_log, "log"):
            seen.feed("[alsa @ 0x1] [warning] ALSA buffer xrun.")
            seen.feed(self.REAL)
            seen.feed("Last message repeated 2 times")
        assert (seen.snapshot()["warnings"], seen.snapshot()["overruns"]) == (1, 1)
        assert seen.snapshot()["last_line"] == "[alsa @ 0x1] ALSA buffer xrun."


@pytest.mark.unit
class TestLongLines:
    """FFmpeg's stderr has no length limit; the heartbeat's status file has (64 KiB)."""

    def test_a_long_line_is_kept_shortened_and_marked(self) -> None:
        seen = FFmpegLog()
        tail = "x" * 100_000
        with patch.object(ffmpeg_log, "log") as log:
            seen.feed(f"[out#0 @ 0x1] [error] Error writing {tail}")

        kept = seen.snapshot()["last_line"]
        cut = len("[out#0 @ 0x1] Error writing ") + len(tail) - MAX_LINE_CHARS
        assert kept == f"[out#0 @ 0x1] Error writing {tail}"[:MAX_LINE_CHARS] + f"… [+{cut} chars]"
        assert seen.recent() == [kept]
        assert log.warning.call_args.kwargs["line"] == kept
        assert seen.snapshot()["errors"] == 1

    def test_a_line_at_the_limit_is_kept_whole(self) -> None:
        seen = FFmpegLog()
        line = "y" * MAX_LINE_CHARS
        with patch.object(ffmpeg_log, "log"):
            seen.feed(f"[warning] {line}")
        assert seen.snapshot()["last_line"] == line

    def test_an_overrun_is_seen_beyond_the_cut(self) -> None:
        seen = FFmpegLog()
        with patch.object(ffmpeg_log, "log"):
            seen.feed("[alsa @ 0x1] [warning] " + "z" * 1000 + " ALSA buffer xrun.")
        assert seen.snapshot()["overruns"] == 1

    def test_a_repeat_counts_the_shortened_line(self) -> None:
        seen = FFmpegLog()
        with patch.object(ffmpeg_log, "log"):
            seen.feed("[warning] " + "w" * 1000)
            seen.feed("Last message repeated 2 times")
        assert seen.snapshot()["warnings"] == 3
        assert len(seen.snapshot()["last_line"]) < MAX_LINE_CHARS + 20


@pytest.mark.unit
class TestThrottle:
    """A flood is counted in full and logged in bursts."""

    def test_lines_beyond_a_burst_are_counted_and_named_later(self) -> None:
        clock = _Clock()
        seen = FFmpegLog(monotonic=clock)

        with patch.object(ffmpeg_log, "log") as log:
            for _ in range(LOG_BURST + 5):
                seen.feed("[warning] ALSA buffer xrun.")
            clock.t = LOG_WINDOW_S
            seen.feed("[warning] ALSA buffer xrun.")

        calls = log.warning.call_args_list
        assert len(calls) == LOG_BURST + 1
        assert calls[-1].kwargs["suppressed"] == 5
        assert "suppressed" not in calls[0].kwargs
        assert seen.snapshot()["overruns"] == LOG_BURST + 6


@pytest.mark.unit
class TestRuns:
    def test_a_new_run_keeps_the_counts_and_drops_its_lines(self) -> None:
        seen = FFmpegLog()
        with patch.object(ffmpeg_log, "log"):
            seen.feed("[warning] one")
            seen.new_run()
            seen.feed("[warning] two")

        assert seen.recent() == ["two"]
        assert seen.snapshot()["warnings"] == 2
        assert seen.snapshot()["last_line"] == "two"
