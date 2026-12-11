"""System test: the native Rust Recorder binary cuts a continuous stream into valid FLAC segments.

Runs the native Rust Recorder binary (``silvasonic-recorder run``, ADR-0042 /
ADR-0051) with a Controller-format config file, synthetic sysfs root, and mock
source (``SILVASONIC_RECORDER_TEST_MOCK_SOURCE=1``) at the UltraMic's 384 kHz
and +12 dB gain, and stops it with ``SIGTERM``. Verifies:

*   No sample is lost or doubled at a segment boundary in either stream:
    the concatenated raw PCM matches the exact deterministic 440 Hz sine, and
    the concatenated processed PCM matches an uncut +12 dB gain and libsoxr HQ
    48 kHz resampling of the raw stream across every segment boundary.
*   Every non-final segment holds the exact nominal frame count.
*   The raw stream keeps 384 kHz, the processed stream is 48 kHz, both 16-bit
    mono lossless FLAC with finalised STREAMINFO headers passing ``flac -t``
    and ``silvasonic-recorder verify --config``.
*   Both streams name each segment alike, the sequence has no hole, timestamps
    advance by the segment length, ``.buffer/`` is empty after ``SIGTERM``,
    the segment journal matches every promoted file, and the Rust JSON logs
    report zero errors and zero overruns.
"""

from __future__ import annotations

import datetime
import itertools
import json
import math
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile as sf
import soxr
from silvasonic.test_utils.recorder_binary import (
    NativeRecorderProcess,
    parse_json_log_events,
)

from ._hw_helpers import verify_flac_integrity
from ._system_helpers import wait_until

pytestmark = [
    pytest.mark.system,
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
    r"(?P<run_id>[0-9a-f]{8})_(?P<seq>\d{8})(?:_unsynced)?\.flac$"
)


def _read_flac_i16(path: Path, expected_rate: int) -> np.ndarray:
    """Verify FLAC metadata, MD5 integrity, and return decoded int16 mono samples."""
    verify_flac_integrity(path)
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


def _assert_clean_rust_logs(stdout_text: str) -> None:
    """Verify the Rust Recorder logged no errors, overruns, or XRUNs."""
    events = parse_json_log_events(stdout_text)
    assert events, f"Expected structured JSON log events on stdout, got:\n{stdout_text}"
    for entry in events:
        assert entry.get("level") != "error", f"Unexpected error log: {entry}"
        assert entry.get("event") not in {"ring.overrun", "capture.xrun"}, (
            f"Unexpected overrun/XRUN event: {entry}"
        )
        for counter in ("overruns", "total_overruns", "interval_overruns", "dropped_samples"):
            if counter in entry:
                assert entry[counter] == 0, f"Non-zero {counter} in log: {entry}"


