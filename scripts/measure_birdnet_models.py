#!/usr/bin/env python3
r"""Measure the BirdNET models on the station beside the running Recorder, and evaluate them.

Runs on the station with the system Python, standard library only, like
``measure_station.py``, whose readers it uses.  Each model runs once in a
one-off container of the worker's image (``birdnet_model_probe.py``), over
a copy of last night's recordings, with no database: its results go to a
JSON file.  The Recorder keeps running and is watched; the first segment it
loses, or an OOM kill in a Recorder, stops the run at once.

    python3 scripts/measure_birdnet_models.py pick --since 2026-12-07T15:00 \\
        --until 2026-12-08T07:00 --hours 2 --dest /var/tmp/silvasonic-birdnet-audio
    python3 scripts/measure_birdnet_models.py run --audio /var/tmp/silvasonic-birdnet-audio \\
        --out /var/tmp/silvasonic-birdnet-measure --lat 54.3 --lon 10.1
    python3 scripts/measure_birdnet_models.py evaluate --out /var/tmp/silvasonic-birdnet-measure

The probe container gets 1536 MiB, one CPU, ``oom_score_adj`` 500, ``nice``
19 and the idle I/O class, and no network.  ``evaluate`` writes ``report.md``
and ``listen.csv`` (20 detections a model for listening) beside the results:
real-time factor, peak memory (private and with page cache), CPU, the limit
ADR-0020 derives (1.5 times the private peak, in 64 MiB steps), the model
``auto`` would choose with those limits on a 4 GB and an 8 GB Pi, and the
species each model finds.

Part 2, the 8 GB Pi held to 4 GB (``mem=4G`` on the kernel line) with the
bat worker on, is prepared only: ``part2`` prints the steps and says whether
the kernel line has it.  The reboot it needs is Kyell's decision.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import shutil
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from measure_station import (
    CGROUP_ROOT,
    cgroup_of,
    parse_key_values,
    parse_segment,
    read,
    run,
    scan_streams,
    workspace_from_env_file,
)

MIB = 1024 * 1024
IMAGE = "localhost/silvasonic_birdnet:latest"
PROBE = Path(__file__).resolve().parent / "birdnet_model_probe.py"
#: Best first, as ``silvasonic.core.schemas.birdnet_models.BY_QUALITY``.
MODELS = (
    "birdnet-plus-3.0-12k",
    "birdnet-plus-3.0-12k-fp16",
    "birdnet-plus-3.0-10k-bnl",
)
PROBE_MEMORY = "1536m"
#: How often the probe's cgroup and the Recorder's segments are read.
SAMPLE_S = 1.0
RECORDER_CHECK_S = 10.0
#: Native systemd unit limits per host RAM class, as ``controller/birdnet_model.py``
#: and ``silvasonic-memory-class.service`` enforce (a unit test holds them equal).
MEMORY_CLASS_THRESHOLD_MIB = 4096
FOUR_GB_LIMIT_MIB = 768
EIGHT_GB_LIMIT_MIB = 1152
BOARDS = {"Pi 5, 4 GB": 4030, "Pi 5, 8 GB": 8062}


# ---------------------------------------------------------------------------
# pick
# ---------------------------------------------------------------------------


def pick(workspace: Path, since: float, until: float, hours: float, dest: Path) -> int:
    """Copy processed 48 kHz segments, spread evenly over ``since`` to ``until``.

    Copies, never moves: the station's files stay as they are.
    """
    found: list[tuple[float, Path]] = []
    for path in workspace.glob("recorder/*/data/processed/*"):
        if not path.is_file():
            continue
        segment = parse_segment(path.name, 0)
        if segment is not None and since <= segment.start < until:
            found.append((segment.start, path))
    found.sort()
    if not found:
        print("no processed segments in that window", file=sys.stderr)
        return 1
    per_segment = parse_segment(found[0][1].name, 0)
    duration = per_segment.duration_s if per_segment else 10
    wanted = max(1, int(hours * 3600 / duration))
    step = max(1, len(found) // wanted)
    chosen = found[::step][:wanted]
    dest.mkdir(parents=True, exist_ok=True)
    for _, path in chosen:
        shutil.copy2(path, dest / path.name)
    print(f"copied {len(chosen)} of {len(found)} segments to {dest}")
    return 0


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


@dataclass
class CgroupSample:
    """One reading of the probe container."""

    t: float
    current_mib: float
    peak_mib: float
    anon_mib: float
    file_mib: float
    cpu_usec: int


@dataclass
class RecorderWatch:
    """What the Recorders did while one model ran."""

    oom_kill: dict[str, int] = field(default_factory=dict)
    nr_throttled: dict[str, int] = field(default_factory=dict)
    lost_s: float = 0.0
    missing: int = 0
    aborted: str = ""


SYSTEMD_RECORDER_GLOB = "silvasonic-recorder@*.service"


def parse_systemd_recorder_units(
    raw: str,
    *,
    cgroup_root: Path | None = None,
) -> dict[str, Path]:
    """Extract cgroup directories for active ``silvasonic-recorder@*.service`` units."""
    root = CGROUP_ROOT if cgroup_root is None else cgroup_root
    found: dict[str, Path] = {}
    stanza: dict[str, str] = {}

    def flush() -> None:
        if not stanza:
            return
        unit_id = stanza.get("Id", "").strip()
        if unit_id and stanza.get("ActiveState", "").strip() == "active":
            cgroup: Path | None = None
            cg_rel = stanza.get("ControlGroup", "").strip().lstrip("/")
            if cg_rel:
                candidate = root / cg_rel
                if candidate.is_dir():
                    cgroup = candidate
            if cgroup is None:
                pid_raw = stanza.get("MainPID", "").strip()
                if pid_raw.isdigit() and int(pid_raw) > 0:
                    cgroup = cgroup_of(int(pid_raw))
            if cgroup is not None:
                found[unit_id] = cgroup
        stanza.clear()

    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            flush()
            continue
        if "=" in stripped:
            key, value = stripped.split("=", 1)
            if key == "Id" and "Id" in stanza:
                flush()
            stanza[key] = value
    flush()
    return found


def recorder_cgroups() -> dict[str, Path]:
    """The cgroup of every active native Recorder systemd unit."""
    raw = run(
        [
            "systemctl",
            "show",
            SYSTEMD_RECORDER_GLOB,
            "--property=Id,ActiveState,MainPID,ControlGroup",
            "--no-pager",
        ]
    )
    return parse_systemd_recorder_units(raw)


def recorder_counters(cgroups: dict[str, Path]) -> tuple[dict[str, int], dict[str, int]]:
    """``oom_kill`` and ``nr_throttled`` of each Recorder."""
    oom = {
        n: parse_key_values(read(c / "memory.events")).get("oom_kill", 0)
        for n, c in cgroups.items()
    }
    throttled = {
        n: parse_key_values(read(c / "cpu.stat")).get("nr_throttled", 0) for n, c in cgroups.items()
    }
    return oom, throttled


def sample_cgroup(cgroup: Path, t: float) -> CgroupSample | None:
    """Read the probe's memory and CPU; None once its cgroup is gone."""
    current = read(cgroup / "memory.current").strip()
    if not current.isdigit():
        return None
    stat = parse_key_values(read(cgroup / "memory.stat"))
    peak = read(cgroup / "memory.peak").strip()
    return CgroupSample(
        t=t,
        current_mib=int(current) / MIB,
        peak_mib=int(peak) / MIB if peak.isdigit() else 0.0,
        anon_mib=stat.get("anon", 0) / MIB,
        file_mib=stat.get("file", 0) / MIB,
        cpu_usec=parse_key_values(read(cgroup / "cpu.stat")).get("usage_usec", 0),
    )


