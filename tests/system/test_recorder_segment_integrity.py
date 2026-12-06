"""System test: the Recorder image cuts a continuous stream into valid segments.

The integration tests of the pipeline run the host's FFmpeg. This test runs
the FFmpeg the Recorder image ships, through the Recorder service itself,
with the synthetic source (``SILVASONIC_RECORDER_MOCK_SOURCE``) at the
Ultramic's 384 kHz and its 12 dB gain, and stops it the way Podman does
(SIGTERM). What a base-image or FFmpeg upgrade must not change:

*   No sample is lost or doubled at a segment boundary, in either stream:
    the segments put back together equal FFmpeg's own uncut rendering of the
    same source, made with the same binary.
*   Each segment holds one segment of audio, give or take one packet.
*   The raw stream keeps the capture rate, the processed stream is 48 kHz,
    both 16-bit mono PCM in a finalised WAV header, the last segment too.
*   Both streams name a segment alike, the sequence has no hole, and the
    names' start times follow each other by the segment length.
*   The image's FFmpeg takes the Recorder's command line as it is: the
    packet filter, the output queues and the log flags (overrun finding,
    2026-12-06), with one run, no FFmpeg error and no restart.
"""

from __future__ import annotations

import datetime
import itertools
import json
import re
import subprocess
import wave
from pathlib import Path

import pytest

from ._system_helpers import (
    PODMAN_CLI_TIMEOUT_S,
    podman_logs,
    podman_run,
    podman_stop_rm,
    wait_until,
)
from .conftest import PODMAN_SOCKET, RECORDER_IMAGE, SOCKET_AVAILABLE, require_recorder_image

pytestmark = [
    pytest.mark.system,
    pytest.mark.skipif(
        not SOCKET_AVAILABLE,
        reason=f"Podman socket not found at {PODMAN_SOCKET}",
    ),
]

CAPTURE_RATE = 384_000
PROCESSED_RATE = 48_000
SEGMENT_S = 2
GAIN_DB = 12.0
SEGMENTS_BEFORE_STOP = 4

# The source the Recorder's mock mode reads, as built by FFmpegConfig.
SINE = f"sine=frequency=440:sample_rate={CAPTURE_RATE}:duration=86400"

# A segment ends at the first packet past its boundary; the Recorder regroups
# its input into packets of 10 ms (``PACKET_S``) before the outputs.
RAW_TOLERANCE_FRAMES = CAPTURE_RATE // 100
PROCESSED_TOLERANCE_FRAMES = PROCESSED_RATE // 100 + 1
# The resampler holds a few samples back until the stream ends; at the stop
# they close the last processed segment, in the uncut rendering they follow
# later audio.  Compared up to that tail only.
RESAMPLER_TAIL_FRAMES = 256

_NAME = re.compile(
    r"^(?P<stamp>\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z)_(?P<dur>\d+)s_"
    r"(?P<run_id>[0-9a-f]{8})_(?P<seq>\d{8})\.wav$"
)


def _runtime_config() -> str:
    return json.dumps(
        {
            "audio": {"sample_rate_hz": CAPTURE_RATE, "channels": 1, "sample_format": "S16LE"},
            "processing": {"gain_db": GAIN_DB},
            "stream": {
                "raw_enabled": True,
                "processed_enabled": True,
                "segment_duration_s": SEGMENT_S,
            },
        }
    )


def _data_chunk(path: Path) -> tuple[int, int]:
    """Return offset and declared size of a WAV file's data chunk."""
    raw = path.read_bytes()
    assert raw[:4] == b"RIFF" and raw[8:12] == b"WAVE", f"{path.name} is no RIFF/WAVE file"
    offset = 12
    while offset + 8 <= len(raw):
        size = int.from_bytes(raw[offset + 4 : offset + 8], "little")
        if raw[offset : offset + 4] == b"data":
            return offset + 8, size
        offset += 8 + size + (size & 1)
    raise AssertionError(f"{path.name} has no data chunk")


