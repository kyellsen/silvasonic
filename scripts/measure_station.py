#!/usr/bin/env python3
"""Measure what a running Silvasonic station costs its host.

Samples every running container and the host for a given duration, prints a
summary and writes every sample to a JSON file. It runs on the station itself
with the system Python: standard library only, no virtual environment.

Usage:
    python3 scripts/measure_station.py --duration 1800 --label recording-only

What it reports:
    * per container: private memory (cgroup ``anon``), page cache (``file``),
      PSS where ``/proc`` allows reading it, CPU as a share of one core, and
      megabytes written;
    * host: load, available memory, CPU, SoC temperature and throttling flags;
    * the storage device under the workspace: megabytes written, and the count
      and duration of write and flush requests (a database's fsync calls reach
      an SD card as flush requests);
    * the Recorder's segments written during the run: count, gaps, the audio
      that is missing inside a run (the time it took minus the audio its
      files hold), fragments a clock step split off, and the volume
      extrapolated to a day.

With ``--audio-loss-since`` it measures nothing and only reads the segments
written since that moment, which is how a rollout counts what it cost:
    python3 scripts/measure_station.py --audio-loss-since 1796509399
"""

import argparse
import itertools
import json
import math
import os
import platform
import re
import shutil
import signal
import struct
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from types import FrameType
from typing import Any

CGROUP_ROOT = Path("/sys/fs/cgroup")
SECTOR_BYTES = 512
MIB = 1024 * 1024
GB = 1000**3
# A segment's start may differ from its nominal start by this many seconds
# before it counts as irregular.
SEGMENT_TOLERANCE_S = 1.5
# Wall-clock excess above a journal entry's frames_lost_before that counts as
# an unrecorded hole (matches `silvasonic-recorder verify`, above 2 s reanchor).
JOURNAL_TIMELINE_TOLERANCE_S = 2.5
# A segment that holds this much less audio than its nominal duration counts
# as short. Whole segments run a few milliseconds long, never short.
SHORT_SEGMENT_S = 0.05
# Chunks walked in a WAV file before giving up on finding its samples.
WAV_MAX_CHUNKS = 32

# {start}_{duration}s_{run_id}_{sequence}[_unsynced].{wav|flac}, written by the Recorder.
SEGMENT_STEM_RE = re.compile(
    r"^(?P<stamp>\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z)_(?P<duration>\d+)s_"
    r"(?P<run>.+)_(?P<seq>\d{8})(?:_unsynced)?$"
)
SEGMENT_RE = re.compile(
    r"^(?P<stamp>\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z)_(?P<duration>\d+)s_"
    r"(?P<run>.+)_(?P<seq>\d{8})(?:_unsynced)?\.(?:wav|flac)$"
)
# Supported segment-journal major version (contracts/segment-journal/schema.json).
MAX_JOURNAL_VERSION = 1


# ---------------------------------------------------------------------------
# Small readers
# ---------------------------------------------------------------------------


def run(cmd: list[str]) -> str:
    """Return a command's stdout, or an empty string if it cannot run."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout if result.returncode == 0 else ""


def read(path: Path) -> str:
    """Return a file's text, or an empty string if it cannot be read."""
    try:
        return path.read_text()
    except OSError:
        return ""


def parse_key_values(text: str) -> dict[str, int]:
    """Parse ``key value`` lines as cgroup and procfs files print them."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.replace(":", " ").split()
        if len(parts) >= 2 and parts[1].lstrip("-").isdigit():
            values[parts[0]] = int(parts[1])
    return values


# ---------------------------------------------------------------------------
# Containers
# ---------------------------------------------------------------------------


@dataclass
class Container:
    """A running container and the cgroup that holds its processes."""

    name: str
    cgroup: Path


@dataclass
class ContainerSample:
    """One reading of one container."""

    anon_mib: float
    file_mib: float
    pss_mib: float | None
    cpu_usec: int
    written_bytes: int | None


def cgroup_of(pid: int) -> Path | None:
    """Return the cgroup directory of a container's main process."""
    for line in read(Path(f"/proc/{pid}/cgroup")).splitlines():
        if line.startswith("0::"):
            path = CGROUP_ROOT / line[3:].lstrip("/")
            # Podman may place the payload in a "container" child of the scope.
            if path.name == "container":
                path = path.parent
            return path if path.is_dir() else None
    return None


def find_containers(pattern: str) -> list[Container]:
    """List the running containers whose name matches the pattern."""
    raw = run(["podman", "ps", "--format", "json"])
    try:
        entries: Any = json.loads(raw) if raw else []
    except json.JSONDecodeError:
        entries = []
    containers: list[Container] = []
    for entry in entries if isinstance(entries, list) else []:
        names = entry.get("Names") or []
        name = str(names[0]) if names else str(entry.get("Id", ""))[:12]
        if not re.search(pattern, name):
            continue
        cgroup = cgroup_of(int(entry.get("Pid") or 0))
        if cgroup is not None:
            containers.append(Container(name=name, cgroup=cgroup))
    return containers


def cgroup_pids(cgroup: Path) -> set[int]:
    """Return every process in a cgroup and its children."""
    pids: set[int] = set()
    for procs in cgroup.glob("**/cgroup.procs"):
        pids.update(int(p) for p in read(procs).split() if p.isdigit())
    return pids


