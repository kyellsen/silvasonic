"""Unit tests for scripts/measure_station.py — the parts that need no station."""

from __future__ import annotations

import json
import struct
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import measure_station
import numpy as np
import pytest
import soundfile as sf
from measure_station import (
    ContainerSample,
    HostSample,
    Sample,
    Segment,
    analyse_stream,
    main,
    parse_disk_stat,
    parse_key_values,
    parse_segment,
    read_journal_segments,
    scan_streams,
    summarise_containers,
    wav_audio_seconds,
    workspace_from_env_file,
)

RUN_START = 1_800_000_000.0  # 2027-01-15T08:00:00Z


def _segment(
    index: int,
    *,
    run: str = "run1",
    seq: int | None = None,
    shift: float = 0.0,
    audio_s: float | None = None,
) -> Segment:
    return Segment(
        start=RUN_START + index * 10 + shift,
        duration_s=10,
        run=run,
        seq=index if seq is None else seq,
        size=1_000_000,
        audio_s=audio_s,
    )


def _wav(seconds: float, *, rate: int = 48_000, patched: bool = True) -> bytes:
    """A mono 16-bit PCM WAV file with an INFO LIST chunk before the data."""
    data = b"\0" * round(seconds * rate) * 2
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, rate, rate * 2, 2, 16)
    tag = b"INFOISFT" + struct.pack("<I", 14) + b"Lavf61.7.100\0\0"
    info = b"LIST" + struct.pack("<I", len(tag)) + tag
    length = len(data) if patched else 0xFFFFFFFF
    body = b"WAVE" + fmt + info + b"data" + struct.pack("<I", length) + data
    return b"RIFF" + struct.pack("<I", len(body) if patched else 0xFFFFFFFF) + body


def _container(cpu_usec: int, anon_mib: float = 60.0, written: int | None = 0) -> ContainerSample:
    return ContainerSample(
        anon_mib=anon_mib, file_mib=1.0, pss_mib=None, cpu_usec=cpu_usec, written_bytes=written
    )


def _sample(t: float, **containers: ContainerSample) -> Sample:
    host = HostSample(
        load1=0.0, mem_available_mib=1000.0, cpu_busy=0, cpu_total=0, temp_c=None, throttled=None
    )
    return Sample(t=t, host=host, disk=None, containers=dict(containers))


@pytest.mark.unit
class TestReaders:
    """The kernel's text formats are parsed as the kernel writes them."""

    def test_key_values_with_and_without_colon(self) -> None:
        """memory.stat has no colon, meminfo and smaps_rollup have one and a unit."""
        assert parse_key_values("anon 1024\nfile 2048\n") == {"anon": 1024, "file": 2048}
        assert parse_key_values("Pss:          512 kB\nRss: 900 kB") == {"Pss": 512, "Rss": 900}

    def test_disk_stat_with_flush_counters(self) -> None:
        """Sectors become bytes; fields 16 and 17 are the flush counters."""
        stat = parse_disk_stat("1 0 8 5  40 3 2048 300  0 400 305  0 0 0 0  7 90")
        assert stat is not None
        assert (stat.writes, stat.written_bytes, stat.write_ms) == (40, 2048 * 512, 300)
        assert (stat.flushes, stat.flush_ms) == (7, 90)

    def test_disk_stat_of_an_old_kernel_has_no_flush_counters(self) -> None:
        """Before Linux 5.5 the line ends after the discard fields."""
        stat = parse_disk_stat("1 0 8 5  40 3 2048 300  0 400 305  0 0 0 0")
        assert stat is not None
        assert (stat.flushes, stat.flush_ms) == (0, 0)

    def test_workspace_path_from_env_file(self, tmp_path: Path) -> None:
        """The workspace is read from the station's .env."""
        env = tmp_path / ".env"
        env.write_text("FOO=1\nSILVASONIC_WORKSPACE_PATH=/srv/silvasonic/\n")
        assert workspace_from_env_file(env) == Path("/srv/silvasonic")
        assert workspace_from_env_file(tmp_path / "missing") is None


@pytest.mark.unit
class TestSegments:
    """Gaps in a stream are found from the Recorder's own file names."""

    def test_file_name_of_the_recorder(self) -> None:
        """Start, duration, run and sequence come from the name."""
        segment = parse_segment("2027-01-15T08-00-00Z_10s_a1b2_c3_00000042.wav", 960_044)
        assert segment == Segment(
            start=RUN_START, duration_s=10, run="a1b2_c3", seq=42, size=960_044
        )

    def test_unsynced_marker_and_foreign_files(self) -> None:
        """A segment named with an unsynchronised clock still counts; other files do not."""
        assert parse_segment("2027-01-15T08-00-00Z_10s_r_00000001_unsynced.wav", 1) is not None
        assert parse_segment("notes.wav", 1) is None

    def test_continuous_stream_has_no_gap(self) -> None:
        """Consecutive segments ten seconds apart are regular."""
        report = analyse_stream([_segment(i) for i in range(6)], elapsed_s=60)
        assert (report.segments, report.missing, report.restarts, report.irregular) == (6, 0, 0, 0)
        assert report.max_gap_s == 0
        assert report.gb_per_day == pytest.approx(6_000_000 / 60 * 86400 / 1e9)

    def test_missing_segment_restart_and_late_segment(self) -> None:
        """A skipped sequence number, a new run and a late start are told apart."""
        segments = [
            _segment(0),
            _segment(2),  # sequence 1 is missing
            _segment(4, run="run2", seq=0),  # the Recorder restarted
            _segment(5, run="run2", seq=1, shift=3.0),  # three seconds late
        ]
        report = analyse_stream(segments, elapsed_s=60)
        assert (report.missing, report.restarts, report.irregular) == (1, 1, 1)
        assert report.max_gap_s == 10

    def test_only_segments_of_the_run_are_counted(self, tmp_path: Path) -> None:
        """Segments that started before the measurement belong to no report."""
        stream = tmp_path / "recorder" / "ultramic-034f" / "data" / "raw"
        stream.mkdir(parents=True)
        (stream / "2027-01-15T07-59-50Z_10s_r_00000001.wav").write_bytes(b"x" * 10)
        (stream / "2027-01-15T08-00-00Z_10s_r_00000002.wav").write_bytes(b"x" * 10)
        (stream / "2027-01-15T08-00-10Z_10s_r_00000003.wav").write_bytes(b"x" * 10)

        reports = scan_streams(tmp_path, since=RUN_START, elapsed_s=20)

        assert list(reports) == ["ultramic-034f/raw"]
        assert reports["ultramic-034f/raw"].segments == 2
        assert reports["ultramic-034f/raw"].bytes_written == 20