def _read_segment(path: Path, rate: int) -> bytes:
    """Check one segment's format and header, return its PCM payload."""
    offset, declared = _data_chunk(path)
    payload = path.stat().st_size - offset
    assert declared == payload, (
        f"{path.name}: header declares {declared} bytes, file holds {payload} "
        "(header not finalised)"
    )
    with wave.open(str(path), "rb") as wav:
        assert wav.getframerate() == rate, f"{path.name}: {wav.getframerate()} Hz"
        assert wav.getnchannels() == 1, f"{path.name}: {wav.getnchannels()} channels"
        assert wav.getsampwidth() == 2, f"{path.name}: {wav.getsampwidth() * 8} bit"
        assert wav.getcomptype() == "NONE"
        frames = wav.readframes(wav.getnframes())
    assert len(frames) == declared
    return frames


def _render_uncut(seconds: float, output_options: list[str]) -> bytes:
    """Render the mock source without segmenting, with the image's FFmpeg."""
    result = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "--entrypoint",
            "ffmpeg",
            RECORDER_IMAGE,
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            SINE,
            "-t",
            f"{seconds:.3f}",
            *output_options,
            "-c:a",
            "pcm_s16le",
            "-f",
            "s16le",
            "-",
        ],
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result.stdout


def _exit_code(name: str) -> int:
    result = subprocess.run(
        ["podman", "inspect", "--format", "{{.State.ExitCode}}", name],
        capture_output=True,
        text=True,
        timeout=PODMAN_CLI_TIMEOUT_S,
    )
    return int(result.stdout.strip())


