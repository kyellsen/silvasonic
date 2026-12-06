"""FFmpeg-based audio capture pipeline (ADR-0024).

Dual Stream Architecture (ADR-0011):
    - **Raw**: Hardware-native sample rate & bit depth → ``data/raw/``
    - **Processed**: Resampled to 48 kHz / S16LE via FFmpeg → ``data/processed/``

Architecture:
    - ``FFmpegConfig``: Validated capture parameters → FFmpeg command builder
    - ``SegmentPromoter``: Polls ``.buffer/`` directory → atomic promotion
    - ``FFmpegPipeline``: Manages FFmpeg subprocess + dual promoter threads

FFmpeg runs as a separate OS process.  Python never touches audio data —
no GIL, no GC pauses, no queue contention.  The ``SegmentPromoter``
polls ``.buffer/`` for completed segments and promotes them to
``data/`` via ``os.replace()`` (POSIX-atomic), with an ``fsync`` of the file
before and of the target directory after, one bounded wait per pass
(:mod:`silvasonic.recorder.durable`).

Completeness Signal:
    FFmpeg's segment muxer closes segment N *before* opening N+1.
    Therefore, of the files of the running FFmpeg (``{run_id}_{seq}.wav``)
    all but the newest are complete, and every file of an earlier run is
    complete.  After FFmpeg exits (SIGINT), **all** files of its run are
    complete.  No segment-list CSV needed.

Segment Timestamps:
    The timestamp in a promoted filename is the wall-clock time of the
    segment's first sample: the file's mtime (FFmpeg's last write, when it
    closes the segment) minus the audio duration in its WAV header.  The
    time of promotion would be the segment's end, delayed by polling.
    A segment named while the system clock is not synchronised gets the
    suffix ``_unsynced`` before ``.wav``: its timestamp may be off.
"""

from __future__ import annotations

import datetime
import re
import signal
import subprocess
import threading
import time
import uuid
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import structlog
from pydantic import BaseModel, Field, PositiveInt
from silvasonic.core.schemas.recorder import RecorderRuntimeConfig
from silvasonic.recorder.clock import clock_synchronized
from silvasonic.recorder.durable import DurableMover
from silvasonic.recorder.ffmpeg_log import FFmpegLog, with_log_flags

if TYPE_CHECKING:
    from silvasonic.recorder.recording_stats import RecordingStats

log = structlog.get_logger()

# ---------------------------------------------------------------------------
# Processed stream target (ADR-0011) — DRY constants (single source of truth)
# ---------------------------------------------------------------------------
PROCESSED_SAMPLE_RATE: int = 48000
"""Target sample rate for the processed stream (Hz). Always 48 kHz."""

PROCESSED_FORMAT: str = "S16LE"
"""Target sample format for the processed stream. Always 16-bit signed LE."""

# ---------------------------------------------------------------------------
# Write-stall buffer (README, Input Buffer)
# ---------------------------------------------------------------------------
WRITE_STALL_BUFFER_S: int = 20
"""Seconds of audio each output queues while its writes hang (README, Input Buffer).

FFmpeg's ALSA input holds at most 131072 frames (0.34 s at 384 kHz), and
the demuxer cannot be given more.  Behind it, every queue of the ffmpeg
tool holds 8 packets, except the one before each muxer, which
``-thread_queue_size`` sets (FFmpeg 7.1 ignores the option on an input).
A write that hangs longer than these queues stops the ALSA reads, and the
device overruns: audio lost.
"""

PACKET_S: float = 0.01
"""Audio per packet in the output queues.

FFmpeg reads a USB microphone in periods of 125 µs to 1 ms, as the device
allows, and a queue counts packets.  ``asetnsamples`` regroups the samples
into packets of this length before the queue, without padding: no sample
changes, the raw stream stays bit-perfect, and the queue holds the same
time on every device with little overhead per packet.
"""

MUX_QUEUE_PACKETS: int = round(WRITE_STALL_BUFFER_S / PACKET_S)
"""``-thread_queue_size`` of each output."""

SHORT_SEGMENT_TOLERANCE_S: float = 0.1
"""A segment this much shorter than nominal is reported (``segment.short``)."""

CLOCK_JUMP_S: float = SHORT_SEGMENT_TOLERANCE_S / 2
"""A change of wall clock against monotonic clock this large spares a segment.

FFmpeg's ALSA input stamps its packets from the wall clock, and the segment
muxer cuts on those stamps, so a step or a slew of the clock between two
promotions (one segment apart) moves a boundary by as much without a sample
lost.  Below half the tolerance, plus one packet of :data:`PACKET_S`, such a
shift stays under :data:`SHORT_SEGMENT_TOLERANCE_S`; above it the segment is
not judged (``segment.short_after_clock_jump``), so a clock correction never
raises a false loss.  While chrony slews the clock fast, segments go unjudged.
"""

# ---------------------------------------------------------------------------
# Format mapping: ADR-0011 format strings → FFmpeg codec names
# ---------------------------------------------------------------------------
_FFMPEG_CODEC_MAP: dict[str, str] = {
    "S16LE": "pcm_s16le",
    "S24LE": "pcm_s24le",
    "S32LE": "pcm_s32le",
}

# ALSA format names for FFmpeg input
_ALSA_FORMAT_MAP: dict[str, str] = {
    "S16LE": "s16",
    "S24LE": "s32",  # 24-bit captured as 32-bit container via ALSA
    "S32LE": "s32",
}