def sample_container(container: Container) -> ContainerSample:
    """Read memory, CPU and write counters of one container."""
    memory = parse_key_values(read(container.cgroup / "memory.stat"))
    cpu = parse_key_values(read(container.cgroup / "cpu.stat"))
    pids = cgroup_pids(container.cgroup)

    # PSS needs /proc/<pid>/smaps_rollup, which only a process of the same
    # user may read. A container that switches user (a database) hides it.
    pss_kb = 0
    pss_complete = bool(pids)
    for pid in pids:
        rollup = parse_key_values(read(Path(f"/proc/{pid}/smaps_rollup")))
        if "Pss" in rollup:
            pss_kb += rollup["Pss"]
        else:
            pss_complete = False

    written: int | None = None
    io_stat = read(container.cgroup / "io.stat")
    if io_stat.strip():
        written = sum(int(m) for m in re.findall(r"wbytes=(\d+)", io_stat))
    else:
        # The io controller is not delegated to this user: fall back to the
        # per-process counters, which miss processes that already exited.
        per_process = [parse_key_values(read(Path(f"/proc/{pid}/io"))) for pid in pids]
        if per_process and all("write_bytes" in p for p in per_process):
            written = sum(p["write_bytes"] for p in per_process)

    return ContainerSample(
        anon_mib=memory.get("anon", 0) / MIB,
        file_mib=memory.get("file", 0) / MIB,
        pss_mib=pss_kb / 1024 if pss_complete else None,
        cpu_usec=cpu.get("usage_usec", 0),
        written_bytes=written,
    )


# ---------------------------------------------------------------------------
# Host and storage
# ---------------------------------------------------------------------------


@dataclass
class HostSample:
    """One reading of the host."""

    load1: float
    mem_available_mib: float
    cpu_busy: int
    cpu_total: int
    temp_c: float | None
    throttled: str | None


@dataclass
class DiskSample:
    """Cumulative counters of the storage device, as ``/sys/block/*/stat`` keeps them."""

    writes: int
    written_bytes: int
    write_ms: int
    flushes: int
    flush_ms: int


def read_throttled() -> str:
    """Return the firmware's throttling flags, e.g. ``throttled=0x0``.

    On Raspberry Pi OS for Debian 13 the firmware device answers only to root,
    so the unprivileged call fails and the station user's sudo is tried.
    """
    command = ["vcgencmd", "get_throttled"]
    return (run(command) or run(["sudo", "-n", *command])).strip()


def sample_host() -> HostSample:
    """Read load, memory, CPU time, temperature and throttling of the host."""
    load = read(Path("/proc/loadavg")).split()
    meminfo = parse_key_values(read(Path("/proc/meminfo")))
    cpu_line = read(Path("/proc/stat")).splitlines()[:1]
    jiffies = [int(v) for v in cpu_line[0].split()[1:9]] if cpu_line else []
    idle = jiffies[3] + jiffies[4] if len(jiffies) >= 5 else 0
    temp_raw = read(Path("/sys/class/thermal/thermal_zone0/temp")).strip()
    throttled = read_throttled() if shutil.which("vcgencmd") else ""
    return HostSample(
        load1=float(load[0]) if load else 0.0,
        mem_available_mib=meminfo.get("MemAvailable", 0) / 1024,
        cpu_busy=sum(jiffies) - idle,
        cpu_total=sum(jiffies),
        temp_c=int(temp_raw) / 1000 if temp_raw.lstrip("-").isdigit() else None,
        throttled=throttled.removeprefix("throttled=") or None,
    )


def find_disk(path: Path) -> Path | None:
    """Return the sysfs directory of the disk that holds a path."""
    try:
        device = path.stat().st_dev
    except OSError:
        return None
    node = Path(f"/sys/dev/block/{os.major(device)}:{os.minor(device)}")
    if not node.exists():
        # Some filesystems report a device number of their own (btrfs).
        source = run(["findmnt", "-no", "SOURCE", "-T", str(path)]).strip().split("[")[0]
        if not source:
            return None
        node = Path("/sys/class/block") / Path(source).resolve().name
        if not node.exists():
            return None
    node = node.resolve()
    if (node / "partition").exists():
        node = node.parent
    return node if (node / "stat").exists() else None


def parse_disk_stat(text: str) -> DiskSample | None:
    """Parse one line of ``/sys/block/<disk>/stat``."""
    fields = [int(v) for v in text.split() if v.isdigit()]
    if len(fields) < 11:
        return None
    return DiskSample(
        writes=fields[4],
        written_bytes=fields[6] * SECTOR_BYTES,
        write_ms=fields[7],
        # Flush counters exist since Linux 5.5.
        flushes=fields[15] if len(fields) > 16 else 0,
        flush_ms=fields[16] if len(fields) > 16 else 0,
    )


# ---------------------------------------------------------------------------
# Recorder segments
# ---------------------------------------------------------------------------


@dataclass
class Segment:
    """A segment file of the Recorder."""

    start: float
    duration_s: int
    run: str
    seq: int
    size: int
    # Seconds of audio the file holds; None where its header was not read.
    audio_s: float | None = None
    # Seconds of audio the Recorder's journal records as lost immediately before
    # this segment inside its run (frames_lost_before / raw_sample_rate_hz).
    # None when this segment was discovered from disk without a journal line.
    journal_gap_before_s: float | None = None
    # Whether the system clock was synchronised at segment start.
    clock_synced: bool = True
    # Monotonic order in which this entry appeared in the segment journal, if any.
    journal_order: int | None = None


@dataclass
class StreamReport:
    """What one stream of one microphone wrote during the run."""

    segments: int = 0
    missing: int = 0
    restarts: int = 0
    irregular: int = 0
    # Audio missing inside a run, as the time the run took minus the audio
    # its files hold (see analyse_stream). ``short`` counts the segments that
    # hold less than nominal where audio went missing.
    short: int = 0
    lost_s: float = 0.0
    # Files whose samples could not be found, such as the empty ones a power
    # loss leaves behind; they count as holding no audio.
    unreadable: int = 0
    # Segments shorter than nominal inside a stretch whose audio adds up to
    # the time it took: a clock step split the stream, nothing is missing.
    fragments: int = 0
    # Time minus audio across the irregular stretches that lost nothing,
    # signed; within the rounding of the names to the second.
    fragment_offset_s: float = 0.0
    # Seconds without audio where one run ends and the next begins.
    restart_gap_s: float = 0.0
    max_gap_s: float = 0.0
    bytes_written: int = 0
    gb_per_day: float = 0.0