def recorder_loss(workspace: Path, since: float) -> tuple[float, int]:
    """Audio lost and segments missing in every Recorder stream since ``since``."""
    streams = scan_streams(workspace, since, time.time() - since)
    return (
        sum(s.lost_s for s in streams.values()),
        sum(s.missing for s in streams.values()),
    )


def probe_command(model: str, audio: Path, out: Path, lat: float, lon: float) -> list[str]:
    """The one-off container of one model."""
    return [
        "podman", "run", "-d", "--pull=never", "--network=none",
        f"--name=silvasonic-birdnet-measure-{model}",
        f"--memory={PROBE_MEMORY}", f"--memory-swap={PROBE_MEMORY}",
        "--cpus=1", "--oom-score-adj=500",
        "-v", f"{audio}:/audio:ro,z", "-v", f"{out}:/out:z", "-v", f"{PROBE}:/probe/probe.py:ro,z",
        "--entrypoint=nice", IMAGE,
        "-n", "19", "ionice", "-c", "3", "python", "/probe/probe.py",
        model, "/audio", f"/out/{model}.json", "--lat", str(lat), "--lon", str(lon),
    ]  # fmt: skip


def run_model(model: str, args: argparse.Namespace, workspace: Path) -> RecorderWatch:
    """Run one model to its end, or until a Recorder loses audio."""
    name = f"silvasonic-birdnet-measure-{model}"
    run(["podman", "rm", "-f", name])
    recorders = recorder_cgroups()
    oom0, throttled0 = recorder_counters(recorders)
    since = time.time()
    subprocess.run(probe_command(model, args.audio, args.out, args.lat, args.lon), check=True)
    pid = int(run(["podman", "inspect", "--format", "{{.State.Pid}}", name]).strip() or 0)
    cgroup = cgroup_of(pid)
    samples: list[CgroupSample] = []
    watch = RecorderWatch()
    next_check = since + RECORDER_CHECK_S
    while run(["podman", "inspect", "--format", "{{.State.Running}}", name]).strip() == "true":
        if cgroup is not None and (sample := sample_cgroup(cgroup, time.time() - since)):
            samples.append(sample)
        if time.time() >= next_check:
            next_check += RECORDER_CHECK_S
            watch.lost_s, watch.missing = recorder_loss(workspace, since)
            oom, _ = recorder_counters(recorders)
            killed = {n: oom[n] - oom0.get(n, 0) for n in oom if oom[n] > oom0.get(n, 0)}
            if watch.lost_s > 0 or watch.missing > 0 or killed:
                watch.aborted = (
                    f"Recorder lost {watch.lost_s:.1f} s, {watch.missing} segments missing,"
                    f" OOM kills {killed or 0}"
                )
                run(["podman", "stop", "-t", "2", name])
                break
        time.sleep(SAMPLE_S)
    oom, throttled = recorder_counters(recorders)
    watch.oom_kill = {n: oom[n] - oom0.get(n, 0) for n in oom}
    watch.nr_throttled = {n: throttled[n] - throttled0.get(n, 0) for n in throttled}
    if not watch.aborted:
        watch.lost_s, watch.missing = recorder_loss(workspace, since)
    exit_code = run(["podman", "inspect", "--format", "{{.State.ExitCode}}", name]).strip()
    oom_killed = run(["podman", "inspect", "--format", "{{.State.OOMKilled}}", name]).strip()
    run(["podman", "rm", "-f", name])
    record = {
        "model": model,
        "exit_code": exit_code,
        "oom_killed": oom_killed == "true",
        "wall_s": round(time.time() - since, 1),
        "samples": [asdict(s) for s in samples],
        "recorder": asdict(watch),
    }
    (args.out / f"{model}.cgroup.json").write_text(json.dumps(record), encoding="utf-8")
    return watch