class TestRecorderSegmentIntegrity:
    """Segments of the Recorder image, cut from the synthetic source."""

    @pytest.mark.timeout(180)
    def test_segments_are_gapless_exact_and_finalised(
        self,
        system_network: str,
        tmp_path: Path,
        run_id: str,
    ) -> None:
        """Run, SIGTERM, then check every segment of both streams."""
        require_recorder_image()
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True)
        workspace.chmod(0o777)
        raw_dir = workspace / "data" / "raw"
        processed_dir = workspace / "data" / "processed"
        name = f"silvasonic-recorder-segments-{run_id}"

        env = {
            "SILVASONIC_RECORDER_DEVICE": "hw:99,0",
            "SILVASONIC_RECORDER_MOCK_SOURCE": "true",
            "SILVASONIC_RECORDER_WORKSPACE": "/app/workspace",
            "SILVASONIC_RECORDER_CONFIG_JSON": _runtime_config(),
            # No Redis in this test: heartbeats fail quietly (ADR-0019).
            "SILVASONIC_REDIS_URL": "redis://redis:6379/0",
        }
        started = datetime.datetime.now(datetime.UTC)
        try:
            podman_run(
                name,
                RECORDER_IMAGE,
                env=env,
                volumes=[f"{workspace}:/app/workspace:z"],
                network=system_network,
            )
            wait_until(
                f"{SEGMENTS_BEFORE_STOP} promoted raw segments",
                lambda: len(list(raw_dir.glob("*.wav"))) >= SEGMENTS_BEFORE_STOP,
                timeout=SEGMENT_S * SEGMENTS_BEFORE_STOP + 30,
                poll_interval=0.5,
            )
            stop = subprocess.run(
                ["podman", "stop", "--time", "20", name],
                capture_output=True,
                text=True,
                timeout=20 + PODMAN_CLI_TIMEOUT_S,
            )
            assert stop.returncode == 0, stop.stderr
            logs = podman_logs(name)
            exit_code = _exit_code(name)
        finally:
            podman_stop_rm(name)

        assert exit_code == 0, f"Recorder did not shut down cleanly ({exit_code}):\n{logs}"
        # FFmpeg 7.1 of the image takes the overrun options (one run, no error).
        starts = [line for line in logs.splitlines() if "pipeline.starting" in line]
        assert len(starts) == 1, f"FFmpeg started {len(starts)} times:\n{logs}"
        for option in ("asetnsamples=n=3840:p=0", "-thread_queue_size 2000", "repeat+level+"):
            assert option in starts[0], f"{option!r} not in the command line: {starts[0]}"
        assert "ffmpeg.error" not in logs, logs
        for stream in ("raw", "processed"):
            left = list((workspace / ".buffer" / stream).glob("*"))
            assert left == [], f".buffer/{stream} not emptied at the stop: {left}"

        raw = sorted(raw_dir.glob("*.wav"))
        processed = sorted(processed_dir.glob("*.wav"))
        assert [p.name for p in raw] == [p.name for p in processed], (
            "both streams must name each segment alike"
        )
        assert len(raw) > SEGMENTS_BEFORE_STOP, "the stop must promote the open segment"

        unnamed = [p.name for p in raw if _NAME.match(p.name) is None]
        assert unnamed == [], f"segments named outside the scheme: {unnamed}"
        matches = [m for p in raw if (m := _NAME.match(p.name))]
        assert len({m["run_id"] for m in matches}) == 1, "one run, one run id"
        assert [int(m["seq"]) for m in matches] == list(range(len(raw))), "holes in the sequence"
        assert all(int(m["dur"]) == SEGMENT_S for m in matches)

        raw_frames = [_read_segment(p, CAPTURE_RATE) for p in raw]
        processed_frames = [_read_segment(p, PROCESSED_RATE) for p in processed]

        # Every segment but the last holds one segment of audio.
        for path, frames in zip(raw[:-1], raw_frames[:-1], strict=True):
            count = len(frames) // 2
            assert abs(count - SEGMENT_S * CAPTURE_RATE) <= RAW_TOLERANCE_FRAMES, (
                f"{path.name}: {count} frames"
            )
        for path, frames in zip(processed[:-1], processed_frames[:-1], strict=True):
            count = len(frames) // 2
            assert abs(count - SEGMENT_S * PROCESSED_RATE) <= PROCESSED_TOLERANCE_FRAMES, (
                f"{path.name}: {count} frames"
            )
        assert len(raw_frames[-1]) > 0 and len(processed_frames[-1]) > 0

        # Put together, the segments are the uncut stream: nothing lost or doubled.
        raw_joined = b"".join(raw_frames)
        processed_joined = b"".join(processed_frames)
        seconds = len(raw_joined) / 2 / CAPTURE_RATE + 1
        uncut_raw = _render_uncut(seconds, [])
        assert raw_joined == uncut_raw[: len(raw_joined)], "raw stream differs from uncut source"
        uncut_processed = _render_uncut(
            seconds, ["-af", f"volume={GAIN_DB}dB", "-ar", str(PROCESSED_RATE)]
        )
        compared = len(processed_joined) - 2 * RESAMPLER_TAIL_FRAMES
        assert compared > 0
        assert processed_joined[:compared] == uncut_processed[:compared], (
            "processed stream differs from the uncut, resampled source"
        )
        assert abs(len(processed_joined) / 2 - len(raw_joined) / 2 / 8) <= RESAMPLER_TAIL_FRAMES

        # Names carry each segment's start: after the start of the container,
        # one segment length apart (rounded to the second).
        stamps = [
            datetime.datetime.strptime(m["stamp"], "%Y-%m-%dT%H-%M-%SZ").replace(
                tzinfo=datetime.UTC
            )
            for m in matches
        ]
        assert stamps[0] >= started.replace(microsecond=0) - datetime.timedelta(seconds=1)
        assert stamps[0] - started < datetime.timedelta(seconds=30)
        for earlier, later in itertools.pairwise(stamps):
            gap = (later - earlier).total_seconds()
            assert SEGMENT_S - 1 <= gap <= SEGMENT_S + 1, f"start times {earlier} → {later}"