@pytest.mark.unit
class TestLostAudio:
    """Audio the Recorder could not write in time shortens a segment; the count finds it."""

    def test_duration_comes_from_the_file_size(self, tmp_path: Path) -> None:
        """A finished file and one still being written give the same duration."""
        finished, growing = tmp_path / "a.wav", tmp_path / "b.wav"
        finished.write_bytes(_wav(10.0))
        growing.write_bytes(_wav(7.5, rate=384_000, patched=False))
        assert wav_audio_seconds(finished, finished.stat().st_size) == pytest.approx(10.0)
        assert wav_audio_seconds(growing, growing.stat().st_size) == pytest.approx(7.5)

    def test_a_file_that_is_no_wav_has_no_duration(self, tmp_path: Path) -> None:
        """Foreign bytes and a missing file give ``None``, not a number."""
        other = tmp_path / "x.wav"
        other.write_bytes(b"x" * 100)
        assert wav_audio_seconds(other, 100) is None
        assert wav_audio_seconds(tmp_path / "gone.wav", 0) is None

    def test_whole_segments_lose_nothing(self) -> None:
        """Segments a few milliseconds longer than nominal are whole."""
        report = analyse_stream([_segment(i, audio_s=10.003) for i in range(6)], elapsed_s=60)
        assert (report.short, report.lost_s, report.restart_gap_s) == (0, 0.0, 0.0)

    def test_short_segments_inside_a_run_are_lost_audio(self) -> None:
        """The pattern of a rollout that loaded images: late starts, cut segments."""
        segments = [
            _segment(0, audio_s=10.0),
            _segment(1, shift=3.0, audio_s=7.0),  # starts 3 s late, ends on the grid
            _segment(2, audio_s=10.0),
            _segment(3, shift=5.6, audio_s=4.4),  # starts 5.6 s late
            _segment(4, audio_s=10.0),
        ]
        report = analyse_stream(segments, elapsed_s=50)
        assert report.short == 2
        assert report.lost_s == pytest.approx(3.0 + 5.6)
        assert report.missing == 0

    def test_losses_under_a_second_are_counted(self) -> None:
        """Ten dropouts of 0.3 s each, with names rounded to the second as the Recorder's."""
        segments = [_segment(i, audio_s=9.7) for i in range(10)] + [_segment(10, audio_s=10.0)]
        report = analyse_stream(segments, elapsed_s=110)
        assert report.short == 10
        assert report.lost_s == pytest.approx(3.0)
        assert report.irregular == 0

    def test_a_segment_a_few_milliseconds_short_is_whole(self) -> None:
        """Below the threshold nothing counts, so jitter adds up to no loss."""
        report = analyse_stream([_segment(i, audio_s=9.98) for i in range(6)], elapsed_s=60)
        assert (report.short, report.lost_s) == (0, 0.0)

    def test_a_missing_segment_is_lost_in_full(self) -> None:
        """A sequence number without a file costs its nominal duration."""
        segments = [_segment(0, audio_s=10.0), _segment(2, audio_s=10.0), _segment(3, audio_s=10.0)]
        report = analyse_stream(segments, elapsed_s=40)
        assert (report.missing, report.short, report.lost_s) == (1, 0, 10.0)

    def test_the_cut_segment_of_a_stop_is_not_lost_audio(self) -> None:
        """A run's last segment is short because the run ended; that is a restart gap."""
        segments = [
            _segment(0, audio_s=10.0),
            _segment(1, audio_s=2.6),  # the stack stopped
            _segment(10, run="run2", seq=0, audio_s=10.0),
            _segment(11, run="run2", seq=1, audio_s=10.0),
        ]
        report = analyse_stream(segments, elapsed_s=120)
        assert (report.short, report.lost_s, report.restarts) == (0, 0.0, 1)
        assert report.restart_gap_s == pytest.approx(100 - 10 - 2.6)

    def test_the_segment_still_being_written_is_not_short(self) -> None:
        """The newest segment has no successor and is never judged."""
        report = analyse_stream([_segment(0, audio_s=10.0), _segment(1, audio_s=1.2)], elapsed_s=20)
        assert (report.short, report.lost_s) == (0, 0.0)

    def test_fragments_of_a_clock_step_are_not_lost_audio(self) -> None:
        """A clock step makes the Recorder write tiny segments and then a long one.

        The pattern of the measurement device on 2026-12-06: the clock jumped
        2.5 s after the Recorder began, seventeen segments of a few
        milliseconds followed within a second, then one of 37.6 s; the audio
        adds up to the 40 s the stretch took.
        """
        segments = [_segment(0, audio_s=2.5)]
        segments += [_segment(0, seq=i, shift=2.0, audio_s=0.006) for i in range(1, 18)]
        segments += [
            _segment(0, seq=18, shift=3.0, audio_s=37.6),
            _segment(4, seq=19, audio_s=10.0),
            _segment(5, seq=20, audio_s=10.0),
            _segment(6, seq=21, audio_s=4.0),
        ]
        report = analyse_stream(segments, elapsed_s=70)
        assert (report.lost_s, report.short, report.missing) == (0.0, 0, 0)
        assert report.fragments == 18
        assert report.fragment_offset_s == pytest.approx(40 - (2.5 + 17 * 0.006 + 37.6), abs=0.05)

    def test_a_stretch_whose_audio_falls_short_of_its_time_is_lost(self) -> None:
        """Off the grid, audio missing beyond the names' rounding still counts."""
        segments = [
            _segment(0, audio_s=10.0),
            _segment(1, shift=4.0, audio_s=6.0),  # starts 4 s late, the audio between is gone
            _segment(2, shift=1.7, audio_s=8.3),
            _segment(3, audio_s=10.0),
            _segment(4, audio_s=10.0),
        ]
        report = analyse_stream(segments, elapsed_s=50)
        assert report.lost_s == pytest.approx(4.0 + 1.7)
        assert (report.short, report.fragments) == (2, 0)

    def test_empty_files_of_a_power_loss_are_lost_audio(self) -> None:
        """Segments whose samples never reached the card hold nothing.

        A power loss leaves the files of the last half minute without data,
        while the next boot starts a new run.
        """
        segments = [_segment(i, audio_s=10.0) for i in range(3)]
        segments += [_segment(i, audio_s=None) for i in range(3, 6)]
        segments += [_segment(14, run="run2", seq=0, audio_s=10.0)]
        segments += [_segment(15, run="run2", seq=1, audio_s=10.0)]
        report = analyse_stream(segments, elapsed_s=160)
        assert (report.lost_s, report.short, report.unreadable) == (20.0, 2, 3)
        assert report.restart_gap_s == pytest.approx(140 - 50)

    def test_scan_reads_durations_from_the_files(self, tmp_path: Path) -> None:
        """The scan measures each file, so a short one shows without any log."""
        stream = tmp_path / "recorder" / "rode" / "data" / "raw"
        stream.mkdir(parents=True)
        (stream / "2027-01-15T08-00-00Z_10s_r_00000001.wav").write_bytes(_wav(10.0, rate=800))
        (stream / "2027-01-15T08-00-10Z_10s_r_00000002.wav").write_bytes(_wav(5.0, rate=800))
        (stream / "2027-01-15T08-00-20Z_10s_r_00000003.wav").write_bytes(_wav(10.0, rate=800))

        report = scan_streams(tmp_path, since=RUN_START, elapsed_s=30)["rode/raw"]

        assert (report.short, report.lost_s) == (1, 5.0)

    def test_raw_and_processed_of_one_microphone_are_two_streams(self, tmp_path: Path) -> None:
        """Both streams of a microphone lose the same seconds and are reported apart."""
        for stream_name, rate in (("raw", 3840), ("processed", 480)):
            stream = tmp_path / "recorder" / "ultramic" / "data" / stream_name
            stream.mkdir(parents=True)
            (stream / "2027-01-15T08-00-00Z_10s_r_00000001.wav").write_bytes(_wav(9.5, rate=rate))
            (stream / "2027-01-15T08-00-10Z_10s_r_00000002.wav").write_bytes(_wav(10.0, rate=rate))

        reports = scan_streams(tmp_path, since=RUN_START, elapsed_s=20)

        assert list(reports) == ["ultramic/processed", "ultramic/raw"]
        assert [r.lost_s for r in reports.values()] == [0.5, 0.5]

    def test_a_tag_that_contains_the_word_data_does_not_move_the_samples(
        self, tmp_path: Path
    ) -> None:
        """The chunks are walked, so bytes spelling ``data`` in a tag are not the data chunk."""
        tag = b"INFOICMT" + struct.pack("<I", 8) + b"metadata"
        fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, 1000, 2000, 2, 16)
        samples = b"\0" * 2000 * 3
        body = b"WAVE" + fmt + b"LIST" + struct.pack("<I", len(tag)) + tag
        body += b"data" + struct.pack("<I", len(samples)) + samples
        path = tmp_path / "tagged.wav"
        path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
        assert wav_audio_seconds(path, path.stat().st_size) == 3.0

    def test_audio_loss_mode_prints_one_line_per_stream(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """What a rollout prints as its last step."""
        stream = tmp_path / "recorder" / "rode" / "data" / "raw"
        stream.mkdir(parents=True)
        (stream / "2027-01-15T08-00-00Z_10s_r_00000001.wav").write_bytes(_wav(4.0, rate=800))
        (stream / "2027-01-15T08-00-10Z_10s_r_00000002.wav").write_bytes(_wav(10.0, rate=800))

        code = main(["--workspace", str(tmp_path), "--audio-loss-since", str(RUN_START)])

        assert code == 0
        out = capsys.readouterr().out
        assert "Stream rode/raw: 6.00 s of audio lost in 1 short and 0 missing segments" in out

    def test_audio_loss_mode_names_empty_files_and_fragments(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An empty file is counted and named; fragments are named apart from losses."""
        stream = tmp_path / "recorder" / "rode" / "data" / "raw"
        stream.mkdir(parents=True)
        names = {
            "2027-01-15T08-00-00Z_10s_r_00000001.wav": _wav(3.0, rate=800),
            "2027-01-15T08-00-03Z_10s_r_00000002.wav": _wav(0.01, rate=800),
            "2027-01-15T08-00-03Z_10s_r_00000003.wav": _wav(17.0, rate=800),
            "2027-01-15T08-00-20Z_10s_r_00000004.wav": _wav(10.0, rate=800),
            "2027-01-15T08-00-30Z_10s_r_00000005.wav": b"",
            "2027-01-15T08-00-40Z_10s_r_00000006.wav": _wav(10.0, rate=800),
        }
        for name, data in names.items():
            (stream / name).write_bytes(data)

        assert main(["--workspace", str(tmp_path), "--audio-loss-since", str(RUN_START)]) == 0

        out = capsys.readouterr().out
        assert "Stream rode/raw: 10.00 s of audio lost in 1 short and 0 missing segments" in out
        assert "1 unreadable (counted as empty)" in out
        assert "2 fragments with continuous audio (-0.0 s time minus audio)" in out

    def test_audio_loss_mode_without_segments_says_so(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A workspace without a segment since the moment is no error."""
        code = main(["--workspace", str(tmp_path), "--audio-loss-since", str(RUN_START)])
        assert code == 0
        assert capsys.readouterr().out == "No segment was written since then.\n"

    def test_audio_loss_mode_needs_a_workspace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Without ``--workspace`` and without ``.env`` beside it the mode ends with 2."""
        monkeypatch.chdir(tmp_path)
        assert main(["--audio-loss-since", str(RUN_START)]) == 2
        assert "No workspace" in capsys.readouterr().err


@pytest.mark.unit
class TestContainerSummary:
    """Counters become rates; a replaced container does not produce a negative one."""

    def test_cpu_is_a_share_of_one_core(self) -> None:
        """Half a second of CPU time in one second is 50 %."""
        samples = [
            _sample(0.0, recorder=_container(0)),
            _sample(1.0, recorder=_container(500_000)),
            _sample(2.0, recorder=_container(600_000)),
        ]
        summary = summarise_containers(samples)["recorder"]
        assert summary["cpu_percent_max"] == pytest.approx(50.0)
        assert summary["cpu_percent_mean"] == pytest.approx(30.0)

    def test_restarted_container_is_skipped_for_that_interval(self) -> None:
        """A counter that went down is a new container, not negative CPU time."""
        samples = [
            _sample(0.0, recorder=_container(900_000, written=5_000_000)),
            _sample(1.0, recorder=_container(100_000, written=1_000_000)),
            _sample(2.0, recorder=_container(200_000, written=2_000_000)),
        ]
        summary = summarise_containers(samples)["recorder"]
        assert summary["cpu_percent_mean"] == pytest.approx(10.0)
        assert summary["written_mib"] is None

    def test_memory_mean_and_peak(self) -> None:
        """Private memory is reported as mean and peak over the run."""
        samples = [
            _sample(0.0, birdnet=_container(0, anon_mib=200.0)),
            _sample(1.0, birdnet=_container(1, anon_mib=400.0)),
        ]
        summary = summarise_containers(samples)["birdnet"]
        assert summary["anon_mib_mean"] == pytest.approx(300.0)
        assert summary["anon_mib_max"] == pytest.approx(400.0)
        assert summary["pss_mib_mean"] is None


def _flac_header(seconds: float, *, rate: int = 384_000, channels: int = 1, bps: int = 16) -> bytes:
    """Build a minimal 42-byte FLAC header carrying a valid STREAMINFO metadata block."""
    total_samples = round(seconds * rate)
    packed = (
        ((rate & 0xFFFFF) << 44)
        | (((channels - 1) & 0x7) << 41)
        | (((bps - 1) & 0x1F) << 36)
        | (total_samples & ((1 << 36) - 1))
    )
    streaminfo = (
        struct.pack(">HH", 4096, 4096)
        + b"\x00\x00\x00"
        + b"\x00\x00\x00"
        + packed.to_bytes(8, "big")
        + (b"\x00" * 16)
    )
    assert len(streaminfo) == 34
    return b"fLaC" + bytes([0x80, 0x00, 0x00, 34]) + streaminfo


def _journal_line(
    *,
    stamp: str,
    started_at: str,
    duration_s: int = 10,
    run_id: str = "a1b2c3d4",
    seq: int = 0,
    raw_frames: int = 3_840_000,
    raw_rate: int = 384_000,
    raw_size: int = 240_000,
    proc_frames: int | None = 480_000,
    proc_rate: int = 48_000,
    proc_size: int = 42_000,
    frames_lost_before: int = 0,
    clock_synced: bool = True,
) -> dict[str, object]:
    """Build one segment-journal v1.0.0 entry for fabricated tests."""
    suffix = "" if clock_synced else "_unsynced"
    stem = f"{stamp}_{duration_s}s_{run_id}_{seq:08d}{suffix}"
    files: dict[str, object] = {
        "raw": {
            "name": f"{stem}.flac",
            "sample_rate_hz": raw_rate,
            "channels": 1,
            "frames": raw_frames,
            "size_bytes": raw_size,
            "sha256": "0" * 64,
        }
    }
    if proc_frames is not None:
        files["processed"] = {
            "name": f"{stem}.flac",
            "sample_rate_hz": proc_rate,
            "channels": 1,
            "frames": proc_frames,
            "size_bytes": proc_size,
            "sha256": "1" * 64,
        }
    return {
        "v": 1,
        "segment": stem,
        "run_id": run_id,
        "sequence": seq,
        "started_at": started_at,
        "clock_synced": clock_synced,
        "frames_lost_before": frames_lost_before,
        "files": files,
    }


def _write_journaled_files(ws: Path, entries: list[dict[str, object]]) -> None:
    """Create on-disk segment files matching each journal entry's declared ``size_bytes``."""
    for entry in entries:
        files = entry["files"]
        assert isinstance(files, dict)
        for stream_name, finfo in files.items():
            assert isinstance(finfo, dict)
            target = ws / "data" / stream_name / str(finfo["name"])
            target.parent.mkdir(parents=True, exist_ok=True)
            size_bytes = int(finfo["size_bytes"])
            target.write_bytes(b"\x00" * size_bytes)


@pytest.mark.unit
class TestNativeFlacAndJournal:
    """Native Rust Recorder `.flac` segments and `segment-journal` v1.0.0 support."""

    def test_parse_segment_accepts_flac_and_rejects_partial_files(self) -> None:
        """Both synced and unsynced `.flac` names parse; `.part.flac` and foreign names do not."""
        seg = parse_segment("2027-01-15T08-00-00Z_10s_a1b2c3d4_00000007.flac", 321_000)
        assert seg == Segment(start=RUN_START, duration_s=10, run="a1b2c3d4", seq=7, size=321_000)
        unsynced = parse_segment("2027-01-15T08-00-10Z_10s_a1b2c3d4_00000008_unsynced.flac", 100)
        assert unsynced is not None
        assert parse_segment("a1b2c3d4_00000007.part.flac", 100) is None
        assert parse_segment("notes.flac", 100) is None

    def test_flac_audio_seconds_reads_streaminfo_and_real_flac(self, tmp_path: Path) -> None:
        """Pure-stdlib FLAC duration reader handles fabricated headers and real FLAC files."""
        hdr = tmp_path / "hdr.flac"
        hdr.write_bytes(_flac_header(7.5, rate=384_000))
        assert measure_station.flac_audio_seconds(hdr) == pytest.approx(7.5)

        real = tmp_path / "real.flac"
        sf.write(real, np.zeros(48_000 * 2, dtype=np.int16), 48_000, format="FLAC")
        assert measure_station.flac_audio_seconds(real) == pytest.approx(2.0)

        zero_samples = tmp_path / "unfinalized.flac"
        zero_samples.write_bytes(_flac_header(0.0, rate=48_000))
        assert measure_station.flac_audio_seconds(zero_samples) is None

        bad = tmp_path / "bad.flac"
        bad.write_bytes(b"not-a-flac" * 10)
        assert measure_station.flac_audio_seconds(bad) is None
        assert measure_station.flac_audio_seconds(tmp_path / "missing.flac") is None

    def test_scan_streams_finds_unjournaled_flac_segments(self, tmp_path: Path) -> None:
        """Even without a journal, `.flac` segments are discovered and their lengths read."""
        for stream_name, rate in (("raw", 384_000), ("processed", 48_000)):
            stream = tmp_path / "recorder" / "pine-ridge-mic" / "data" / stream_name
            stream.mkdir(parents=True)
            (stream / "2027-01-15T08-00-00Z_10s_a1b2c3d4_00000000.flac").write_bytes(
                _flac_header(10.0, rate=rate)
            )
            (stream / "2027-01-15T08-00-10Z_10s_a1b2c3d4_00000001.flac").write_bytes(
                _flac_header(6.0, rate=rate)
            )
            (stream / "2027-01-15T08-00-20Z_10s_a1b2c3d4_00000002.flac").write_bytes(
                _flac_header(10.0, rate=rate)
            )

        reports = scan_streams(tmp_path, since=RUN_START, elapsed_s=30)

        assert list(reports) == ["pine-ridge-mic/processed", "pine-ridge-mic/raw"]
        for report in reports.values():
            assert (report.segments, report.short, report.missing) == (3, 1, 0)
            assert report.lost_s == pytest.approx(4.0)

    def test_scan_streams_reads_journal_for_segments_gaps_and_short_segments(
        self, tmp_path: Path
    ) -> None:
        """Journal gives exact frame lengths and capture-rate gaps for both raw and processed."""
        ws = tmp_path / "recorder" / "cedar-creek-mic"
        raw_dir = ws / "data" / "raw"
        proc_dir = ws / "data" / "processed"
        journal_dir = ws / "journal"
        raw_dir.mkdir(parents=True)
        proc_dir.mkdir(parents=True)
        journal_dir.mkdir(parents=True)

        # Seq 0: 10.0 s; Seq 1: cut short at 7.0 s by a 0.3 s xrun; Seq 2: starts at +17.3 s
        # with frames_lost_before = 115_200 (0.3 s at 384 kHz capture rate); Seq 3: 10.0 s.
        entries = [
            _journal_line(
                stamp="2027-01-15T08-00-00Z",
                started_at="2027-01-15T08:00:00.000000Z",
                seq=0,
                raw_frames=3_840_000,
                proc_frames=480_000,
            ),
            _journal_line(
                stamp="2027-01-15T08-00-10Z",
                started_at="2027-01-15T08:00:10.000000Z",
                seq=1,
                raw_frames=2_688_000,  # 7.0 s
                proc_frames=336_000,  # 7.0 s
            ),
            _journal_line(
                stamp="2027-01-15T08-00-17Z",
                started_at="2027-01-15T08:00:17.300000Z",
                seq=2,
                raw_frames=3_840_000,
                proc_frames=480_000,
                frames_lost_before=115_200,  # 0.3 s at 384 kHz
            ),
            _journal_line(
                stamp="2027-01-15T08-00-27Z",
                started_at="2027-01-15T08:00:27.300000Z",
                seq=3,
                raw_frames=3_840_000,
                proc_frames=480_000,
            ),
        ]
        # Write on-disk FLAC files matching the journal's declared size_bytes.
        for entry in entries:
            files = entry["files"]
            assert isinstance(files, dict)
            assert isinstance(files["raw"], dict) and isinstance(files["processed"], dict)
            files["raw"]["size_bytes"] = 64
            files["processed"]["size_bytes"] = 48
        _write_journaled_files(ws, entries)
        (journal_dir / "segments-2027-01-15.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8"
        )

        reports = scan_streams(tmp_path, since=RUN_START, elapsed_s=37.3)

        assert list(reports) == ["cedar-creek-mic/processed", "cedar-creek-mic/raw"]
        for key, report in reports.items():
            assert report.segments == 4, key
            assert report.short == 1, key
            assert report.missing == 0, key
            assert report.restarts == 0, key
            assert report.unreadable == 0, key
            assert report.lost_s == pytest.approx(0.3), key
            assert report.max_gap_s == pytest.approx(0.3), key

    def test_journal_boundary_gap_and_clean_split_without_loss(self, tmp_path: Path) -> None:
        """A gap between full segments counts as lost audio; a zero-loss cut is a fragment."""
        ws = tmp_path / "recorder" / "birch-hollow-mic"
        journal_dir = ws / "journal"
        journal_dir.mkdir(parents=True)

        entries = [
            _journal_line(
                stamp="2027-01-15T08-00-00Z",
                started_at="2027-01-15T08:00:00.000000Z",
                seq=0,
                raw_frames=3_840_000,
                proc_frames=None,
            ),
            # 0.4 s gap right between two full 10.0 s segments
            _journal_line(
                stamp="2027-01-15T08-00-10Z",
                started_at="2027-01-15T08:00:10.400000Z",
                seq=1,
                raw_frames=1_536_000,  # 4.0 s clean split (e.g. clock step)
                proc_frames=None,
                frames_lost_before=153_600,  # 0.4 s at 384 kHz
            ),
            # Clean continuation after the 4.0 s cut: 0 frames lost
            _journal_line(
                stamp="2027-01-15T08-00-14Z",
                started_at="2027-01-15T08:00:14.400000Z",
                seq=2,
                raw_frames=3_840_000,
                proc_frames=None,
                frames_lost_before=0,
            ),
        ]
        for entry in entries:
            files = entry["files"]
            assert isinstance(files, dict) and isinstance(files["raw"], dict)
            files["raw"]["size_bytes"] = 64
        _write_journaled_files(ws, entries)
        (journal_dir / "segments-2027-01-15.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8"
        )

        report = scan_streams(tmp_path, since=RUN_START, elapsed_s=24.4)["birch-hollow-mic/raw"]
        assert report.segments == 3
        assert report.lost_s == pytest.approx(0.4)
        assert report.short == 0
        assert report.fragments == 1
        assert report.max_gap_s == pytest.approx(0.4)

    def test_journal_ignores_truncated_tail_and_future_major_and_counts_missing_and_restart(
        self, tmp_path: Path
    ) -> None:
        """Incomplete lines and v>1 lines are skipped; skipped sequences and restarts count."""
        ws = tmp_path / "recorder" / "maple-knoll-mic"
        journal_dir = ws / "journal"
        journal_dir.mkdir(parents=True)

        valid_entries = [
            _journal_line(
                stamp="2027-01-15T08-00-00Z",
                started_at="2027-01-15T08:00:00.000000Z",
                run_id="11111111",
                seq=0,
                raw_size=64,
                proc_frames=None,
            ),
            # seq 1 missing
            _journal_line(
                stamp="2027-01-15T08-00-20Z",
                started_at="2027-01-15T08:00:20.000000Z",
                run_id="11111111",
                seq=2,
                raw_frames=1_920_000,  # 5.0 s before restart
                raw_size=64,
                proc_frames=None,
            ),
            # New run starts 8.0 s after seq 2 started -> 3.0 s restart gap
            _journal_line(
                stamp="2027-01-15T08-00-28Z",
                started_at="2027-01-15T08:00:28.000000Z",
                run_id="22222222",
                seq=0,
                raw_size=64,
                proc_frames=None,
            ),
        ]
        _write_journaled_files(ws, valid_entries)
        lines = [json.dumps(e) for e in valid_entries] + [json.dumps({"v": 2, "segment": "future"})]
        # Append a truncated line without trailing newline (simulating a power cut).
        text = "\n".join(lines) + '\n{"v":1,"segment":"truncated'
        (journal_dir / "segments-2027-01-15.jsonl").write_text(text, encoding="utf-8")

        report = scan_streams(tmp_path, since=RUN_START, elapsed_s=38.0)["maple-knoll-mic/raw"]
        assert (report.segments, report.missing, report.restarts) == (3, 1, 1)
        assert report.lost_s == pytest.approx(10.0)
        assert report.restart_gap_s == pytest.approx(3.0)

    def test_mixed_wav_to_native_flac_cutover_reports_switch_gap(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A workspace with legacy `.wav` history beside new journaled `.flac` counts both."""
        ws = tmp_path / "recorder" / "alder-grove-mic"
        raw_dir = ws / "data" / "raw"
        journal_dir = ws / "journal"
        raw_dir.mkdir(parents=True)
        journal_dir.mkdir(parents=True)

        # Legacy WAV run ends with a 10 s segment at 08:00:00Z.
        (raw_dir / "2027-01-15T08-00-00Z_10s_oldrun01_00000001.wav").write_bytes(
            _wav(10.0, rate=800)
        )
        # Native FLAC run begins 15 s after the WAV segment started -> 5.0 s switch gap.
        flac_payload = _flac_header(10.0)
        flac_entry = _journal_line(
            stamp="2027-01-15T08-00-15Z",
            started_at="2027-01-15T08:00:15.000000Z",
            run_id="newrun02",
            seq=0,
            raw_size=len(flac_payload),
            proc_frames=None,
        )
        (raw_dir / f"{flac_entry['segment']}.flac").write_bytes(flac_payload)
        (journal_dir / "segments-2027-01-15.jsonl").write_text(
            json.dumps(flac_entry) + "\n", encoding="utf-8"
        )

        code = main(["--workspace", str(tmp_path), "--audio-loss-since", str(RUN_START)])
        assert code == 0
        out = capsys.readouterr().out
        assert (
            "Stream alder-grove-mic/raw: 0.00 s of audio lost in 0 short and 0 missing segments"
            " · 5.0 s without audio across 1 restarts · 2 segments" in out
        )

    @pytest.mark.parametrize(
        "present_seqs",
        [
            pytest.param((0, 3), id="middle-two-deleted"),
            pytest.param((0, 1), id="tail-two-deleted"),
            pytest.param((), id="all-four-deleted"),
        ],
    )
    def test_journaled_segments_missing_on_disk_are_counted_as_lost_audio(
        self, tmp_path: Path, present_seqs: tuple[int, ...]
    ) -> None:
        """Directory existence is truth: journaled segments missing from disk count as lost."""
        ws = tmp_path / "recorder" / "spruce-bend-mic"
        raw_dir = ws / "data" / "raw"
        journal_dir = ws / "journal"
        raw_dir.mkdir(parents=True)
        journal_dir.mkdir(parents=True)

        entries = [
            _journal_line(
                stamp=f"2027-01-15T08-00-{seq * 10:02d}Z",
                started_at=f"2027-01-15T08:00:{seq * 10:02d}.000000Z",
                seq=seq,
                raw_size=1000,
                proc_frames=None,
            )
            for seq in range(4)
        ]
        for seq in present_seqs:
            stem = entries[seq]["segment"]
            (raw_dir / f"{stem}.flac").write_bytes(b"x" * 1000)
        (journal_dir / "segments-2027-01-15.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8"
        )

        report = scan_streams(tmp_path, since=RUN_START, elapsed_s=40.0)["spruce-bend-mic/raw"]
        expected_missing = 4 - len(present_seqs)
        assert report.segments == len(present_seqs)
        assert report.missing == expected_missing
        assert report.lost_s == pytest.approx(expected_missing * 10.0)
        assert report.bytes_written == len(present_seqs) * 1000

    def test_journaled_segments_empty_or_truncated_on_disk_are_unreadable_and_lost(
        self, tmp_path: Path
    ) -> None:
        """Journaled files that are empty or size-mismatched on disk never count as held audio."""
        # Case A: four journaled segments, all four files on disk are 0 bytes.
        ws_empty = tmp_path / "empty" / "recorder" / "hazel-ridge-mic"
        raw_empty = ws_empty / "data" / "raw"
        j_empty = ws_empty / "journal"
        raw_empty.mkdir(parents=True)
        j_empty.mkdir(parents=True)

        entries = [
            _journal_line(
                stamp=f"2027-01-15T08-00-{seq * 10:02d}Z",
                started_at=f"2027-01-15T08:00:{seq * 10:02d}.000000Z",
                seq=seq,
                raw_size=1000,
                proc_frames=None,
            )
            for seq in range(4)
        ]
        for entry in entries:
            (raw_empty / f"{entry['segment']}.flac").write_bytes(b"")
        (j_empty / "segments-2027-01-15.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8"
        )

        rep_empty = scan_streams(tmp_path / "empty", since=RUN_START, elapsed_s=40.0)[
            "hazel-ridge-mic/raw"
        ]
        assert rep_empty.segments == 4
        assert rep_empty.unreadable == 4
        assert rep_empty.short == 3
        assert rep_empty.lost_s == pytest.approx(30.0)
        assert rep_empty.bytes_written == 0

        # Case B: seq 1 truncated to a 42-byte header (size != journal size_bytes=1000).
        ws_trunc = tmp_path / "trunc" / "recorder" / "willow-fork-mic"
        raw_trunc = ws_trunc / "data" / "raw"
        j_trunc = ws_trunc / "journal"
        raw_trunc.mkdir(parents=True)
        j_trunc.mkdir(parents=True)

        hdr42 = _flac_header(10.0)
        for seq, entry in enumerate(entries):
            payload = hdr42 if seq == 1 else b"x" * 1000
            (raw_trunc / f"{entry['segment']}.flac").write_bytes(payload)
        (j_trunc / "segments-2027-01-15.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8"
        )

        rep_trunc = scan_streams(tmp_path / "trunc", since=RUN_START, elapsed_s=40.0)[
            "willow-fork-mic/raw"
        ]
        assert rep_trunc.segments == 4
        assert rep_trunc.unreadable == 1
        assert rep_trunc.short == 1
        assert rep_trunc.lost_s == pytest.approx(10.0)
        assert rep_trunc.bytes_written == 3000 + len(hdr42)

    def test_journal_skips_undecodable_bytes_without_crashing(self, tmp_path: Path) -> None:
        """Corrupt non-UTF-8 bytes in an unfsynced journal line are skipped, not fatal."""
        ws = tmp_path / "recorder" / "larch-cove-mic"
        journal_dir = ws / "journal"
        journal_dir.mkdir(parents=True)

        entries = [
            _journal_line(
                stamp="2027-01-15T08-00-00Z",
                started_at="2027-01-15T08:00:00.000000Z",
                seq=0,
                raw_size=64,
                proc_frames=None,
            ),
            _journal_line(
                stamp="2027-01-15T08-00-10Z",
                started_at="2027-01-15T08:00:10.000000Z",
                seq=1,
                raw_size=64,
                proc_frames=None,
            ),
        ]
        _write_journaled_files(ws, entries)
        raw_bytes = (
            (json.dumps(entries[0]) + "\n").encode("utf-8")
            + b"\xff\xfe\x80not-valid-utf8\n"
            + (json.dumps(entries[1]) + "\n").encode("utf-8")
        )
        (journal_dir / "segments-2027-01-15.jsonl").write_bytes(raw_bytes)

        report = scan_streams(tmp_path, since=RUN_START, elapsed_s=20.0)["larch-cove-mic/raw"]
        assert (report.segments, report.missing, report.unreadable) == (2, 0, 0)
        assert report.lost_s == pytest.approx(0.0)

    def test_journal_skips_past_day_files_before_since(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Daily journal files older than the UTC day of ``since`` are never opened."""
        ws = tmp_path / "recorder" / "aspen-mesa-mic"
        journal_dir = ws / "journal"
        journal_dir.mkdir(parents=True)

        old_entry = _journal_line(
            stamp="2027-01-10T08-00-00Z",
            started_at="2027-01-10T08:00:00.000000Z",
            seq=0,
            raw_size=64,
            proc_frames=None,
        )
        cur_entry = _journal_line(
            stamp="2027-01-15T08-00-00Z",
            started_at="2027-01-15T08:00:00.000000Z",
            seq=0,
            raw_size=64,
            proc_frames=None,
        )
        _write_journaled_files(ws, [old_entry, cur_entry])
        old_jpath = journal_dir / "segments-2027-01-10.jsonl"
        cur_jpath = journal_dir / "segments-2027-01-15.jsonl"
        old_jpath.write_text(json.dumps(old_entry) + "\n", encoding="utf-8")
        cur_jpath.write_text(json.dumps(cur_entry) + "\n", encoding="utf-8")

        opened_journals: list[str] = []
        real_open = Path.open

        def _tracking_open(self_path: Path, *args: Any, **kwargs: Any) -> Any:
            if self_path.suffix == ".jsonl":
                opened_journals.append(self_path.name)
            return real_open(self_path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", _tracking_open)

        report = scan_streams(tmp_path, since=RUN_START, elapsed_s=10.0)["aspen-mesa-mic/raw"]
        assert report.segments == 1
        assert opened_journals == ["segments-2027-01-15.jsonl"]

    def test_journal_unrecorded_hole_with_zero_frames_lost_counts_as_lost_audio(
        self, tmp_path: Path
    ) -> None:
        """Review 2 F2: an unrecorded >2.5 s timeline hole with frames_lost_before=0 counts."""
        # Case A: 10 s segments at 0, 10, 80, 90 s (60 s hole, frames_lost_before=0).
        ws_a = tmp_path / "case-a" / "recorder" / "hemlock-gap-mic"
        (ws_a / "journal").mkdir(parents=True)
        entries_a = [
            _journal_line(
                stamp="2027-01-15T08-00-00Z",
                started_at="2027-01-15T08:00:00.000000Z",
                seq=0,
                raw_size=64,
                proc_frames=None,
            ),
            _journal_line(
                stamp="2027-01-15T08-00-10Z",
                started_at="2027-01-15T08:00:10.000000Z",
                seq=1,
                raw_size=64,
                proc_frames=None,
            ),
            _journal_line(
                stamp="2027-01-15T08-01-20Z",
                started_at="2027-01-15T08:01:20.000000Z",
                seq=2,
                raw_size=64,
                proc_frames=None,
                frames_lost_before=0,
            ),
            _journal_line(
                stamp="2027-01-15T08-01-30Z",
                started_at="2027-01-15T08:01:30.000000Z",
                seq=3,
                raw_size=64,
                proc_frames=None,
            ),
        ]
        _write_journaled_files(ws_a, entries_a)
        (ws_a / "journal" / "segments-2027-01-15.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries_a), encoding="utf-8"
        )
        rep_a = scan_streams(tmp_path / "case-a", since=RUN_START, elapsed_s=100.0)[
            "hemlock-gap-mic/raw"
        ]
        assert rep_a.lost_s == pytest.approx(60.0)
        assert rep_a.irregular == 1
        assert rep_a.max_gap_s == pytest.approx(60.0)
        assert (rep_a.short, rep_a.fragments) == (0, 0)

        # Case B: same timestamps, seq=1 only 4 s long -> 66 s lost, 1 short, 0 fragments.
        ws_b = tmp_path / "case-b" / "recorder" / "hemlock-short-mic"
        (ws_b / "journal").mkdir(parents=True)
        entries_b = [
            entries_a[0],
            _journal_line(
                stamp="2027-01-15T08-00-10Z",
                started_at="2027-01-15T08:00:10.000000Z",
                seq=1,
                raw_frames=4 * 384_000,
                raw_size=64,
                proc_frames=None,
            ),
            entries_a[2],
            entries_a[3],
        ]
        _write_journaled_files(ws_b, entries_b)
        (ws_b / "journal" / "segments-2027-01-15.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries_b), encoding="utf-8"
        )
        rep_b = scan_streams(tmp_path / "case-b", since=RUN_START, elapsed_s=100.0)[
            "hemlock-short-mic/raw"
        ]
        assert rep_b.lost_s == pytest.approx(66.0)
        assert rep_b.irregular == 1
        assert rep_b.short == 1
        assert rep_b.fragments == 0
        assert rep_b.max_gap_s == pytest.approx(66.0)

        # Case C: ordinary 2.0 s clock reanchor (within 2.5 s tolerance) is NOT loss.
        ws_c = tmp_path / "case-c" / "recorder" / "hemlock-drift-mic"
        (ws_c / "journal").mkdir(parents=True)
        entries_c = [
            _journal_line(
                stamp="2027-01-15T08-00-00Z",
                started_at="2027-01-15T08:00:00.000000Z",
                seq=0,
                raw_size=64,
                proc_frames=None,
            ),
            _journal_line(
                stamp="2027-01-15T08-00-12Z",
                started_at="2027-01-15T08:00:12.000000Z",
                seq=1,
                raw_size=64,
                proc_frames=None,
                frames_lost_before=0,
            ),
            _journal_line(
                stamp="2027-01-15T08-00-22Z",
                started_at="2027-01-15T08:00:22.000000Z",
                seq=2,
                raw_size=64,
                proc_frames=None,
                frames_lost_before=0,
            ),
        ]
        _write_journaled_files(ws_c, entries_c)
        (ws_c / "journal" / "segments-2027-01-15.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries_c), encoding="utf-8"
        )
        rep_c = scan_streams(tmp_path / "case-c", since=RUN_START, elapsed_s=32.0)[
            "hemlock-drift-mic/raw"
        ]
        assert rep_c.lost_s == pytest.approx(0.0)
        assert rep_c.irregular == 0

    def test_r2_f6_journal_refuses_valid_v2_line_and_unterminated_valid_json(
        self, tmp_path: Path
    ) -> None:
        """Review 2 F6: valid-shape v>1 lines and complete JSON lacking newline are ignored."""
        # 1. Fully valid journal entry except v=2 must be refused by the version check alone.
        ws_v2 = tmp_path / "v2" / "recorder" / "cedar-v2-mic"
        (ws_v2 / "journal").mkdir(parents=True)
        entry_v2 = _journal_line(
            stamp="2027-01-15T08-00-00Z",
            started_at="2027-01-15T08:00:00.000000Z",
            seq=0,
            raw_size=64,
            proc_frames=None,
        )
        entry_v2["v"] = 2
        (ws_v2 / "journal" / "segments-2027-01-15.jsonl").write_text(
            json.dumps(entry_v2) + "\n", encoding="utf-8"
        )
        assert measure_station.read_journal_segments(ws_v2) == {}

        # 2. Complete, syntactically valid v=1 JSON entry missing trailing '\n' must be ignored.
        ws_nonl = tmp_path / "nonl" / "recorder" / "cedar-nonl-mic"
        (ws_nonl / "journal").mkdir(parents=True)
        entry_v1 = _journal_line(
            stamp="2027-01-15T08-00-00Z",
            started_at="2027-01-15T08:00:00.000000Z",
            seq=0,
            raw_size=64,
            proc_frames=None,
        )
        (ws_nonl / "journal" / "segments-2027-01-15.jsonl").write_text(
            json.dumps(entry_v1), encoding="utf-8"
        )
        assert measure_station.read_journal_segments(ws_nonl) == {}

    def test_r2_f6_journal_large_gap_marks_irregular_and_first_segment_gap_counts(
        self, tmp_path: Path
    ) -> None:
        """Review 2 F6: >1.5 s journaled gap increments irregular; gap on first segment counts."""
        # 1. Journaled 2.0 s gap (> SEGMENT_TOLERANCE_S=1.5) matching wall clock sets irregular=1.
        ws_irr = tmp_path / "irr" / "recorder" / "fir-irr-mic"
        (ws_irr / "journal").mkdir(parents=True)
        entries_irr = [
            _journal_line(
                stamp="2027-01-15T08-00-00Z",
                started_at="2027-01-15T08:00:00.000000Z",
                seq=0,
                raw_size=64,
                proc_frames=None,
            ),
            _journal_line(
                stamp="2027-01-15T08-00-12Z",
                started_at="2027-01-15T08:00:12.000000Z",
                seq=1,
                raw_size=64,
                proc_frames=None,
                frames_lost_before=2 * 384_000,  # 2.0 s at 384 kHz
            ),
        ]
        _write_journaled_files(ws_irr, entries_irr)
        (ws_irr / "journal" / "segments-2027-01-15.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries_irr), encoding="utf-8"
        )
        rep_irr = scan_streams(tmp_path / "irr", since=RUN_START, elapsed_s=22.0)["fir-irr-mic/raw"]
        assert rep_irr.lost_s == pytest.approx(2.0)
        assert rep_irr.max_gap_s == pytest.approx(2.0)
        assert rep_irr.irregular == 1

        # 2. First segment in the window carrying frames_lost_before=0.5 s counts toward lost_s.
        ws_first = tmp_path / "first" / "recorder" / "fir-first-mic"
        (ws_first / "journal").mkdir(parents=True)
        entries_first = [
            _journal_line(
                stamp="2027-01-15T08-00-00Z",
                started_at="2027-01-15T08:00:00.000000Z",
                seq=5,
                raw_size=64,
                proc_frames=None,
                frames_lost_before=192_000,  # 0.5 s at 384 kHz
            ),
            _journal_line(
                stamp="2027-01-15T08-00-10Z",
                started_at="2027-01-15T08:00:10.000000Z",
                seq=6,
                raw_size=64,
                proc_frames=None,
                frames_lost_before=0,
            ),
        ]
        _write_journaled_files(ws_first, entries_first)
        (ws_first / "journal" / "segments-2027-01-15.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries_first), encoding="utf-8"
        )
        rep_first = scan_streams(tmp_path / "first", since=RUN_START, elapsed_s=20.0)[
            "fir-first-mic/raw"
        ]
        assert rep_first.lost_s == pytest.approx(0.5)
        assert rep_first.max_gap_s == pytest.approx(0.5)

    def test_backward_clock_jump_168s_with_reanchor_reads_as_one_gap_not_seven_restarts(
        self, tmp_path: Path
    ) -> None:
        """R3/R4: 168 s backward jump with clock_reanchor reports 1 restart and true 33.4 s gap."""
        ws = tmp_path / "recorder" / "pi5-powercut-mic"
        (ws / "journal").mkdir(parents=True)

        entries: list[dict[str, object]] = []
        # Run A: 14 segments (seq 102..115), 22:28:41.560 .. 22:31:01.560 UTC
        t_a0 = datetime(2026, 12, 17, 22, 28, 41, 560_000, tzinfo=UTC)
        for i in range(14):
            dt = datetime.fromtimestamp(t_a0.timestamp() + i * 10.0, tz=UTC)
            entries.append(
                _journal_line(
                    stamp=dt.strftime("%Y-%m-%dT%H-%M-%SZ"),
                    started_at=dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    run_id="46207b52",
                    seq=102 + i,
                    raw_size=64,
                    proc_frames=None,
                    clock_synced=True,
                )
            )

        # Power cut (~33.43 s gap). Run B boots 167.876 s behind real UTC:
        # seq 0..2 unsynced at 22:28:47.114 / :57.114 / 22:29:07.114 (overlapping Run A!)
        t_b0_raw = datetime(2026, 12, 17, 22, 28, 47, 114_000, tzinfo=UTC)
        for seq in range(3):
            dt = datetime.fromtimestamp(t_b0_raw.timestamp() + seq * 10.0, tz=UTC)
            entries.append(
                _journal_line(
                    stamp=dt.strftime("%Y-%m-%dT%H-%M-%SZ"),
                    started_at=dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    run_id="145e560c",
                    seq=seq,
                    raw_size=64,
                    proc_frames=None,
                    clock_synced=False,
                )
            )

        # NTP syncs at seq 3 -> 22:32:04.990 with clock_reanchor offset_s = 167.876
        t_b3 = datetime(2026, 12, 17, 22, 32, 4, 990_000, tzinfo=UTC)
        for offset_idx in range(3):
            seq = 3 + offset_idx
            dt = datetime.fromtimestamp(t_b3.timestamp() + offset_idx * 10.0, tz=UTC)
            line = _journal_line(
                stamp=dt.strftime("%Y-%m-%dT%H-%M-%SZ"),
                started_at=dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                run_id="145e560c",
                seq=seq,
                raw_size=64,
                proc_frames=None,
                clock_synced=True,
            )
            if seq == 3:
                line["clock_reanchor"] = {
                    "run_id": "145e560c",
                    "at_sequence": 3,
                    "offset_s": 167.876,
                }
            entries.append(line)

        _write_journaled_files(ws, entries)
        (ws / "journal" / "segments-2026-12-17.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8"
        )

        # Window covering both runs
        since_all = datetime(2026, 12, 17, 22, 28, 0, tzinfo=UTC).timestamp()
        report = scan_streams(tmp_path, since=since_all, elapsed_s=300.0)["pi5-powercut-mic/raw"]
        assert report.segments == 20
        assert report.restarts == 1
        assert report.restart_gap_s == pytest.approx(33.4, abs=0.1)
        assert report.lost_s == pytest.approx(0.0)
        assert report.irregular == 0
        assert report.missing == 0

        # Window starting at 22:30:00 (after raw unsynced 22:28:47, before corrected 22:31:34.99):
        # corrected unsynced segments must STILL be included!
        since_mid = datetime(2026, 12, 17, 22, 30, 0, tzinfo=UTC).timestamp()
        report_mid = scan_streams(tmp_path, since=since_mid, elapsed_s=180.0)[
            "pi5-powercut-mic/raw"
        ]
        assert report_mid.restarts == 1
        assert report_mid.restart_gap_s == pytest.approx(33.4, abs=0.1)
        assert report_mid.lost_s == pytest.approx(0.0)
        assert report_mid.missing == 0

    def test_backward_clock_jump_168s_without_reanchor_still_one_restart(
        self, tmp_path: Path
    ) -> None:
        """An old v1.0.0 journal with a 168 s backward jump never interleaves into 7 restarts."""
        ws = tmp_path / "recorder" / "pi5-legacy-mic"
        (ws / "journal").mkdir(parents=True)

        entries: list[dict[str, object]] = []
        t_a0 = datetime(2026, 12, 17, 22, 28, 41, 560_000, tzinfo=UTC)
        for i in range(14):
            dt = datetime.fromtimestamp(t_a0.timestamp() + i * 10.0, tz=UTC)
            entries.append(
                _journal_line(
                    stamp=dt.strftime("%Y-%m-%dT%H-%M-%SZ"),
                    started_at=dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    run_id="46207b52",
                    seq=102 + i,
                    raw_size=64,
                    proc_frames=None,
                    clock_synced=True,
                )
            )
        t_b0_raw = datetime(2026, 12, 17, 22, 28, 47, 114_000, tzinfo=UTC)
        for seq in range(3):
            dt = datetime.fromtimestamp(t_b0_raw.timestamp() + seq * 10.0, tz=UTC)
            entries.append(
                _journal_line(
                    stamp=dt.strftime("%Y-%m-%dT%H-%M-%SZ"),
                    started_at=dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    run_id="145e560c",
                    seq=seq,
                    raw_size=64,
                    proc_frames=None,
                    clock_synced=False,
                )
            )
        t_b3 = datetime(2026, 12, 17, 22, 32, 4, 990_000, tzinfo=UTC)
        for offset_idx in range(2):
            seq = 3 + offset_idx
            dt = datetime.fromtimestamp(t_b3.timestamp() + offset_idx * 10.0, tz=UTC)
            entries.append(
                _journal_line(
                    stamp=dt.strftime("%Y-%m-%dT%H-%M-%SZ"),
                    started_at=dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    run_id="145e560c",
                    seq=seq,
                    raw_size=64,
                    proc_frames=None,
                    clock_synced=True,
                )
            )

        _write_journaled_files(ws, entries)
        (ws / "journal" / "segments-2026-12-17.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8"
        )

        since_all = datetime(2026, 12, 17, 22, 28, 0, tzinfo=UTC).timestamp()
        report = scan_streams(tmp_path, since=since_all, elapsed_s=300.0)["pi5-legacy-mic/raw"]
        assert report.restarts == 1
        assert report.restart_gap_s == pytest.approx(33.4, abs=0.1)
        assert report.lost_s == pytest.approx(0.0)

    def test_reanchor_overlapping_prior_run_is_rejected_by_measure_station(
        self, tmp_path: Path
    ) -> None:
        """An offset that overlaps another run is rejected here just as the Indexer rejects it."""
        ws = tmp_path / "recorder" / "pi5-overlap-mic"
        (ws / "journal").mkdir(parents=True)

        entries: list[dict[str, object]] = [
            _journal_line(
                stamp="2026-12-17T22-30-51Z",
                started_at="2026-12-17T22:30:51.560000Z",
                run_id="46207b52",
                seq=115,
                raw_size=64,
                proc_frames=None,
                clock_synced=True,
            ),
            _journal_line(
                stamp="2026-12-17T22-28-47Z",
                started_at="2026-12-17T22:28:47.000000Z",
                run_id="bad0beef",
                seq=0,
                raw_size=64,
                proc_frames=None,
                clock_synced=False,
            ),
            _journal_line(
                stamp="2026-12-17T22-28-57Z",
                started_at="2026-12-17T22:28:57.000000Z",
                run_id="bad0beef",
                seq=1,
                raw_size=64,
                proc_frames=None,
                clock_synced=False,
            ),
        ]
        line_b2 = _journal_line(
            stamp="2026-12-17T22-31-07Z",
            started_at="2026-12-17T22:31:07.000000Z",
            run_id="bad0beef",
            seq=2,
            raw_size=64,
            proc_frames=None,
            clock_synced=True,
        )
        # +120.0 s shifts seq 0 to 22:30:47..22:30:57, overlapping Run A (22:30:51.56..22:31:01.56)
        line_b2["clock_reanchor"] = {
            "run_id": "bad0beef",
            "at_sequence": 2,
            "offset_s": 120.0,
        }
        entries.append(line_b2)

        _write_journaled_files(ws, entries)
        (ws / "journal" / "segments-2026-12-17.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8"
        )

        segs = read_journal_segments(ws)
        seq0_name = "2026-12-17T22-28-47Z_10s_bad0beef_00000000_unsynced.flac"
        assert segs[("raw", seq0_name)].start == pytest.approx(
            datetime(2026, 12, 17, 22, 28, 47, tzinfo=UTC).timestamp(), abs=1e-3
        )

        since_all = datetime(2026, 12, 17, 22, 28, 0, tzinfo=UTC).timestamp()
        report = scan_streams(tmp_path, since=since_all, elapsed_s=300.0)["pi5-overlap-mic/raw"]
        assert report.restarts == 1

    @pytest.mark.parametrize(("ppm_key", "at_seq"), [("178", 20), ("178", 50), ("-178", 20)])
    def test_reanchor_accepts_rate_tracked_fixture_starts(
        self, tmp_path: Path, ppm_key: str, at_seq: int
    ) -> None:
        """Rate-tracked starts from the shared Recorder fixture pass measure_station's guard."""
        fixture_path = (
            Path(__file__).resolve().parents[2]
            / "tests"
            / "fixtures"
            / "clk1_r10_starts_178ppm.json"
        )
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        origin_us: int = fixture["wall_origin_us"]
        offsets_us: list[int] = fixture["runs"][ppm_key][: at_seq + 5]
        lag_s = 167.876
        run_id = "c1a00001"
        ws = tmp_path / "recorder" / f"mic-rate-{ppm_key}-{at_seq}"
        (ws / "journal").mkdir(parents=True)

        entries: list[dict[str, object]] = []
        for seq, off_us in enumerate(offsets_us):
            true_s = (origin_us + off_us) / 1_000_000.0
            synced = seq >= at_seq
            recorded_s = true_s if synced else true_s - lag_s
            dt = datetime.fromtimestamp(recorded_s, tz=UTC)
            entry = _journal_line(
                stamp=dt.strftime("%Y-%m-%dT%H-%M-%SZ"),
                started_at=dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                duration_s=10,
                run_id=run_id,
                seq=seq,
                raw_frames=3_840_000,
                raw_rate=384_000,
                raw_size=64,
                proc_frames=None,
                clock_synced=synced,
            )
            if seq == at_seq:
                entry["clock_reanchor"] = {
                    "run_id": run_id,
                    "at_sequence": at_seq,
                    "offset_s": lag_s,
                }
            entries.append(entry)

        _write_journaled_files(ws, entries)
        day = datetime.fromtimestamp(origin_us / 1_000_000.0, tz=UTC).strftime("%Y-%m-%d")
        (ws / "journal" / f"segments-{day}.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8"
        )

        segs = read_journal_segments(ws)
        by_seq = {seg.seq: seg for (stream, _), seg in segs.items() if stream == "raw"}
        for seq in range(at_seq):
            expected_s = (origin_us + offsets_us[seq]) / 1_000_000.0
            assert by_seq[seq].start == pytest.approx(expected_s, abs=1e-4)

    def test_reanchor_scales_same_run_overlap_tolerance_and_rejects_excess(
        self, tmp_path: Path
    ) -> None:
        """Same-run tolerance scales as max(20 ms, 2 ms/s); larger overlaps are rejected."""
        base_ts = datetime(2026, 12, 17, 22, 0, 0, tzinfo=UTC).timestamp()
        lag_s = 120.0

        def _run_case(name: str, dur_s: int, overlap_s: float) -> float:
            ws = tmp_path / "recorder" / name
            (ws / "journal").mkdir(parents=True)
            t0_unsynced = base_ts - lag_s
            t1_synced = base_ts + dur_s - overlap_s
            dt0 = datetime.fromtimestamp(t0_unsynced, tz=UTC)
            dt1 = datetime.fromtimestamp(t1_synced, tz=UTC)
            run_id = "c1a00002"
            e0 = _journal_line(
                stamp=dt0.strftime("%Y-%m-%dT%H-%M-%SZ"),
                started_at=dt0.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                duration_s=dur_s,
                run_id=run_id,
                seq=0,
                raw_frames=dur_s * 48_000,
                raw_rate=48_000,
                raw_size=64,
                proc_frames=None,
                clock_synced=False,
            )
            e1 = _journal_line(
                stamp=dt1.strftime("%Y-%m-%dT%H-%M-%SZ"),
                started_at=dt1.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                duration_s=dur_s,
                run_id=run_id,
                seq=1,
                raw_frames=dur_s * 48_000,
                raw_rate=48_000,
                raw_size=64,
                proc_frames=None,
                clock_synced=True,
            )
            e1["clock_reanchor"] = {"run_id": run_id, "at_sequence": 1, "offset_s": lag_s}
            _write_journaled_files(ws, [e0, e1])
            (ws / "journal" / "segments-2026-12-17.jsonl").write_text(
                "".join(json.dumps(e) + "\n" for e in (e0, e1)), encoding="utf-8"
            )
            segs = read_journal_segments(ws)
            by_seq = {seg.seq: seg for (stream, _), seg in segs.items() if stream == "raw"}
            return by_seq[0].start

        # 120 s segment at +178 ppm (21.36 ms overlap <= 240 ms scaled bound): accepted.
        assert _run_case("ok-120s", 120, 0.02136) == pytest.approx(base_ts, abs=1e-4)
        # 120 s segment with 300 ms overlap (> 240 ms scaled bound): rejected (stays unsynced).
        assert _run_case("bad-120s", 120, 0.300) == pytest.approx(base_ts - lag_s, abs=1e-4)
        # 10 s segment with 25 ms overlap (> 20 ms floor): rejected (stays unsynced).
        assert _run_case("bad-10s", 10, 0.025) == pytest.approx(base_ts - lag_s, abs=1e-4)