class TestRecorderSegmentIntegrity:
    """Segments of the native Rust Recorder binary, cut from the synthetic source."""

    @pytest.mark.timeout(120)
    def test_segments_are_gapless_exact_and_finalised(
        self,
        native_recorder: Callable[..., NativeRecorderProcess],
        run_id: str,
    ) -> None:
        """Run native binary, SIGTERM, then verify every FLAC segment of both streams."""
        instance_id = f"0869-0389-SEG{run_id.upper()}"
        started = datetime.datetime.now(datetime.UTC)
        recorder = native_recorder(
            instance_id=instance_id,
            workspace_name=f"ultramic-seg-{run_id}",
            serial=f"SEG{run_id.upper()}",
            sample_rate_hz=CAPTURE_RATE,
            channels=1,
            gain_db=GAIN_DB,
            processed_enabled=True,
            segment_duration_s=SEGMENT_S,
            output_format="flac",
            fast_mock=False,
        )

        recorder.wait_for_state("recording", timeout=15.0)
        wait_until(
            f"{SEGMENTS_BEFORE_STOP} promoted raw segments",
            lambda: len(list(recorder.raw_dir.glob("*.flac"))) >= SEGMENTS_BEFORE_STOP,
            timeout=SEGMENT_S * SEGMENTS_BEFORE_STOP + 30,
            poll_interval=0.25,
        )
        exit_code = recorder.stop(timeout=20.0)
        stdout = recorder.stdout_text()
        logs = recorder.logs()

        assert exit_code == 0, f"Recorder did not shut down cleanly ({exit_code}):\n{logs}"
        events = parse_json_log_events(stdout)
        starts = [e for e in events if e.get("event") == "pipeline.starting"]
        assert len(starts) == 1, f"Pipeline started {len(starts)} times:\n{logs}"
        assert starts[0].get("engine") == "rust", starts[0]
        _assert_clean_rust_logs(stdout)

        for stream in ("raw", "processed"):
            buf_dir = recorder.workspace_dir / ".buffer" / stream
            left = list(buf_dir.glob("*")) if buf_dir.exists() else []
            assert left == [], f".buffer/{stream} not emptied at the stop: {left}"

        raw = sorted(recorder.raw_dir.glob("*.flac"))
        processed = sorted(recorder.processed_dir.glob("*.flac"))
        assert [p.name for p in raw] == [p.name for p in processed], (
            "both streams must name each segment alike"
        )
        assert len(raw) >= SEGMENTS_BEFORE_STOP, "must have at least SEGMENTS_BEFORE_STOP segments"

        unnamed = [p.name for p in raw if _NAME.match(p.name) is None]
        assert unnamed == [], f"segments named outside the scheme: {unnamed}"
        matches = [m for p in raw if (m := _NAME.match(p.name))]
        assert len({m["run_id"] for m in matches}) == 1, "one run, one run id"
        assert [int(m["seq"]) for m in matches] == list(range(len(raw))), "holes in the sequence"
        assert all(int(m["dur"]) == SEGMENT_S for m in matches)

        # Native `verify --config` accepts every promoted raw and processed FLAC file.
        verify_cmd = [
            str(recorder.binary),
            "verify",
            "--config",
            str(recorder.config_path),
            *[str(p) for p in raw],
            *[str(p) for p in processed],
        ]
        verify_proc = subprocess.run(verify_cmd, capture_output=True, text=True, timeout=30)
        assert verify_proc.returncode == 0, (
            f"silvasonic-recorder verify failed:\n{verify_proc.stdout}\n{verify_proc.stderr}"
        )

        # Segment journal lists every promoted segment with zero frames lost.
        journal_files = sorted(recorder.journal_dir.glob("segments-*.jsonl"))
        assert journal_files, f"No segment journal written in {recorder.journal_dir}"
        journal_entries: list[dict[str, Any]] = []
        for jf in journal_files:
            for line in jf.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    journal_entries.append(json.loads(line))
        assert [entry["sequence"] for entry in journal_entries] == list(range(len(raw)))
        assert all(entry["frames_lost_before"] == 0 for entry in journal_entries)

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
        assert stamps[0] >= started.replace(microsecond=0) - datetime.timedelta(seconds=2)
        assert stamps[0] - started < datetime.timedelta(seconds=30)
        for earlier, later in itertools.pairwise(stamps):
            gap = (later - earlier).total_seconds()
            assert SEGMENT_S - 1 <= gap <= SEGMENT_S + 1, f"start times {earlier} -> {later}"