# ---------------------------------------------------------------------------
# ALSA channel option: its name depends on the FFmpeg version
# ---------------------------------------------------------------------------
AlsaChannelOption = Literal["-channels", "-ch_layout"]
"""Input option that sets the channel count of FFmpeg's ALSA demuxer.

The ALSA demuxer of FFmpeg 5.1 and 7.1 lists only ``-channels``, that of
FFmpeg 9 only ``-ch_layout``.  Neither rejects the other's option: FFmpeg 9
ignores ``-channels`` and opens its default of two channels, FFmpeg 7.1
takes ``-ch_layout`` as a claim about the stream and fails to open a
device it did not set up that way.  Only the demuxer's own list tells.
"""

_ALSA_PROBE_TIMEOUT_S = 5.0
# Waits before each read of the device's buffer after a start: at 2, 4 and
# 8 s.  FFmpeg opens a device within a second; a slow one gets two more reads.
_ALSA_REPORT_WAITS_S = (2.0, 2.0, 4.0)


def probe_alsa_channel_option(ffmpeg_binary: str = "ffmpeg") -> AlsaChannelOption:
    """Return the channel option this FFmpeg's ALSA demuxer accepts.

    Reads the demuxer's own option list.  Any failure to read it yields
    ``-channels``, the option of the FFmpeg the Recorder image ships, so
    a broken probe cannot change how a working station records.
    """
    try:
        result = subprocess.run(
            [ffmpeg_binary, "-hide_banner", "-h", "demuxer=alsa"],
            capture_output=True,
            text=True,
            timeout=_ALSA_PROBE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("pipeline.alsa_probe_failed", error=str(exc), fallback="-channels")
        return "-channels"

    offered = {line.split()[0] for line in result.stdout.splitlines() if line.split()}
    if "-ch_layout" in offered:
        return "-ch_layout"
    if "-channels" not in offered:
        log.warning(
            "pipeline.alsa_probe_inconclusive",
            returncode=result.returncode,
            fallback="-channels",
        )
    return "-channels"


# ---------------------------------------------------------------------------
# FFmpegConfig
# ---------------------------------------------------------------------------
class FFmpegConfig(BaseModel):
    """Validated capture parameters for the FFmpeg pipeline.

    Can be built from a :class:`MicrophoneProfile` or from defaults
    (for development / unknown microphones).
    """

    sample_rate_hz: PositiveInt = Field(default=48000, description="Capture sample rate (Hz)")
    channels: PositiveInt = Field(default=1, description="Number of audio channels")
    sample_format: Literal["S16LE", "S24LE", "S32LE"] = Field(
        default="S16LE", description="Sample format"
    )
    segment_duration_s: PositiveInt = Field(default=10, description="Segment length (seconds)")
    gain_db: float = Field(default=0.0, description="Software gain in dB")
    raw_enabled: bool = Field(default=True, description="Write raw stream")
    processed_enabled: bool = Field(default=True, description="Write processed stream")

    @classmethod
    def from_injected_config(cls, config: RecorderRuntimeConfig) -> FFmpegConfig:
        """Build config from a validated controller-injected runtime config."""
        return cls(
            sample_rate_hz=config.audio.sample_rate_hz,
            channels=config.audio.channels,
            sample_format=config.audio.sample_format,
            segment_duration_s=config.stream.segment_duration_s,
            gain_db=config.processing.gain_db,
            raw_enabled=config.stream.raw_enabled,
            processed_enabled=config.stream.processed_enabled,
        )

    @property
    def ffmpeg_codec(self) -> str:
        """Return the FFmpeg codec name for this format."""
        return _FFMPEG_CODEC_MAP[self.sample_format]

    @property
    def alsa_format(self) -> str:
        """Return the ALSA sample format string for FFmpeg input."""
        return _ALSA_FORMAT_MAP[self.sample_format]

    @property
    def packet_filter(self) -> str:
        """Return the filter that regroups the input into packets of :data:`PACKET_S`."""
        samples = max(1, round(self.sample_rate_hz * PACKET_S))
        return f"asetnsamples=n={samples}:p=0"

    @property
    def ffmpeg_volume_filter(self) -> str | None:
        """Return the FFmpeg volume filter string, or None if gain is 0 dB."""
        if self.gain_db == 0.0:
            return None
        return f"volume={self.gain_db}dB"

    def alsa_channel_args(self, option: AlsaChannelOption = "-channels") -> list[str]:
        """Return the ALSA input arguments that set the channel count.

        ``-ch_layout`` takes ``<n>C``: *n* channels in no assumed order,
        the form of the demuxer's own default and the meaning ``-channels``
        had.
        """
        if option == "-ch_layout":
            return ["-ch_layout", f"{self.channels}C"]
        return ["-channels", str(self.channels)]

    def build_ffmpeg_args(
        self,
        device: str,
        workspace: Path,
        run_id: str,
        *,
        mock_source: bool = False,
        mock_file: Path | None = None,
        ffmpeg_binary: str = "ffmpeg",
        loglevel: str = "warning",
        alsa_channel_option: AlsaChannelOption = "-channels",
    ) -> list[str]:
        """Build the complete FFmpeg command line.

        Args:
            device: ALSA device string (e.g. ``"hw:2,0"``).
            workspace: Workspace root path.
            run_id: Unique 8-character hex ID for collision-proof filenames.
            mock_source: Use lavfi sine generator instead of ALSA.
            mock_file: Optional explicit wav file to use in mock source mode
                (e.g. tests/fixtures/audio/...)
            ffmpeg_binary: Path to the FFmpeg binary.
            loglevel: FFmpeg log level.
            alsa_channel_option: Channel option of this FFmpeg's ALSA
                demuxer, from :func:`probe_alsa_channel_option`.

        Returns:
            Complete argument list for ``subprocess.Popen``.
        """
        cmd: list[str] = [
            ffmpeg_binary,
            "-y",
            "-nostdin",
            "-loglevel",
            with_log_flags(loglevel),
        ]

        # Input source
        if mock_source:
            if mock_file:
                cmd.extend(
                    [
                        # Real time, as a microphone delivers it: without it a
                        # file is read as fast as the disk allows, hundreds of
                        # segments a second (gate run 32)
                        "-re",
                        "-stream_loop",
                        "-1",
                        "-i",
                        str(mock_file),
                    ]
                )
            else:
                cmd.extend(
                    [
                        "-re",  # Force real-time processing (lavfi has no I/O constraint)
                        "-f",
                        "lavfi",
                        "-i",
                        f"sine=frequency=440:sample_rate={self.sample_rate_hz}:duration=86400",
                    ]
                )
        else:
            cmd.extend(
                [
                    "-f",
                    "alsa",
                    "-sample_rate",
                    str(self.sample_rate_hz),
                    *self.alsa_channel_args(alsa_channel_option),
                    "-sample_fmt",
                    self.alsa_format,
                    "-i",
                    device,
                ]
            )

        cmd.extend(self.output_args(workspace, run_id))
        return cmd

    def output_args(self, workspace: Path, run_id: str) -> list[str]:
        """Return the output part of the FFmpeg command: raw and processed segments.

        Each output regroups its samples into packets of :data:`PACKET_S`
        and queues up to :data:`MUX_QUEUE_PACKETS` of them while its writes
        hang (``-thread_queue_size``), so a stalled card does not stop the
        capture.
        """
        cmd: list[str] = []
        seg_time = str(self.segment_duration_s)
        queue = ["-thread_queue_size", str(MUX_QUEUE_PACKETS)]

        # Output 1: Raw stream — bit-perfect (ADR-0011): its only filter
        # regroups samples into packets and changes none.  ``-af`` is an
        # output option: it binds only to the output that follows it, so the
        # gain lives inside the Processed block below.
        if self.raw_enabled:
            raw_buffer = workspace / ".buffer" / "raw"
            cmd.extend(
                [
                    "-map",
                    "0:a",
                    "-af",
                    self.packet_filter,
                    "-c:a",
                    self.ffmpeg_codec,
                    "-f",
                    "segment",
                    "-segment_time",
                    seg_time,
                    "-segment_format",
                    "wav",
                    "-reset_timestamps",
                    "1",
                    *queue,
                    str(raw_buffer) + f"/{run_id}_%08d.wav",
                ]
            )

        # Output 2: Processed stream (gain, resampled to 48 kHz / S16LE)
        if self.processed_enabled:
            proc_buffer = workspace / ".buffer" / "processed"
            cmd.extend(["-map", "0:a"])
            filters = [self.packet_filter]
            if self.ffmpeg_volume_filter:
                filters.append(self.ffmpeg_volume_filter)
            cmd.extend(["-af", ",".join(filters)])
            cmd.extend(
                [
                    "-ar",
                    str(PROCESSED_SAMPLE_RATE),
                    "-c:a",
                    _FFMPEG_CODEC_MAP[PROCESSED_FORMAT],
                    "-f",
                    "segment",
                    "-segment_time",
                    seg_time,
                    "-segment_format",
                    "wav",
                    "-reset_timestamps",
                    "1",
                    *queue,
                    str(proc_buffer) + f"/{run_id}_%08d.wav",
                ]
            )

        return cmd


# ---------------------------------------------------------------------------
# Segment start time
# ---------------------------------------------------------------------------
# Size FFmpeg writes into the RIFF and data headers until it finalises the
# file in its trailer; a killed FFmpeg (SIGKILL, OOM, crash) leaves it there.
_WAV_SIZE_PLACEHOLDER = 0xFFFFFFFF


def _wav_data_chunk(path: Path) -> tuple[int, int] | None:
    """Locate the data chunk by walking the RIFF chunks from offset 12.

    Args:
        path: WAV file to inspect.

    Returns:
        ``(payload_offset, declared_size)`` of the data chunk, or ``None``
        if the file is no RIFF/WAVE file or holds no data chunk header.
    """
    with path.open("rb") as fh:
        header = fh.read(12)
        if len(header) < 12 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
            return None
        offset = 12
        while True:
            fh.seek(offset)
            chunk = fh.read(8)
            if len(chunk) < 8:
                return None
            size = int.from_bytes(chunk[4:8], "little")
            if chunk[:4] == b"data":
                return offset + 8, size
            # RIFF chunks are word-aligned: an odd size carries a pad byte.
            offset += 8 + size + (size & 1)


def wav_duration_s(path: Path) -> float | None:
    """Return the audio duration of a WAV file, bounded by its size.

    A finalised header holds the frame count. An unfinalised one (FFmpeg
    died before writing its trailer) holds a placeholder that reads as
    ~12 h; then the frames the file actually holds are counted instead.

    Args:
        path: Closed WAV segment.

    Returns:
        Duration in seconds, or ``None`` if the header cannot be read.
    """
    try:
        with wave.open(str(path), "rb") as wav:
            rate = wav.getframerate()
            frames = wav.getnframes()
            frame_size = wav.getsampwidth() * wav.getnchannels()
        if rate <= 0:
            return None
        data = _wav_data_chunk(path)
        if data is not None and frame_size > 0:
            data_offset, declared_size = data
            file_frames = max(0, (path.stat().st_size - data_offset) // frame_size)
            if declared_size == _WAV_SIZE_PLACEHOLDER or frames > file_frames:
                log.warning(
                    "segment.header_unfinalized",
                    filename=path.name,
                    header_frames=frames,
                    file_frames=file_frames,
                )
                frames = file_frames
        return frames / rate
    except wave.Error, EOFError, OSError:
        return None


def segment_start_time(path: Path, nominal_duration_s: float) -> datetime.datetime:
    """Return the wall-clock time of a closed segment's first sample.

    FFmpeg's last write to a segment happens when it closes the file, right
    after the last sample, so the file's mtime marks the segment's end. The
    start is that end minus the audio duration; the nominal segment duration
    stands in when the header cannot be read.

    After a write stall the output queues carried, FFmpeg closes the files
    late by as long as its queue held, up to :data:`WRITE_STALL_BUFFER_S`:
    a segment whose end falls in the stall is named up to 20 s late.  Taking
    the start from FFmpeg's own timestamps is a follow-up.

    Args:
        path: Completed segment in ``.buffer/``.
        nominal_duration_s: Configured segment duration (fallback).

    Returns:
        Timezone-aware UTC datetime of the first sample.
    """
    return segment_start_from(path, wav_duration_s(path), nominal_duration_s)


def segment_start_from(
    path: Path, duration_s: float | None, nominal_duration_s: float
) -> datetime.datetime:
    """:func:`segment_start_time` for a duration the caller has read already.

    ``duration_s`` is :func:`wav_duration_s`'s result, ``None`` for a header
    that cannot be read.
    """
    end = datetime.datetime.fromtimestamp(path.stat().st_mtime_ns / 1e9, datetime.UTC)
    duration = float(nominal_duration_s) if duration_s is None else duration_s
    return end - datetime.timedelta(seconds=duration)


# ---------------------------------------------------------------------------
# ALSA capture parameters
# ---------------------------------------------------------------------------
_HW_DEVICE = re.compile(r"^(?:plug)?hw:(?P<card>\d+)(?:,(?P<device>\d+))?")


def alsa_capture_params(
    device: str, proc_asound: Path = Path("/proc/asound")
) -> dict[str, int] | None:
    """Return rate, period and buffer size of an open ALSA capture device.

    Read from ``/proc/asound/card<N>/pcm<D>c/sub0/hw_params`` while FFmpeg
    holds the device.  ``None`` for a device not named ``hw:N[,D]`` or
    ``plughw:N[,D]``, or one that is not open.
    """
    match = _HW_DEVICE.match(device)
    if match is None:
        return None
    path = proc_asound / f"card{match['card']}" / f"pcm{match['device'] or 0}c" / "sub0"
    try:
        text = (path / "hw_params").read_text()
    except OSError, ValueError:  # ValueError: not UTF-8
        return None
    params: dict[str, int] = {}
    for line in text.splitlines():
        key, _, value = line.partition(":")
        if key.strip() in ("rate", "period_size", "buffer_size") and value.split():
            try:
                params[key.strip()] = int(value.split()[0])
            except ValueError:
                return None
    if {"rate", "period_size", "buffer_size"} - params.keys() or params["rate"] <= 0:
        return None
    return params


# ---------------------------------------------------------------------------
# TimestampRegistry
# ---------------------------------------------------------------------------
# Appended to a segment's name when the system clock was not synchronised
# while it was named, so its timestamp may be off (Issue 002, ADR-0011).
UNSYNCED_SUFFIX = "_unsynced"


@dataclass(frozen=True)
class SegmentStamp:
    """What a segment's name says about its time: start and clock trust."""

    timestamp: str
    unsynced: bool


class TimestampRegistry:
    """Hands out one stamp per segment, shared by both streams.

    Used by SegmentPromoter to ensure that raw and processed streams
    receive the exact identical name for the same segment sequence, even
    if CPU scheduling delays one promoter thread.  The first promoter to
    reach a segment fixes its timestamp and clock marker.
    """

    def __init__(self, max_size: int = 128) -> None:
        """Initialize the thread-safe registry with an eviction limit."""
        self._stamps: dict[tuple[str, int], SegmentStamp] = {}
        self._lock = threading.Lock()
        self._max_size = max_size

    def get_stamp(
        self,
        key: tuple[str, int],
        start: datetime.datetime,
        clock_synced: bool | None = None,
    ) -> SegmentStamp:
        """Get the stamp for (run_id, seq), fixing it on first use.

        Args:
            key: ``(run_id, seq)`` of the segment.
            start: Segment start time, used only if the key is new.
            clock_synced: Clock sync state, used only if the key is new.
                Only ``False`` marks the segment; ``None`` (unknown) does not.

        Returns:
            The timestamp ``YYYY-MM-DDTHH-MM-SSZ``, rounded to the second,
            and whether the clock was unsynchronised.
        """
        with self._lock:
            if key not in self._stamps:
                # Evict oldest if we hit the safe limit
                if len(self._stamps) >= self._max_size:
                    oldest_key = next(iter(self._stamps))
                    del self._stamps[oldest_key]
                rounded = (start + datetime.timedelta(milliseconds=500)).replace(microsecond=0)
                self._stamps[key] = SegmentStamp(
                    timestamp=rounded.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H-%M-%SZ"),
                    unsynced=clock_synced is False,
                )
            return self._stamps[key]


# ---------------------------------------------------------------------------
# SegmentPromoter
# ---------------------------------------------------------------------------
class SegmentPromoter(threading.Thread):
    """Poll ``.buffer/`` directory and promote completed segments.

    FFmpeg's segment muxer closes segment N before opening N+1, so of the
    files of this promoter's run all but the newest are complete, and so is
    every file of an earlier run.  Each completed file is synced, atomically
    moved to ``data/`` via ``os.replace()``, and its new directory synced
    (:class:`~silvasonic.recorder.durable.DurableMover`).  One pass waits for
    syncs at most the mover's timeout in all; the files after that are moved
    at once and synced in the background.

    After ``stop()`` is called, a **final pass** promotes the remaining files
    of its run (FFmpeg has exited, so every one is complete) without waiting
    for a sync: a restart must not wait for the durability of old files.

    Exactly one promoter works on a ``.buffer/`` directory at a time: each
    holds the stream's ``buffer_lock`` for the whole of :meth:`run`, so one
    started while an earlier one still runs waits for it, however many
    restarts lie between them.

    The Processor/Indexer (v0.5.0) polls ``data/`` for new WAVs —
    atomic promotion ensures it never sees partially-written files.

    Args:
        buffer_dir: Source directory (``.buffer/raw/`` or ``.buffer/processed/``).
        data_dir: Target directory (``data/raw/`` or ``data/processed/``).
        stream_name: Stream identifier for logging (``"raw"`` or ``"processed"``).
        poll_interval: Seconds between directory polls.
        mover: Durable mover of this stream, shared across restarts.
        run_id: The run whose FFmpeg writes into ``buffer_dir``; ``None``
            treats the newest file by name as the one being written.
        buffer_lock: Held for the whole of :meth:`run`; shared by every
            promoter of this ``.buffer/`` (one per stream, owned by the
            pipeline).  ``None`` for a promoter that works alone.
    """

    def __init__(
        self,
        buffer_dir: Path,
        data_dir: Path,
        stream_name: str = "raw",
        segment_duration_s: int = 10,
        registry: TimestampRegistry | None = None,
        poll_interval: float = 0.5,
        stats: RecordingStats | None = None,
        clock_state: Callable[[], bool | None] | None = None,
        mover: DurableMover | None = None,
        run_id: str | None = None,
        buffer_lock: threading.Lock | None = None,
    ) -> None:
        """Initialize the promoter thread."""
        super().__init__(name=f"segment-promoter-{stream_name}", daemon=True)
        self._buffer_dir = buffer_dir
        self._data_dir = data_dir
        self._stream_name = stream_name
        self._segment_duration_s = segment_duration_s
        self._registry = registry or TimestampRegistry()
        self._poll_interval = poll_interval
        self._stats = stats
        # Read per segment; the default asks the kernel (Issue 002)
        self._clock_state = clock_state or clock_synchronized
        self._mover = mover or DurableMover(stream_name)
        self._run_id = run_id
        self._buffer_lock = buffer_lock or threading.Lock()
        self._running = False
        # Wall clock minus monotonic clock at the last promotion: a change
        # is a clock jump, which shifts FFmpeg's segment boundaries.
        self._wall_offset: float | None = None
        self._jump_grace = 0
        self._promoted_count = 0
        self._promoted_lock = threading.Lock()

    @property
    def stream_name(self) -> str:
        """The stream this promoter moves."""
        return self._stream_name

    @property
    def segments_promoted(self) -> int:
        """Total number of segments promoted to ``data/``."""
        with self._promoted_lock:
            return self._promoted_count

    def start(self) -> None:
        """Start the thread; a ``stop()`` right after it is never lost."""
        self._running = True
        super().start()

    def stop(self) -> None:
        """Signal the promoter to stop."""
        self._running = False

    def run(self) -> None:
        """Poll loop: scan buffer directory, promote completed segments."""
        log.info("segment_promoter.started", stream=self._stream_name)

        if not self._buffer_lock.acquire(blocking=False):
            log.warning("segment_promoter.waiting_for_predecessor", stream=self._stream_name)
            while not self._buffer_lock.acquire(timeout=self._poll_interval):
                if not self._running:
                    # Stopped before its turn: the files of its run stay in
                    # .buffer/ for the next promoter or the rescue.
                    log.warning("segment_promoter.stopped_waiting", stream=self._stream_name)
                    return
        try:
            while self._running:
                self._poll_and_promote()  # pragma: no cover — integration-tested
                time.sleep(self._poll_interval)  # pragma: no cover — integration-tested

            # Final promotion pass — FFmpeg has exited, ALL files are complete
            self._promote_all()
        finally:
            self._buffer_lock.release()
        log.info(
            "segment_promoter.stopped",
            stream=self._stream_name,
            promoted=self.segments_promoted,
        )

    def _own(self, path: Path) -> bool:
        """Whether ``path`` was written by this promoter's run."""
        return self._run_id is None or path.name.startswith(f"{self._run_id}_")

    def complete_segments(self) -> list[Path]:
        """The files in ``.buffer/`` that FFmpeg has closed, oldest first.

        Every file of an earlier run, then all files of this run but the
        newest, which FFmpeg is still writing.  Names are
        ``{run_id}_{seq:08d}.wav``, so within a run they sort by sequence.
        """
        files = sorted(self._buffer_dir.glob("*.wav"))
        own = [path for path in files if self._own(path)]
        earlier = [path for path in files if not self._own(path)]
        return earlier + own[:-1]

    def _poll_and_promote(self) -> None:
        """Promote completed segments, waiting for syncs at most one timeout in all."""
        deadline = time.monotonic() + self._mover.timeout_s
        for src in self.complete_segments():
            self._promote_segment(src, wait_s=max(0.0, deadline - time.monotonic()))

    def _promote_all(self) -> None:
        """Promote the remaining files of this run (called after FFmpeg exits).

        After FFmpeg has been stopped via SIGINT and the process has exited,
        every file of its run is complete (FFmpeg finalized the WAV header on
        shutdown).  They are moved at once and synced in the background.
        Files of other runs are left to the next promoter or the rescue.
        """
        own = [src for src in sorted(self._buffer_dir.glob("*.wav")) if self._own(src)]
        for src in own:
            # The newest one ended with the stop, not at its boundary.
            self._promote_segment(src, defer=True, last=src == own[-1])

    def _clock_jumped(self) -> bool:
        """Whether the wall clock jumped since the last promotion, or just before it.

        The segment being written while the clock jumped can be promoted one
        step after the jump is seen, so two segments are spared the check.
        """
        offset = time.time() - time.monotonic()
        previous, self._wall_offset = self._wall_offset, offset
        if previous is not None and abs(offset - previous) > CLOCK_JUMP_S:
            self._jump_grace = 2
        if self._jump_grace:
            self._jump_grace -= 1
            return True
        return False

    def _check_length(self, src: Path, target_name: str, duration: float | None) -> None:
        """Report a segment shorter than nominal: audio lost inside it.

        FFmpeg cuts segments on the capture's wall-clock timestamps, so an
        overrun leaves its segment short, not its neighbours shifted.  Not
        checked: a file of an earlier run (the newest of it ended with that
        run), the last file of a stop, a segment around a clock jump.
        """
        jumped = self._clock_jumped()
        if duration is None or self._run_id is None or not self._own(src):
            return
        missing = self._segment_duration_s - duration
        if missing <= SHORT_SEGMENT_TOLERANCE_S:
            return
        if jumped:
            log.info(
                "segment.short_after_clock_jump",
                stream=self._stream_name,
                segment=target_name,
                missing_s=round(missing, 3),
            )
            return
        log.warning(
            "segment.short",
            stream=self._stream_name,
            segment=target_name,
            expected_s=self._segment_duration_s,
            actual_s=round(duration, 3),
            missing_s=round(missing, 3),
        )
        if self._stats is not None:
            self._stats.record_short(self._stream_name, missing)

    def _promote_segment(
        self, src: Path, wait_s: float | None = None, *, defer: bool = False, last: bool = False
    ) -> None:
        """Atomically move a segment from .buffer/ to data/ taking safe timestamps."""
        # filename format in .buffer/: {run_id}_{seq}.wav
        stem = src.stem
        try:
            run_id, seq_str = stem.split("_", 1)
            seq = int(seq_str)
        except ValueError:
            # Fallback for completely invalid files, just move them as-is without crashing
            target_name = src.name
            log.warning("segment.invalid_name", filename=src.name, stream=self._stream_name)
        else:
            # Identical start timestamp for this exact (run_id, seq) pair in both streams
            duration = wav_duration_s(src)
            try:
                end = datetime.datetime.fromtimestamp(src.stat().st_mtime_ns / 1e9, datetime.UTC)
            except OSError:  # pragma: no cover — file vanished between glob and stat
                end = datetime.datetime.now(datetime.UTC)
            start = end - datetime.timedelta(
                seconds=duration if duration is not None else self._segment_duration_s
            )
            stamp = self._registry.get_stamp((run_id, seq), start, self._clock_state())
            marker = UNSYNCED_SUFFIX if stamp.unsynced else ""
            target_name = (
                f"{stamp.timestamp}_{self._segment_duration_s}s_{run_id}_{seq:08d}{marker}.wav"
            )
            if not last:
                self._check_length(src, target_name, duration)

        dst = self._data_dir / target_name

        try:
            file_size = src.stat().st_size
            moved = self._mover.move(src, dst, wait_s=wait_s, defer=defer)
            with self._promoted_lock:
                self._promoted_count += 1
            if self._stats is not None:
                self._stats.record_promotion(  # pragma: no cover — integration-tested
                    self._stream_name,
                    src.name,
                    file_size,
                    sync_s=moved.sync_s,
                    durable=moved.durable,
                )
            else:
                log.info(
                    "segment.promoted",
                    stream=self._stream_name,
                    filename=src.name,
                    size_bytes=file_size,
                    total=self.segments_promoted,
                    sync_s=round(moved.sync_s, 3),
                    durable=moved.durable,
                )
        except Exception:  # pragma: no cover — defensive: one file never stops the promoter
            if self._stats is not None:  # pragma: no cover
                self._stats.record_error(  # pragma: no cover
                    self._stream_name,
                    src.name,
                )
            else:
                log.exception(  # pragma: no cover — defensive
                    "segment.promote_failed",
                    stream=self._stream_name,
                    filename=src.name,
                )


# ---------------------------------------------------------------------------
# FFmpegPipeline
# ---------------------------------------------------------------------------
class FFmpegPipeline:
    """Manage FFmpeg subprocess for dual-stream audio capture (ADR-0024).

    Produces two simultaneous output streams from a single capture
    (ADR-0011):

    - **Raw**: Hardware-native sample rate & bit depth → ``data/raw/``
    - **Processed**: Resampled to 48 kHz / S16LE → ``data/processed/``

    FFmpeg writes segments to ``.buffer/``.  ``SegmentPromoter`` threads
    poll the buffer directory and atomically promote completed segments
    to ``data/`` via ``os.replace()``.

    Args:
        config: Pipeline configuration.
        workspace: Workspace root path.
        device: ALSA device string (e.g. ``"hw:1,0"``).
        mock_source: Use FFmpeg lavfi sine generator instead of ALSA.
        ffmpeg_binary: Path to the FFmpeg binary.
        ffmpeg_loglevel: FFmpeg log level.
    """

    def __init__(
        self,
        config: FFmpegConfig,
        workspace: Path,
        device: str = "hw:1,0",
        *,
        mock_source: bool = False,
        mock_file: Path | None = None,
        ffmpeg_binary: str = "ffmpeg",
        ffmpeg_loglevel: str = "warning",
        stats: RecordingStats | None = None,
    ) -> None:
        """Initialize the pipeline (does NOT start recording)."""
        self._config = config
        self._workspace = workspace
        self._device = device
        self._mock_source = mock_source
        self._mock_file = mock_file
        self._ffmpeg_binary = ffmpeg_binary
        self._ffmpeg_loglevel = ffmpeg_loglevel
        self._stats = stats

        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_thread: threading.Thread | None = None
        self._promoters: list[SegmentPromoter] = []
        self._active = False
        # FFmpeg's stderr: counted and logged at its level for the
        # pipeline's lifetime (heartbeat, health detail)
        self._ffmpeg_log = FFmpegLog(stats)
        self._alsa_report_stop = threading.Event()
        self._final_promoted = 0  # cached count surviving past stop()
        self._last_returncode: int | None = None
        # Probed on the first ALSA start and kept: a watchdog restart must not
        # wait for a second FFmpeg call before it records again.
        self._alsa_channel_option: AlsaChannelOption | None = None
        # One mover per stream for the pipeline's lifetime: a sync that a
        # promoter left running before a restart makes its successor skip.
        self._movers = {stream: DurableMover(stream) for stream in ("raw", "processed")}
        # One lock per .buffer/ for the pipeline's lifetime: a promoter holds
        # it for its whole run, so a promoter that outlived its join at stop()
        # is waited for by the next one, across any number of restarts.
        self._buffer_locks = {stream: threading.Lock() for stream in ("raw", "processed")}

    @property
    def is_active(self) -> bool:
        """Return ``True`` if FFmpeg is currently running."""
        return self._active and self._proc is not None and self._proc.poll() is None

    @property
    def segments_promoted(self) -> int:
        """Total segments promoted across all streams."""
        if self._promoters:
            return sum(p.segments_promoted for p in self._promoters)
        return self._final_promoted

    @property
    def stderr_errors(self) -> list[str]:
        """FFmpeg's warnings and errors of the current run."""
        return self._ffmpeg_log.recent()

    @property
    def ffmpeg_log(self) -> FFmpegLog:
        """FFmpeg's warnings and errors since the pipeline was made."""
        return self._ffmpeg_log

    @property
    def ffmpeg_pid(self) -> int | None:
        """PID of the FFmpeg subprocess, or ``None``."""
        return self._proc.pid if self._proc else None

    @property
    def returncode(self) -> int | None:
        """Return code of the last FFmpeg process, or ``None``."""
        if self._proc is not None:
            return self._proc.poll()
        return self._last_returncode

    def start(self) -> None:
        """Start FFmpeg and segment promoter threads.

        Can be called again after ``stop()`` to restart the pipeline
        (re-entrant lifecycle, used by ``RecordingWatchdog``).

        Raises:
            FileNotFoundError: If the FFmpeg binary is not found.
            subprocess.SubprocessError: If FFmpeg fails to start.
        """
        # Clear stale state from previous run (re-entrant support)
        self._ffmpeg_log.new_run()

        # Generate a unique run ID for this pipeline execution to prevent fast-restart collisions
        # 8 Hex Chars (32-bit) is perfect for short-term directory disambiguation
        self.run_id = uuid.uuid4().hex[:8]
        # Refresh the shared registry for promoters to map sequence numbers to wall-clock time
        self._timestamp_registry = TimestampRegistry()

        if not self._mock_source and self._alsa_channel_option is None:
            self._alsa_channel_option = probe_alsa_channel_option(self._ffmpeg_binary)

        cmd = self._config.build_ffmpeg_args(
            device=self._device,
            workspace=self._workspace,
            run_id=self.run_id,
            mock_source=self._mock_source,
            mock_file=self._mock_file,
            ffmpeg_binary=self._ffmpeg_binary,
            loglevel=self._ffmpeg_loglevel,
            alsa_channel_option=self._alsa_channel_option or "-channels",
        )

        log.info(
            "pipeline.starting",
            device=self._device if not self._mock_source else "mock (lavfi)",
            run_id=self.run_id,
            sample_rate_hz=self._config.sample_rate_hz,
            channels=self._config.channels,
            sample_format=self._config.sample_format,
            segment_s=self._config.segment_duration_s,
            raw_enabled=self._config.raw_enabled,
            processed_enabled=self._config.processed_enabled,
            processed_sr=PROCESSED_SAMPLE_RATE,
            mock_source=self._mock_source,
            cmd=" ".join(cmd),
        )

        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        # Start stderr monitoring thread
        self._stderr_thread = threading.Thread(
            target=self._monitor_stderr,
            name="ffmpeg-stderr-monitor",
            daemon=True,
        )
        self._stderr_thread.start()

        # Start segment promoters for enabled streams
        self._promoters = []
        for stream, enabled in (
            ("raw", self._config.raw_enabled),
            ("processed", self._config.processed_enabled),
        ):
            if enabled:
                p = SegmentPromoter(
                    buffer_dir=self._workspace / ".buffer" / stream,
                    data_dir=self._workspace / "data" / stream,
                    stream_name=stream,
                    segment_duration_s=self._config.segment_duration_s,
                    registry=self._timestamp_registry,
                    stats=self._stats,
                    mover=self._movers[stream],
                    run_id=self.run_id,
                    buffer_lock=self._buffer_locks[stream],
                )
                p.start()
                self._promoters.append(p)

        self._active = True
        log.info("pipeline.started", ffmpeg_pid=self._proc.pid)

        if not self._mock_source:
            # Each start its own Event: a stop ends only the watcher of its run.
            self._alsa_report_stop = threading.Event()
            threading.Thread(
                target=self._watch_alsa_buffer,
                args=(self._alsa_report_stop,),
                name="alsa-buffer-report",
                daemon=True,
            ).start()

    def _watch_alsa_buffer(
        self, stop: threading.Event, waits: tuple[float, ...] | None = None
    ) -> None:
        """Report the device's buffer once it is open; unknown only after the last read.

        A device not named ``hw:``/``plughw:`` has no buffer to read: one try.
        """
        if waits is None:
            waits = _ALSA_REPORT_WAITS_S
        if _HW_DEVICE.match(self._device) is None:
            waits = waits[:1]
        for wait in waits:
            if stop.wait(wait):
                return
            if self._report_alsa_buffer():
                return
        log.info("pipeline.alsa_buffer_unknown", device=self._device, reads=len(waits))

    def _report_alsa_buffer(self) -> bool:
        """Log the capture device's period and buffer, and the stall they and the queues hold.

        Returns:
            Whether the device was open and its buffer known; nothing is
            logged when it was not.
        """
        params = alsa_capture_params(self._device)
        if params is None:
            return False
        rate = params["rate"]
        buffer_s = params["buffer_size"] / rate
        log.info(
            "pipeline.alsa_buffer",
            device=self._device,
            rate=rate,
            period_size=params["period_size"],
            buffer_size=params["buffer_size"],
            alsa_buffer_s=round(buffer_s, 3),
            period_s=round(params["period_size"] / rate, 6),
            write_stall_s=round(WRITE_STALL_BUFFER_S + buffer_s, 2),
        )
        return True

    def _monitor_stderr(self) -> None:
        """Read FFmpeg stderr and capture warnings/errors."""
        if self._proc is None or self._proc.stderr is None:
            return  # pragma: no cover

        for raw_line in self._proc.stderr:
            self._ffmpeg_log.feed(raw_line.decode("utf-8", errors="replace"))

    def stop(self) -> None:
        """Stop FFmpeg gracefully and promote remaining segments.

        Sends SIGINT for a clean shutdown (FFmpeg finalizes the last
        WAV header).  Falls back to SIGTERM/SIGKILL if FFmpeg does
        not exit within the timeout.
        """
        self._active = False
        self._alsa_report_stop.set()

        if self._proc is not None and self._proc.poll() is None:
            try:
                # SIGINT → FFmpeg finalizes the current segment header
                self._proc.send_signal(signal.SIGINT)
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                log.warning("pipeline.ffmpeg_timeout, sending SIGTERM")
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    log.error("pipeline.ffmpeg_kill")
                    self._proc.kill()
                    self._proc.wait()
            except OSError:  # pragma: no cover — process already exited
                pass

            self._last_returncode = self._proc.returncode
            self._proc = None
            log.info("pipeline.ffmpeg_exited", returncode=self._last_returncode)

        # Wait for stderr thread to finish
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=2)
            self._stderr_thread = None

        # Stop promoters (each does one final pass over the files of its run).
        # The pass waits for no sync, so a slow disk does not lengthen a
        # restart gap.  A promoter still running after the join still holds
        # its stream's buffer lock, so the next one waits for it.
        for promoter in self._promoters:
            promoter.stop()
        deadline = time.monotonic() + 3
        for promoter in self._promoters:
            promoter.join(timeout=max(0.0, deadline - time.monotonic()))
            if promoter.is_alive():
                log.warning("pipeline.promoter_still_running", stream=promoter.stream_name)

        promoted = self.segments_promoted

        # Emit final recording stats summary before clearing state
        if self._stats is not None:
            self._stats.emit_final_summary()  # pragma: no cover — integration-tested

        log.info(
            "pipeline.stopped",
            segments_promoted=promoted,
            stderr_errors=len(self.stderr_errors),
        )

        # Cache final counts before clearing promoter references
        self._final_promoted = promoted
        self._promoters = []