def run_all(args: argparse.Namespace) -> int:
    """Each model in turn; stop at the first loss."""
    workspace = workspace_from_env_file(args.env_file)
    if workspace is None:
        print(f"no SILVASONIC_WORKSPACE_PATH in {args.env_file}", file=sys.stderr)
        return 1
    if args.part2 and not part2_active():
        print("part 2 needs mem=4G on the kernel line: see 'part2'", file=sys.stderr)
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    for model in args.models:
        print(f"{datetime.now(UTC):%H:%M:%S} {model} ...", flush=True)
        watch = run_model(model, args, workspace)
        if watch.aborted:
            print(f"STOPPED: {watch.aborted}", file=sys.stderr)
            return 2
    print("done; evaluate with: measure_birdnet_models.py evaluate --out", args.out)
    return 0


# ---------------------------------------------------------------------------
# evaluate
# ---------------------------------------------------------------------------


def limit_for(private_peak_mib: float) -> int:
    """ADR-0020's limit: 1.5 times the private peak, rounded up to 64 MiB."""
    return math.ceil(1.5 * private_peak_mib / 64) * 64


def auto_choice(limits: Mapping[str, int], board_mib: int, *, bats: bool = False) -> str | None:
    """What ``auto`` would choose with these limits under the board's native unit limit.

    On native systemd stations, ``silvasonic-birdnet.service`` carries a fixed
    ``MemoryMax`` per host RAM class (``768 MiB`` up to ``4096 MiB``, ``1152 MiB``
    above), independent of whether the bat worker is enabled.
    """
    _ = bats
    budget = EIGHT_GB_LIMIT_MIB if board_mib > MEMORY_CLASS_THRESHOLD_MIB else FOUR_GB_LIMIT_MIB
    for model in MODELS:
        if model in limits and limits[model] <= budget:
            return model
    return None