def parse_segment(name: str, size: int) -> Segment | None:
    """Parse a segment's file name; ``None`` for any other file."""
    match = SEGMENT_RE.match(name)
    if match is None:
        return None
    start = datetime.strptime(match["stamp"], "%Y-%m-%dT%H-%M-%SZ").replace(tzinfo=UTC)
    return Segment(
        start=start.timestamp(),
        duration_s=int(match["duration"]),
        run=match["run"],
        seq=int(match["seq"]),
        size=size,
        clock_synced=not name.rsplit(".", 1)[0].endswith("_unsynced"),
    )


def wav_audio_seconds(path: Path, size: int) -> float | None:
    """Return the seconds of audio in a WAV file, from its header and its size.

    Walks the RIFF chunks to the format and to where the samples begin. The
    length comes from the file's size, not from the header's own length
    field, which a file still being written does not carry yet. ``None`` for a
    file that is no PCM WAV or cannot be read.
    """
    frame_bytes = rate = 0
    try:
        with path.open("rb") as handle:
            riff = handle.read(12)
            if riff[:4] != b"RIFF" or riff[8:12] != b"WAVE":
                return None
            offset = 12
            for _ in range(WAV_MAX_CHUNKS):
                handle.seek(offset)
                head = handle.read(8)
                if len(head) < 8:
                    return None
                chunk, length = struct.unpack("<4sI", head)
                if chunk == b"fmt ":
                    fmt = handle.read(16)
                    if len(fmt) < 16:
                        return None
                    _tag, _channels, rate, _byte_rate, frame_bytes = struct.unpack_from(
                        "<HHIIH", fmt
                    )
                elif chunk == b"data":
                    if rate == 0 or frame_bytes == 0:
                        return None
                    return max(size - (offset + 8), 0) / frame_bytes / rate
                # Chunks are padded to an even length.
                offset += 8 + length + (length & 1)
    except OSError:
        return None
    return None


def flac_audio_seconds(path: Path) -> float | None:
    """Return the seconds of audio in a FLAC file from its STREAMINFO block.

    Reads the 4-byte ``fLaC`` marker, the 4-byte metadata block header, and the
    34-byte STREAMINFO block (42 bytes total). ``None`` for a file that is not a
    valid FLAC stream, has unspecified total samples (0), or cannot be read.
    """
    try:
        with path.open("rb") as handle:
            head = handle.read(42)
    except OSError:
        return None
    if len(head) < 42 or head[:4] != b"fLaC":
        return None
    block_type = head[4] & 0x7F
    block_len = int.from_bytes(head[5:8], "big")
    if block_type != 0 or block_len != 34:
        return None
    packed = int.from_bytes(head[18:26], "big")
    sample_rate = packed >> 44
    total_samples = packed & ((1 << 36) - 1)
    if sample_rate == 0 or total_samples == 0:
        return None
    return total_samples / sample_rate


def audio_seconds(path: Path, size: int) -> float | None:
    """Return the seconds of audio in a ``.flac`` or ``.wav`` segment file."""
    suffix = path.suffix.lower()
    if suffix == ".flac":
        return flac_audio_seconds(path)
    if suffix == ".wav":
        return wav_audio_seconds(path, size)
    return None


def _strict_int(value: Any, *, min_value: int) -> int | None:
    """Return ``value`` as an int iff it is a non-bool integer >= ``min_value``."""
    if isinstance(value, bool) or not isinstance(value, int) or value < min_value:
        return None
    return value


def _parse_rfc3339(value: Any) -> float | None:
    """Parse an RFC 3339 UTC timestamp string into Unix epoch seconds."""
    if not isinstance(value, str) or not value:
        return None
    normalized = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


JOURNAL_FILE_DATE_RE = re.compile(r"^segments-(\d{4}-\d{2}-\d{2})\.jsonl$")


def _journal_file_date(name: str) -> date | None:
    """Return the UTC date encoded in ``segments-YYYY-MM-DD.jsonl``, or ``None``."""
    match = JOURNAL_FILE_DATE_RE.match(name)
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


# Same-run clock_reanchor overlap tolerance (matching services/processor/.../indexer.py):
# rate-tracked starts follow the microphone's true rate (up to ±1,000 ppm) while stored
# durations stay nominal, plus bounded phase pull-in (<= 1 ms/s): up to 2 ms per second
# of segment duration, floored at 20 ms.
_SAME_RUN_BOUNDARY_TOLERANCE_S = 0.020
_SAME_RUN_BOUNDARY_TOLERANCE_PPM = 2_000


def _parse_clock_reanchor(
    entry: dict[str, Any], *, run_id: str, sequence: int, clock_synced: bool
) -> tuple[int, float] | None:
    """Validate optional v1.1.0 ``clock_reanchor`` field, returning ``(at_sequence, offset_s)``."""
    raw = entry.get("clock_reanchor")
    if raw is None or not isinstance(raw, dict) or not clock_synced:
        return None
    if raw.get("run_id") != run_id:
        return None
    at_seq = _strict_int(raw.get("at_sequence"), min_value=1)
    if at_seq is None or at_seq != sequence:
        return None
    offset = raw.get("offset_s")
    if isinstance(offset, bool) or not isinstance(offset, int | float) or not math.isfinite(offset):
        return None
    return at_seq, float(offset)


