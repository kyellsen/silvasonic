"""System test: the Recorder image cuts a continuous stream into valid FLAC segments.

Runs the native Rust Recorder binary inside the Recorder container image
(ADR-0051) with the synthetic source (``SILVASONIC_RECORDER_MOCK_SOURCE``) at
the UltraMic's 384 kHz and 12 dB gain, and stops it with SIGTERM. Verifies:

*   No sample is lost or doubled at a segment boundary in either stream:
    the concatenated raw PCM matches the exact deterministic 440 Hz sine, and
    the concatenated processed PCM matches an uncut +12 dB gain and libsoxr HQ
    48 kHz resampling of the raw stream across every segment boundary.
*   Every non-final segment holds the exact nominal frame count.
*   The raw stream keeps 384 kHz, the processed stream is 48 kHz, both 16-bit
    mono lossless FLAC with finalised STREAMINFO headers.
*   Both streams name each segment alike, the sequence has no hole, timestamps
    advance by the segment length, `.buffer/` is empty after SIGTERM, and the
    Rust JSON logs report zero errors and zero overruns.
"""

from __future__ import annotations

import datetime
import itertools
import json
import math
import re
import subprocess
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
import soxr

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
    pytest.mark.skip(
        reason=(
            "blocked on rc2: expects the Rust Recorder binary instead of the "
            "Python/FFmpeg Recorder container"
        )
    ),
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
RESAMPLER_TAIL_FRAMES = 256
# Allowable per-sample difference against the uncut Python libsoxr HQ reference
# (accounts only for tie-breaking between Rust `.round()` and NumPy `rint()`).
PROCESSED_MAX_DIFF_LSB = 2

_NAME = re.compile(
    r"^(?P<stamp>\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z)_(?P<dur>\d+)s_"
    r"(?P<run_id>[0-9a-f]{8})_(?P<seq>\d{8})\.flac$"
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


def _read_flac_i16(path: Path, expected_rate: int) -> np.ndarray:
    """Verify FLAC metadata and return decoded int16 mono samples."""
    info = sf.info(str(path))
    assert info.format == "FLAC", f"{path.name}: format={info.format}"
    assert info.subtype == "PCM_16", f"{path.name}: subtype={info.subtype}"
    assert info.samplerate == expected_rate, f"{path.name}: {info.samplerate} Hz"
    assert info.channels == 1, f"{path.name}: {info.channels} channels"
    assert info.frames > 0, f"{path.name}: empty FLAC"
    data, sr = sf.read(str(path), dtype="int16")
    assert sr == expected_rate
    assert len(data) == info.frames
    return data


def _render_processed_reference(raw_samples: np.ndarray) -> np.ndarray:
    """Apply the profile gain and uncut libsoxr HQ resample to the raw stream."""
    scale = np.float32((1.0 / 32768.0) * (10.0 ** (GAIN_DB / 20.0)))
    scaled = raw_samples.astype(np.float32) * scale
    resampled = soxr.resample(scaled, CAPTURE_RATE, PROCESSED_RATE, quality="HQ")
    return np.clip(np.rint(resampled * 32768.0), -32768, 32767).astype(np.int16)


def _assert_clean_rust_logs(logs: str) -> None:
    """Verify the Rust recorder logged no errors, overruns, or XRUNs."""
    for line in logs.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        entry = json.loads(stripped)
        assert entry.get("level") != "error", f"Unexpected error log: {line}"
        assert entry.get("event") not in {"ring.overrun", "capture.xrun"}, (
            f"Unexpected overrun/XRUN event: {line}"
        )
        for counter in ("overruns", "total_overruns", "interval_overruns", "dropped_samples"):
            if counter in entry:
                assert entry[counter] == 0, f"Non-zero {counter} in log: {line}"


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
        """Run, SIGTERM, then check every FLAC segment of both streams."""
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
                lambda: len(list(raw_dir.glob("*.flac"))) >= SEGMENTS_BEFORE_STOP,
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
        starts = [line for line in logs.splitlines() if "pipeline.starting" in line]
        assert len(starts) == 1, f"Pipeline started {len(starts)} times:\n{logs}"
        assert '"engine":"rust"' in starts[0] or '"engine": "rust"' in starts[0], starts[0]
        _assert_clean_rust_logs(logs)
        for stream in ("raw", "processed"):
            left = list((workspace / ".buffer" / stream).glob("*"))
            assert left == [], f".buffer/{stream} not emptied at the stop: {left}"

        raw = sorted(raw_dir.glob("*.flac"))
        processed = sorted(processed_dir.glob("*.flac"))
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

        raw_arrays = [_read_flac_i16(p, CAPTURE_RATE) for p in raw]
        proc_arrays = [_read_flac_i16(p, PROCESSED_RATE) for p in processed]

        # Every non-final segment holds the exact nominal frame count.
        for path, arr in zip(raw[:-1], raw_arrays[:-1], strict=True):
            assert len(arr) == SEGMENT_S * CAPTURE_RATE, f"{path.name}: {len(arr)} frames"
        for path, arr in zip(processed[:-1], proc_arrays[:-1], strict=True):
            assert len(arr) == SEGMENT_S * PROCESSED_RATE, f"{path.name}: {len(arr)} frames"
        assert len(raw_arrays[-1]) > 0 and len(proc_arrays[-1]) > 0

        # Concatenated raw stream must be bit-exact against the deterministic 440 Hz sine.
        raw_joined = np.concatenate(raw_arrays)
        idx = np.arange(len(raw_joined), dtype=np.float64)
        expected = np.rint(np.sin(2.0 * math.pi * 440.0 * idx / CAPTURE_RATE) * (0.25 * 32767.0))
        assert np.array_equal(raw_joined, expected.astype(np.int16)), (
            "raw FLAC stream differs from exact uncut source"
        )

        # Processed stream must match an uncut +12 dB gain + libsoxr HQ 48 kHz
        # reference across every segment boundary, ignoring only the filter tail.
        proc_joined = np.concatenate(proc_arrays)
        assert abs(len(proc_joined) - len(raw_joined) / 8) <= RESAMPLER_TAIL_FRAMES
        uncut_processed = _render_processed_reference(raw_joined)
        compared = min(len(proc_joined), len(uncut_processed)) - RESAMPLER_TAIL_FRAMES
        assert compared > RESAMPLER_TAIL_FRAMES, (
            f"processed stream too short to compare ({len(proc_joined)} frames)"
        )
        diff = np.abs(
            proc_joined[RESAMPLER_TAIL_FRAMES:compared].astype(np.int32)
            - uncut_processed[RESAMPLER_TAIL_FRAMES:compared].astype(np.int32)
        )
        assert int(diff.max()) <= PROCESSED_MAX_DIFF_LSB, (
            f"processed FLAC stream differs from uncut gain+resample reference "
            f"(max_diff={int(diff.max())} LSB, mean={float(diff.mean()):.4f})"
        )

        # Names carry each segment's start: monotonic by exact segment length.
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
            assert SEGMENT_S - 1 <= gap <= SEGMENT_S + 1, f"start times {earlier} -> {later}"