def species_at(detections: list[dict[str, Any]], threshold: float) -> Counter[str]:
    """Detections per species at or above ``threshold``."""
    return Counter(d["scientific_name"] for d in detections if d["confidence"] >= threshold)


def summarise(result: dict[str, Any], cgroup: dict[str, Any]) -> dict[str, Any]:
    """One model's numbers."""
    samples = cgroup.get("samples", [])
    cpu_s = (samples[-1]["cpu_usec"] - samples[0]["cpu_usec"]) / 1e6 if len(samples) > 1 else 0.0
    span = samples[-1]["t"] - samples[0]["t"] if len(samples) > 1 else 0.0
    anon = max((s["anon_mib"] for s in samples), default=0.0)
    return {
        "model": result["model"],
        "audio_h": result["audio_s"] / 3600,
        "rtf": result["analysis_s"] / result["audio_s"] if result["audio_s"] else 0.0,
        "anon_peak_mib": anon,
        "cgroup_peak_mib": max((s["peak_mib"] for s in samples), default=0.0),
        "vm_hwm_mib": result["vm_hwm_mib"],
        "cpu_cores": cpu_s / span if span else 0.0,
        "limit_mib": limit_for(max(anon, result["vm_hwm_mib"])),
        "oom_killed": cgroup.get("oom_killed", False),
        "recorder": cgroup.get("recorder", {}),
    }


def evaluate(out: Path, sample_size: int = 20) -> str:
    """Write ``report.md`` and ``listen.csv``; return the report."""
    results = {
        m: json.loads((out / f"{m}.json").read_text())
        for m in MODELS
        if (out / f"{m}.json").exists()
    }
    cgroups = {
        m: json.loads(p.read_text()) if (p := out / f"{m}.cgroup.json").exists() else {}
        for m in results
    }
    rows = [summarise(results[m], cgroups[m]) for m in results]
    limits = {r["model"]: r["limit_mib"] for r in rows}
    lines = [
        f"# BirdNET models on the station ({datetime.now(UTC):%Y-%m-%d})",
        "",
        "| model | audio h | real-time factor | private peak MiB | peak with cache MiB"
        " | VmHWM MiB | CPU cores | limit (1.5 x) MiB | OOM"
        " | Recorder lost s / missing / throttled |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for r in rows:
        rec = r["recorder"]
        lines.append(
            f"| {r['model']} | {r['audio_h']:.2f} | {r['rtf']:.3f} | {r['anon_peak_mib']:.0f}"
            f" | {r['cgroup_peak_mib']:.0f} | {r['vm_hwm_mib']:.0f} | {r['cpu_cores']:.2f}"
            f" | {r['limit_mib']} | {'yes' if r['oom_killed'] else 'no'}"
            f" | {rec.get('lost_s', 0):.1f} / {rec.get('missing', 0)}"
            f" / {sum(rec.get('nr_throttled', {}).values())} |"
        )
    lines += ["", "## What `auto` would choose with these limits", ""]
    for board, mib in BOARDS.items():
        for bats in (False, True):
            choice = auto_choice(limits, mib, bats=bats) or "none (hold)"
            lines.append(f"- {board}, bat worker {'on' if bats else 'off'}: {choice}")
    lines += ["", "## Species", ""]
    found = {
        m: {t: species_at(r["detections"], t) for t in (0.5, 0.25)} for m, r in results.items()
    }
    for threshold in (0.5, 0.25):
        lines.append(f"At {threshold} or more:")
        for model, by_t in found.items():
            top = ", ".join(f"{s} {n}" for s, n in by_t[threshold].most_common(10))
            lines.append(f"- {model}: {len(by_t[threshold])} species. Top: {top}")
        lines.append("")
    if "birdnet-plus-3.0-12k" in found:
        full = set(found["birdnet-plus-3.0-12k"][0.5])
        for model, by_t in found.items():
            if model == "birdnet-plus-3.0-12k":
                continue
            other = set(by_t[0.5])
            lines.append(
                f"- {model} against 12K at 0.5: both {len(other & full)},"
                f" only {model} {sorted(other - full)}, only 12K {sorted(full - other)}"
            )
    report = "\n".join(lines) + "\n"
    (out / "report.md").write_text(report, encoding="utf-8")
    write_listen(out / "listen.csv", results, sample_size)
    return report


def write_listen(path: Path, results: dict[str, dict[str, Any]], size: int) -> None:
    """``size`` detections a model at 0.5 or more, drawn with a fixed seed, for listening."""
    draw = random.Random(0)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["model", "file", "offset_s", "scientific_name", "common_name_de", "confidence"]
        )
        for model, result in results.items():
            strong = [d for d in result["detections"] if d["confidence"] >= 0.5]
            for d in draw.sample(strong, min(size, len(strong))):
                writer.writerow([model, d["file"], d["offset_s"], d["scientific_name"],
                                 d["common_name_de"], d["confidence"]])  # fmt: skip