def _read_journal_segments_all(
    workspace_dir: Path, *, since: float | None = None
) -> tuple[dict[tuple[str, str], Segment], set[tuple[str, str]]]:
    """Read v1 segment-journal lines, applying v1.1.0 ``clock_reanchor`` before ``since`` filtering.

    Returns ``(matched_segments, all_journal_keys)`` so callers do not fall back to
    raw filename timestamps for entries whose corrected time precedes ``since``.
    """
    journal_dir = workspace_dir / "journal"
    if not journal_dir.is_dir():
        return {}, set()
    since_day = datetime.fromtimestamp(since, tz=UTC).date() if since is not None else None
    raw_found: dict[tuple[str, str], Segment] = {}
    reanchors: dict[str, tuple[int, float]] = {}
    line_order = 0
    for jpath in sorted(journal_dir.glob("segments-*.jsonl")):
        if since_day is not None:
            file_day = _journal_file_date(jpath.name)
            if file_day is not None and file_day < since_day:
                continue
        try:
            with jpath.open("r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    if not raw_line.endswith("\n"):
                        # Drop trailing crash fragment without newline (segment-journal §2).
                        break
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    version = _strict_int(entry.get("v", 1), min_value=1)
                    if version is None or version > MAX_JOURNAL_VERSION:
                        continue
                    stem = entry.get("segment")
                    stem_match = SEGMENT_STEM_RE.match(stem) if isinstance(stem, str) else None
                    if stem_match is None:
                        continue
                    run_id = entry.get("run_id")
                    sequence = _strict_int(entry.get("sequence"), min_value=0)
                    start_ts = _parse_rfc3339(entry.get("started_at"))
                    frames_lost = _strict_int(entry.get("frames_lost_before"), min_value=0)
                    files_obj = entry.get("files")
                    if (
                        not isinstance(run_id, str)
                        or not run_id
                        or sequence is None
                        or start_ts is None
                        or frames_lost is None
                        or not isinstance(files_obj, dict)
                    ):
                        continue
                    raw_info = files_obj.get("raw")
                    if not isinstance(raw_info, dict):
                        continue
                    raw_rate = _strict_int(raw_info.get("sample_rate_hz"), min_value=1)
                    if raw_rate is None:
                        continue
                    clock_synced_raw = entry.get("clock_synced")
                    clock_synced = (
                        clock_synced_raw
                        if isinstance(clock_synced_raw, bool)
                        else not stem.endswith("_unsynced")
                    )
                    reanchor = _parse_clock_reanchor(
                        entry, run_id=run_id, sequence=sequence, clock_synced=clock_synced
                    )
                    if reanchor is not None and run_id not in reanchors:
                        reanchors[run_id] = reanchor
                    duration_s = int(stem_match["duration"])
                    gap_before_s = frames_lost / raw_rate
                    current_order = line_order
                    line_order += 1
                    for stream_name, finfo in files_obj.items():
                        if not isinstance(stream_name, str) or not isinstance(finfo, dict):
                            continue
                        fname = finfo.get("name")
                        sr = _strict_int(finfo.get("sample_rate_hz"), min_value=1)
                        frames = _strict_int(finfo.get("frames"), min_value=1)
                        size_bytes = _strict_int(finfo.get("size_bytes"), min_value=1)
                        if not isinstance(fname, str) or not fname or sr is None or frames is None:
                            continue
                        if size_bytes is None:
                            continue
                        raw_found[(stream_name, fname)] = Segment(
                            start=start_ts,
                            duration_s=duration_s,
                            run=run_id,
                            seq=sequence,
                            size=size_bytes,
                            audio_s=frames / sr,
                            journal_gap_before_s=gap_before_s,
                            clock_synced=clock_synced,
                            journal_order=current_order,
                        )
        except OSError:
            continue

    # Fallback for legacy v1.0.0 journals (no clock_reanchor field): if a run
    # transitions contiguously from unsynced (seq k) to synced (seq k + 1),
    # infer its wall-clock shift from the exact step across that boundary.
    by_run_probe: dict[str, dict[int, Segment]] = {}
    for (stream_name, _fname), seg in raw_found.items():
        if seg.run in reanchors:
            continue
        run_map = by_run_probe.setdefault(seg.run, {})
        if stream_name == "raw" or seg.seq not in run_map:
            run_map[seg.seq] = seg
    for run_id, seq_map in by_run_probe.items():
        ordered_run = [seq_map[s] for s in sorted(seq_map)]
        for prev, curr in itertools.pairwise(ordered_run):
            if not prev.clock_synced and curr.clock_synced:
                if curr.seq == prev.seq + 1 and prev.audio_s is not None:
                    gap_s = curr.journal_gap_before_s or 0.0
                    inferred_offset_s = curr.start - (prev.start + prev.audio_s + gap_s)
                    reanchors[run_id] = (curr.seq, inferred_offset_s)
                break

    # Apply per-run clock_reanchor offsets to unsynced segments before the re-anchor,
    # rejecting any offset that would overlap another run or the same run's synced suffix
    # (matching the Indexer's overlap guard).
    if reanchors:
        probe_by_run_seq: dict[tuple[str, int], Segment] = {}
        for (stream_name, _fname), seg in raw_found.items():
            rk = (seg.run, seg.seq)
            if stream_name == "raw" or rk not in probe_by_run_seq:
                probe_by_run_seq[rk] = seg

        accepted: dict[str, tuple[int, float]] = {}
        for run_id, (at_seq, offset_s) in reanchors.items():
            candidates = [
                seg
                for (r, s), seg in probe_by_run_seq.items()
                if r == run_id and not seg.clock_synced and s < at_seq
            ]
            if not candidates:
                continue
            others = [seg for (r, s), seg in probe_by_run_seq.items() if r != run_id or s >= at_seq]
            has_overlap = False
            for cand in candidates:
                c_start = cand.start + offset_s
                c_dur_s = cand.audio_s if cand.audio_s is not None else cand.duration_s
                c_end = c_start + c_dur_s
                same_run_tol_s = max(
                    _SAME_RUN_BOUNDARY_TOLERANCE_S,
                    c_dur_s * _SAME_RUN_BOUNDARY_TOLERANCE_PPM / 1_000_000,
                )
                for other in others:
                    o_start = other.start
                    o_end = o_start + (
                        other.audio_s if other.audio_s is not None else other.duration_s
                    )
                    overlap_s = min(c_end, o_end) - max(c_start, o_start)
                    threshold_s = same_run_tol_s if other.run == run_id else 0.0
                    if overlap_s > threshold_s:
                        has_overlap = True
                        break
                if has_overlap:
                    break
            if not has_overlap:
                accepted[run_id] = (at_seq, offset_s)

        for seg in raw_found.values():
            reanchor_info = accepted.get(seg.run)
            if reanchor_info is not None and not seg.clock_synced:
                at_seq, offset_s = reanchor_info
                if seg.seq < at_seq:
                    seg.start += offset_s

    all_keys = set(raw_found)
    if since is None:
        return raw_found, all_keys
    filtered = {key: seg for key, seg in raw_found.items() if seg.start >= since}
    return filtered, all_keys


def read_journal_segments(
    workspace_dir: Path, *, since: float | None = None
) -> dict[tuple[str, str], Segment]:
    """Read complete v1 segment-journal lines for one microphone workspace.

    Returns a mapping from ``(stream_name, filename)`` to :class:`Segment`,
    with v1.1.0 ``clock_reanchor`` offsets already applied to pre-sync
    segments of re-anchored runs whenever the shifted interval does not
    overlap another run or the same run's synced suffix (matching the
    Indexer's overlap guard).  For legacy v1.0.0 journals lacking
    ``clock_reanchor``, the wall-clock step across a contiguous
    ``unsynced -> synced`` boundary is inferred under the same overlap guard
    so historical gap reports stay accurate; note that the Indexer does not
    infer offsets for v1.0.0 journals and leaves those rows ``unsynced`` in
    SQLite, so this diagnostic script and the database can differ on a
    legacy v1.0.0 run's pre-sync timestamps.  Incomplete trailing lines
    without a newline, malformed or undecodable lines, entries with a higher
    major version (``v > 1``), and daily files dated before the UTC day of
    ``since`` are ignored.
    """
    matched, _ = _read_journal_segments_all(workspace_dir, since=since)
    return matched


def _order_segments(segments: list[Segment]) -> list[Segment]:
    """Order segments by run and sequence so backward clock jumps never interleave runs."""
    by_run: dict[str, list[Segment]] = {}
    for seg in segments:
        by_run.setdefault(seg.run, []).append(seg)
    for run_segs in by_run.values():
        run_segs.sort(key=lambda s: (s.seq, s.start))

    def _run_est_start(run_segs: list[Segment]) -> float | None:
        for seg in run_segs:
            if seg.clock_synced:
                return seg.start - (seg.seq - run_segs[0].seq) * seg.duration_s
        return None

    def _run_journal_order(run_segs: list[Segment]) -> int | None:
        orders = [s.journal_order for s in run_segs if s.journal_order is not None]
        return min(orders) if orders else None

    run_items = [
        (run_id, run_segs, _run_est_start(run_segs), _run_journal_order(run_segs))
        for run_id, run_segs in by_run.items()
    ]
    all_have_synced = all(est is not None for _, _, est, _ in run_items)
    all_have_journal = all(order is not None for _, _, _, order in run_items)
    if all_have_synced:
        run_items.sort(
            key=lambda item: (
                item[2] if item[2] is not None else item[1][0].start,
                item[3] if item[3] is not None else 0,
                item[0],
            )
        )
    elif all_have_journal:
        run_items.sort(key=lambda item: (item[3] if item[3] is not None else 0, item[0]))
    else:
        run_items.sort(
            key=lambda item: (
                item[2] if item[2] is not None else item[1][0].start,
                item[0],
            )
        )
    ordered: list[Segment] = []
    for _, run_segs, _, _ in run_items:
        ordered.extend(run_segs)
    return ordered


@dataclass
class _Stretch:
    """Consecutive segments of one run whose starts are off the grid."""

    took_s: float = 0.0
    held_s: float = 0.0
    short: int = 0


def _close_stretch(report: StreamReport, stretch: _Stretch) -> None:
    """Book a stretch as lost audio or as fragments of a continuous stream."""
    deficit = stretch.took_s - stretch.held_s
    if deficit > SEGMENT_TOLERANCE_S:
        report.lost_s += deficit
        report.short += stretch.short
    else:
        report.fragments += stretch.short
        report.fragment_offset_s += deficit


def analyse_stream(segments: list[Segment], elapsed_s: float) -> StreamReport:
    """Count the audio missing in one stream and the gaps between its runs.

    Inside a run the audio lost is the time the run took minus the audio its
    files hold. Where a segment starts on the grid of its predecessor, the
    time it took is the nominal duration, and the loss is exact to the
    sample. Where starts leave the grid, because a segment started late, one
    is missing, or a clock step made the Recorder split the stream into
    fragments, the time is read from the names over the whole stretch until
    the grid returns, within their rounding to the second. A stretch that
    holds its time in audio, within ``SEGMENT_TOLERANCE_S``, lost nothing:
    its short segments are fragments, not short ones. A clock step inside a
    run shows as a gap or an overlap of its size, which the time server's
    log names.

    The last segment of a run is cut short by the stop itself; it ends the
    run and is not judged. A file whose samples cannot be found counts as
    holding no audio, so an empty file left by a power loss is lost audio.
    """
    report = StreamReport(segments=len(segments))
    ordered = _order_segments(segments)
    report.unreadable = sum(1 for s in ordered if s.audio_s is None)
    if ordered and ordered[0].journal_gap_before_s:
        report.lost_s += ordered[0].journal_gap_before_s
        report.max_gap_s = max(report.max_gap_s, ordered[0].journal_gap_before_s)
    stretch: _Stretch | None = None
    for previous, current in itertools.pairwise(ordered):
        took = current.start - previous.start
        held = previous.audio_s or 0.0
        if current.run != previous.run:
            if stretch is not None:
                _close_stretch(report, stretch)
                stretch = None
            report.restarts += 1
            restart_gap = max(took - held, 0.0)
            report.restart_gap_s += restart_gap
            gap = (
                restart_gap
                if current.journal_gap_before_s is not None
                else took - previous.duration_s
            )
            report.max_gap_s = max(report.max_gap_s, gap)
            continue
        is_short = previous.duration_s - held >= SHORT_SEGMENT_S
        skipped = current.seq - previous.seq - 1
        report.missing += max(skipped, 0)
        if (
            current.journal_gap_before_s is not None
            and previous.audio_s is not None
            and skipped == 0
        ):
            if stretch is not None:
                _close_stretch(report, stretch)
                stretch = None
            gap_before = current.journal_gap_before_s
            wall_gap = took - held
            ntp_step = not previous.clock_synced and current.clock_synced
            if not ntp_step and wall_gap - gap_before > JOURNAL_TIMELINE_TOLERANCE_S:
                effective_gap = wall_gap
                report.lost_s += effective_gap
                report.max_gap_s = max(report.max_gap_s, effective_gap)
                report.irregular += 1
                if is_short:
                    report.short += 1
            else:
                report.max_gap_s = max(report.max_gap_s, gap_before)
                if gap_before > 0.0:
                    report.lost_s += gap_before
                    if is_short:
                        report.short += 1
                    if gap_before > SEGMENT_TOLERANCE_S:
                        report.irregular += 1
                elif is_short:
                    report.fragments += 1
                    report.fragment_offset_s += wall_gap
            continue
        gap = took - previous.duration_s
        report.max_gap_s = max(report.max_gap_s, gap)
        if skipped == 0 and abs(gap) <= SEGMENT_TOLERANCE_S:
            if stretch is not None:
                _close_stretch(report, stretch)
                stretch = None
            if is_short:
                report.short += 1
                report.lost_s += previous.duration_s - held
            continue
        report.irregular += skipped == 0
        stretch = stretch or _Stretch()
        stretch.took_s += took
        stretch.held_s += held
        stretch.short += is_short
    if stretch is not None:
        _close_stretch(report, stretch)
    report.lost_s = round(report.lost_s, 2)
    report.fragment_offset_s = round(report.fragment_offset_s, 1)
    report.restart_gap_s = round(report.restart_gap_s, 1)
    report.bytes_written = sum(s.size for s in ordered)
    if elapsed_s > 0:
        report.gb_per_day = report.bytes_written / elapsed_s * 86400 / GB
    return report


def describe_stream(s: StreamReport) -> str:
    """The clauses of a stream's report beyond the audio lost, as one string."""
    parts = []
    if s.unreadable:
        parts.append(f"{s.unreadable} unreadable (counted as empty)")
    if s.fragments:
        parts.append(
            f"{s.fragments} fragments with continuous audio"
            f" ({s.fragment_offset_s:+.1f} s time minus audio)"
        )
    return "".join(f" · {part}" for part in parts)


def scan_streams(workspace: Path, since: float, elapsed_s: float) -> dict[str, StreamReport]:
    """Report every Recorder stream that wrote a segment since the given time.

    Reads the native Recorder's daily ``journal/segments-*.jsonl`` where
    present for exact frame durations and capture-rate gaps, and scans
    ``recorder/*/data/*/*.{flac,wav}`` for unjournaled or legacy segments.
    """
    streams: dict[str, list[Segment]] = {}
    missing_journaled: dict[str, list[Segment]] = {}
    recorder_root = workspace / "recorder"
    if not recorder_root.is_dir():
        return {}
    for ws_dir in sorted(recorder_root.iterdir()):
        if not ws_dir.is_dir():
            continue
        journal_map, journal_all_keys = _read_journal_segments_all(ws_dir, since=since)
        seen: set[tuple[str, str]] = set()
        for path in ws_dir.glob("data/*/*"):
            if path.suffix.lower() not in (".wav", ".flac"):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            stream_name = path.parent.name
            jkey = (stream_name, path.name)
            key = f"{ws_dir.name}/{stream_name}"
            if jkey in journal_map:
                seen.add(jkey)
                jseg = journal_map[jkey]
                if jseg.start >= since:
                    if stat.st_size == jseg.size:
                        streams.setdefault(key, []).append(jseg)
                    else:
                        # Directory size disagrees with the journal: count as unreadable/empty.
                        streams.setdefault(key, []).append(
                            Segment(
                                start=jseg.start,
                                duration_s=jseg.duration_s,
                                run=jseg.run,
                                seq=jseg.seq,
                                size=stat.st_size,
                                audio_s=None,
                                journal_gap_before_s=jseg.journal_gap_before_s,
                                clock_synced=jseg.clock_synced,
                                journal_order=jseg.journal_order,
                            )
                        )
                continue
            if jkey in journal_all_keys:
                # Journaled segment whose (corrected) start precedes `since`: skip fallback.
                continue
            segment = parse_segment(path.name, stat.st_size)
            # A segment belongs to the run if it started after the run did.
            if segment is not None and segment.start >= since:
                segment.audio_s = audio_seconds(path, stat.st_size)
                streams.setdefault(key, []).append(segment)
        for jkey, jseg in journal_map.items():
            if jkey not in seen and jseg.start >= since:
                stream_name, _ = jkey
                key = f"{ws_dir.name}/{stream_name}"
                missing_journaled.setdefault(key, []).append(jseg)
    reports: dict[str, StreamReport] = {}
    for key in sorted(set(streams) | set(missing_journaled)):
        found = streams.get(key, [])
        report = analyse_stream(found, elapsed_s)
        absent = missing_journaled.get(key)
        if absent:
            ordered = _order_segments(found)
            covered_ranges = [
                (prev.run, prev.seq, curr.seq)
                for prev, curr in itertools.pairwise(ordered)
                if curr.run == prev.run and curr.seq > prev.seq + 1
            ]
            extra_lost = 0.0
            for mj in absent:
                if any(run == mj.run and lo < mj.seq < hi for run, lo, hi in covered_ranges):
                    continue
                report.missing += 1
                seg_loss = (mj.audio_s if mj.audio_s is not None else float(mj.duration_s)) + (
                    mj.journal_gap_before_s or 0.0
                )
                extra_lost += seg_loss
                report.max_gap_s = max(report.max_gap_s, seg_loss)
            if extra_lost:
                report.lost_s = round(report.lost_s + extra_lost, 2)
        reports[key] = report
    return reports


# ---------------------------------------------------------------------------
# Run and summary
# ---------------------------------------------------------------------------


@dataclass
class Sample:
    """Everything read at one point in time."""

    t: float
    host: HostSample
    disk: DiskSample | None
    containers: dict[str, ContainerSample] = field(default_factory=dict)


def take_sample(pattern: str, disk: Path | None) -> Sample:
    """Read host, storage and every matching container once."""
    return Sample(
        t=time.time(),
        host=sample_host(),
        disk=parse_disk_stat(read(disk / "stat")) if disk is not None else None,
        containers={c.name: sample_container(c) for c in find_containers(pattern)},
    )


def mean(values: list[float]) -> float:
    """Arithmetic mean; zero for an empty list."""
    return sum(values) / len(values) if values else 0.0


def summarise_containers(samples: list[Sample]) -> dict[str, dict[str, float | None]]:
    """Reduce each container's samples to mean and peak values."""
    summary: dict[str, dict[str, float | None]] = {}
    names = sorted({name for s in samples for name in s.containers})
    for name in names:
        present = [(s.t, s.containers[name]) for s in samples if name in s.containers]
        readings = [c for _, c in present]
        cpu: list[float] = []
        for (t0, c0), (t1, c1) in itertools.pairwise(present):
            # A lower counter means the container was replaced in between.
            if t1 > t0 and c1.cpu_usec >= c0.cpu_usec:
                cpu.append((c1.cpu_usec - c0.cpu_usec) / (t1 - t0) / 10_000)
        pss = [c.pss_mib for c in readings if c.pss_mib is not None]
        first, last = readings[0].written_bytes, readings[-1].written_bytes
        written = (last - first) / MIB if first is not None and last is not None else None
        summary[name] = {
            "anon_mib_mean": mean([c.anon_mib for c in readings]),
            "anon_mib_max": max(c.anon_mib for c in readings),
            "file_mib_mean": mean([c.file_mib for c in readings]),
            "pss_mib_mean": mean(pss) if len(pss) == len(readings) else None,
            "cpu_percent_mean": mean(cpu),
            "cpu_percent_max": max(cpu, default=0.0),
            "written_mib": written if written is None or written >= 0 else None,
            "samples": float(len(readings)),
        }
    return summary


def summarise_host(samples: list[Sample]) -> dict[str, Any]:
    """Reduce the host and storage samples of a run."""
    first, last = samples[0], samples[-1]
    elapsed = max(last.t - first.t, 1e-9)
    total = last.host.cpu_total - first.host.cpu_total
    temps = [s.host.temp_c for s in samples if s.host.temp_c is not None]
    summary: dict[str, Any] = {
        "elapsed_s": round(elapsed, 1),
        "cpu_percent_of_all_cores": (
            (last.host.cpu_busy - first.host.cpu_busy) / total * 100 if total > 0 else 0.0
        ),
        "load1_mean": mean([s.host.load1 for s in samples]),
        "mem_available_mib_min": min(s.host.mem_available_mib for s in samples),
        "temp_c_max": max(temps, default=None),
        "throttled_values": sorted({s.host.throttled for s in samples if s.host.throttled}),
    }
    if first.disk is not None and last.disk is not None:
        writes = last.disk.writes - first.disk.writes
        flushes = last.disk.flushes - first.disk.flushes
        written = last.disk.written_bytes - first.disk.written_bytes
        summary["disk"] = {
            "written_mib": written / MIB,
            "written_gb_per_day": written / elapsed * 86400 / GB,
            "writes_per_s": writes / elapsed,
            "ms_per_write": (last.disk.write_ms - first.disk.write_ms) / writes if writes else 0.0,
            "flushes_per_s": flushes / elapsed,
            "ms_per_flush": (
                (last.disk.flush_ms - first.disk.flush_ms) / flushes if flushes else 0.0
            ),
        }
    return summary


def station_info(workspace: Path | None, disk: Path | None) -> dict[str, Any]:
    """Describe the machine the measurement ran on."""
    meminfo = parse_key_values(read(Path("/proc/meminfo")))
    return {
        "model": read(Path("/proc/device-tree/model")).strip("\x00\n") or platform.machine(),
        "machine": platform.machine(),
        "kernel": platform.release(),
        "cpus": os.cpu_count(),
        "mem_total_mib": round(meminfo.get("MemTotal", 0) / 1024),
        "podman": run(["podman", "--version"]).strip(),
        "workspace": str(workspace) if workspace else None,
        "disk": disk.name if disk else None,
    }


def fmt(value: float | None, digits: int = 0) -> str:
    """Format a number for the table; a dash when it is unknown."""
    return "-" if value is None else f"{value:.{digits}f}"


def print_summary(result: dict[str, Any]) -> None:
    """Print the summary table of a finished run."""
    info, host = result["station"], result["host"]
    print(f"\nStation: {info['model']} · {info['mem_total_mib']} MiB RAM · {info['kernel']}")
    print(f"Run: {result['label']} · {host['elapsed_s']} s · {result['sample_count']} samples\n")

    rows: list[list[str]] = [
        ["container", "anon MiB", "peak", "cache MiB", "PSS MiB", "CPU %", "peak", "MiB out"]
    ]
    for name, c in result["containers"].items():
        rows.append(
            [
                str(name),
                fmt(c["anon_mib_mean"]),
                fmt(c["anon_mib_max"]),
                fmt(c["file_mib_mean"]),
                fmt(c["pss_mib_mean"]),
                fmt(c["cpu_percent_mean"], 1),
                fmt(c["cpu_percent_max"], 1),
                fmt(c["written_mib"]),
            ]
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        numbers = [value.rjust(width) for value, width in zip(row[1:], widths[1:], strict=True)]
        print("  ".join([row[0].ljust(widths[0]), *numbers]))
    total = sum(c["anon_mib_mean"] or 0.0 for c in result["containers"].values())
    print(f"\nPrivate memory of all containers: {total:.0f} MiB (CPU % is of one core)")

    print(
        f"Host: {host['cpu_percent_of_all_cores']:.1f} % of all cores"
        f" · load {host['load1_mean']:.2f}"
        f" · least available memory {host['mem_available_mib_min']:.0f} MiB"
        f" · peak {fmt(host['temp_c_max'], 1)} °C"
        f" · throttled {', '.join(host['throttled_values']) or '-'}"
    )
    disk = host.get("disk")
    if disk:
        print(
            f"Storage ({info['disk']}): {disk['written_mib']:.0f} MiB written"
            f" = {disk['written_gb_per_day']:.1f} GB/day"
            f" · {disk['writes_per_s']:.1f} writes/s at {disk['ms_per_write']:.1f} ms"
            f" · {disk['flushes_per_s']:.2f} flushes/s at {disk['ms_per_flush']:.1f} ms"
        )
    for key, s in result["streams"].items():
        print(
            f"Stream {key}: {s['segments']} segments · {s['missing']} missing"
            f" · {s['restarts']} restarts · {s['irregular']} irregular"
            f" · {s['lost_s']:.2f} s of audio lost in {s['short']} short segments"
            f"{describe_stream(StreamReport(**s))}"
            f" · largest gap {s['max_gap_s']:.1f} s · {s['gb_per_day']:.1f} GB/day"
        )


def print_audio_loss(streams: dict[str, StreamReport]) -> None:
    """Print for each stream the audio missing since a given moment.

    The lost seconds are the time each run took minus the audio its files
    hold (analyse_stream). A segment appears once its successor exists, so
    the newest run shows about twenty seconds after its Recorder started.
    """
    if not streams:
        print("No segment was written since then.")
    for key, s in streams.items():
        print(
            f"Stream {key}: {s.lost_s:.2f} s of audio lost in {s.short} short"
            f" and {s.missing} missing segments{describe_stream(s)}"
            f" · {s.restart_gap_s:.1f} s without audio across {s.restarts} restarts"
            f" · {s.segments} segments"
        )


def workspace_from_env_file(env_file: Path) -> Path | None:
    """Read ``SILVASONIC_WORKSPACE_PATH`` from a ``.env`` file."""
    for line in read(env_file).splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "SILVASONIC_WORKSPACE_PATH" and value.strip():
            return Path(value.strip().strip("\"'")).expanduser()
    return None


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--duration", type=float, default=1800.0, help="seconds to measure")
    parser.add_argument("--interval", type=float, default=10.0, help="seconds between samples")
    parser.add_argument("--label", default="run", help="name of this run, used in the file name")
    parser.add_argument(
        "--containers", default="^silvasonic", help="regular expression on container names"
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="workspace root (default: SILVASONIC_WORKSPACE_PATH from ./.env)",
    )
    parser.add_argument("--out", type=Path, default=None, help="JSON file to write")
    parser.add_argument(
        "--audio-loss-since",
        type=float,
        default=None,
        metavar="EPOCH",
        help=(
            "measure nothing; report the audio missing in segments started since this Unix time "
            "(for journaled native streams, files already pruned by the Janitor inside the window "
            "cannot be told apart from lost files and count as missing)"
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Measure for the requested duration, then print and save the result."""
    args = parse_args(sys.argv[1:] if argv is None else argv)
    workspace: Path | None = args.workspace or workspace_from_env_file(Path(".env"))
    if args.audio_loss_since is not None:
        if workspace is None:
            print("No workspace: pass --workspace or run beside .env.", file=sys.stderr)
            return 2
        print_audio_loss(scan_streams(workspace, args.audio_loss_since, 0.0))
        return 0
    disk = find_disk(workspace if workspace and workspace.exists() else Path.cwd())

    stop = False

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    started = time.time()
    deadline = time.monotonic() + args.duration
    samples: list[Sample] = []
    print(f"Measuring for {args.duration:.0f} s, one sample every {args.interval:.0f} s ...")
    while True:
        tick = time.monotonic()
        samples.append(take_sample(args.containers, disk))
        if stop or tick >= deadline:
            break
        # Sleep in short steps so a signal ends the run promptly.
        wake = min(tick + args.interval, deadline)
        while not stop and time.monotonic() < wake:
            time.sleep(min(0.5, max(wake - time.monotonic(), 0.0)))

    if not any(s.containers for s in samples):
        print(f"No running container matches {args.containers!r}.", file=sys.stderr)
    elapsed = samples[-1].t - samples[0].t
    streams = scan_streams(workspace, started, elapsed) if workspace else {}
    result: dict[str, Any] = {
        "label": args.label,
        "started_at": datetime.fromtimestamp(started, UTC).isoformat(timespec="seconds"),
        "station": station_info(workspace, disk),
        "sample_count": len(samples),
        "host": summarise_host(samples),
        "containers": summarise_containers(samples),
        "streams": {key: asdict(report) for key, report in streams.items()},
        "samples": [asdict(s) for s in samples],
    }
    print_summary(result)

    stamp = datetime.fromtimestamp(started, UTC).strftime("%Y%m%dT%H%M%SZ")
    out: Path = args.out or Path(f"measure_{args.label}_{stamp}.json")
    out.write_text(json.dumps(result, indent=1))
    print(f"\nAll samples: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