@pytest.mark.system
class TestRecorderBinaryContracts:
    """Mandatory system-tier binary checks after ``Build Recorder`` (never silent)."""

    def test_udev_identify_matches_controller_on_all_device_identity_vectors(
        self, tmp_path: Path
    ) -> None:
        """``silvasonic-recorder udev-identify`` matches ``DeviceInfo.stable_device_id``."""
        from silvasonic.controller.device_scanner import DeviceInfo
        from silvasonic.controller.recorder_config import build_recorder_config
        from silvasonic.core.database.models.profiles import MicrophoneProfile
        from silvasonic.core.database.models.system import Microphone
        from silvasonic.test_utils.recorder_binary import (
            create_test_sysfs_usb_card,
            require_recorder_binary,
        )

        binary = require_recorder_binary()
        repo_root = Path(__file__).resolve().parents[2]
        vectors = json.loads(
            (
                repo_root
                / "contracts"
                / "recorder-config"
                / "examples"
                / "device_identity_vectors.json"
            ).read_text(encoding="utf-8")
        )["vectors"]
        profile = MicrophoneProfile(
            slug="generic_usb",
            name="Generic USB",
            config={
                "audio": {"sample_rate_hz": 48_000, "channels": 1, "sample_format": "S16LE"},
                "processing": {"gain_db": 0.0},
                "stream": {
                    "raw_enabled": True,
                    "processed_enabled": True,
                    "segment_duration_s": 10,
                },
            },
        )

        for idx, case in enumerate(vectors):
            if not case["expected_accepted"]:
                continue
            vendor = case["usb_vendor_id"]
            product = case["usb_product_id"]
            serial = case["usb_serial"] or None
            bus_path = case["usb_bus_path"]

            info = DeviceInfo(
                alsa_card_index=idx,
                alsa_name="Synthetic",
                alsa_device=f"hw:{idx},0",
                usb_vendor_id=vendor,
                usb_product_id=product,
                usb_serial=serial,
                usb_bus_path=bus_path,
            )
            mic = Microphone(
                hardware_id=info.stable_device_id,
                name="Synthetic",
                serial_number=serial or info.stable_device_id,
                model="Synthetic",
                connection_state="connected",
                enrollment_state="enrolled",
                enabled=True,
                profile_slug="generic_usb",
                workspace_name=f"mic-{idx}",
                hardware={
                    "alsa_card_index": idx,
                    "alsa_device": info.alsa_device,
                    "usb_vendor_id": vendor,
                    "usb_product_id": product,
                    "usb_serial": serial,
                    "usb_bus_path": bus_path,
                },
            )
            cfg = build_recorder_config(mic, profile)
            assert cfg.instance_id == info.stable_device_id

            sysfs = tmp_path / f"sysfs-{idx}"
            create_test_sysfs_usb_card(
                sysfs,
                card_index=idx,
                vendor_id=vendor,
                product_id=product,
                serial=serial,
                bus_path=bus_path,
            )
            proc = subprocess.run(
                [
                    str(binary),
                    "udev-identify",
                    "--sysfs-root",
                    str(sysfs),
                    "--devpath",
                    f"/class/sound/card{idx}",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            assert proc.returncode == 0, f"{case['name']}: {proc.stderr}"
            assert proc.stdout.strip() == f"SILVASONIC_DEVICE_ID={cfg.instance_id}"

    def test_check_config_accepts_every_shipped_profile(self, tmp_path: Path) -> None:
        """``silvasonic-recorder check-config`` accepts every shipped YAML profile."""
        import yaml
        from silvasonic.controller.recorder_config import build_recorder_config
        from silvasonic.core.database.models.profiles import MicrophoneProfile
        from silvasonic.core.database.models.system import Microphone
        from silvasonic.test_utils.recorder_binary import require_recorder_binary

        binary = require_recorder_binary()
        repo_root = Path(__file__).resolve().parents[2]
        profile_paths = sorted((repo_root / "config" / "profiles").glob("*.yml"))
        assert profile_paths

        for idx, profile_path in enumerate(profile_paths):
            raw = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
            audio = raw.get("audio", {})
            match = audio.get("match") or {}
            vendor = match.get("usb_vendor_id") or "0869"
            product = match.get("usb_product_id") or f"{idx:04x}"
            serial = f"PROF{idx:04d}"
            mic = Microphone(
                hardware_id=f"{vendor}-{product}-{serial}",
                name=raw["name"],
                serial_number=serial,
                model=raw["model"],
                connection_state="connected",
                enrollment_state="enrolled",
                enabled=True,
                profile_slug=raw["slug"],
                workspace_name=f"{raw['slug'].replace('_', '-')}-test",
                hardware={
                    "usb_vendor_id": vendor,
                    "usb_product_id": product,
                    "usb_serial": serial,
                    "alsa_device": f"hw:{idx},0",
                },
            )
            profile = MicrophoneProfile(slug=raw["slug"], name=raw["name"], config=raw)
            cfg = build_recorder_config(mic, profile)
            cfg_file = tmp_path / f"{profile_path.stem}.json"
            cfg_file.write_text(cfg.model_dump_json(indent=2), encoding="utf-8")
            proc = subprocess.run(
                [str(binary), "check-config", "--instance", cfg.instance_id, str(cfg_file)],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            assert proc.returncode == 0, f"{profile_path.name} rejected: {proc.stderr}"