# ---------------------------------------------------------------------------
# part 2
# ---------------------------------------------------------------------------


def part2_active() -> bool:
    """Whether the kernel runs with ``mem=4G``."""
    return "mem=4G" in read(Path("/proc/cmdline")).split()


def part2() -> int:
    """Print the steps of part 2 and whether the kernel line has ``mem=4G``."""
    print(
        "Part 2: the 8 GB Pi as a 4 GB one, with the bat worker on. Needs Kyell's word for the"
        " reboot.\n"
        "  1. Append ' mem=4G' to the single line of /boot/firmware/cmdline.txt (keep a copy).\n"
        "  2. Reboot. Check MemTotal in /proc/meminfo: about 4030 MiB.\n"
        "  3. Switch the bats module on (API or modules table); let the stack settle 10 min.\n"
        "  4. run --part2 with the same --audio, a new --out; then evaluate.\n"
        "  5. Remove ' mem=4G' again and reboot.\n"
        f"Kernel line now: {'mem=4G is set' if part2_active() else 'no mem=4G'}"
    )
    return 0


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def parse_moment(text: str) -> float:
    """An ISO time, UTC where it names no zone, as a timestamp."""
    moment = datetime.fromisoformat(text)
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()


def main(argv: list[str] | None = None) -> int:
    """Pick, run, evaluate or print part 2."""
    parser = argparse.ArgumentParser(description="Measure and evaluate the BirdNET models.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("pick")
    p.add_argument("--since", type=parse_moment, required=True)
    p.add_argument("--until", type=parse_moment, required=True)
    p.add_argument("--hours", type=float, default=2.0)
    p.add_argument("--dest", type=Path, required=True)
    p.add_argument("--env-file", type=Path, default=Path(".env"))
    r = sub.add_parser("run")
    r.add_argument("--audio", type=Path, required=True)
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--lat", type=float, required=True)
    r.add_argument("--lon", type=float, required=True)
    r.add_argument("--models", nargs="+", choices=MODELS, default=list(MODELS[::-1]))
    r.add_argument("--env-file", type=Path, default=Path(".env"))
    r.add_argument("--part2", action="store_true")
    e = sub.add_parser("evaluate")
    e.add_argument("--out", type=Path, required=True)
    sub.add_parser("part2")
    args = parser.parse_args(argv)
    if args.command == "pick":
        workspace = workspace_from_env_file(args.env_file)
        if workspace is None:
            print(f"no SILVASONIC_WORKSPACE_PATH in {args.env_file}", file=sys.stderr)
            return 1
        return pick(workspace, args.since, args.until, args.hours, args.dest)
    if args.command == "run":
        return run_all(args)
    if args.command == "evaluate":
        print(evaluate(args.out))
        return 0
    return part2()


if __name__ == "__main__":
    raise SystemExit(main())
