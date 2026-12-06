#!/usr/bin/env python3
"""Compare what two container images hold: configuration, packages, files.

A change to a Containerfile that must not change the image a station runs
(a test stage, a reordered stage) is shown with this: build the image
before and after, then

    python3 scripts/compare_images.py BEFORE AFTER --allow /app/uv.lock ...

It compares, for each image:

- its configuration (``podman image inspect``: Env, Entrypoint, Cmd,
  ExposedPorts, WorkingDir, User, Labels, Healthcheck, StopSignal ...),
  except the build label each ``just ci`` run sets;
- the Debian packages (``dpkg-query``) and the Python distributions of
  ``/app/.venv``;
- every entry under ``/usr``, ``/app`` and ``/etc``: the SHA-256 of a file,
  the target of a link, and the type, mode (setuid bits included), owner and
  group of each, directories and other nodes too.

It prints what differs and exits 0 when nothing differs but the paths given
with ``--allow`` (sources the Containerfile copies, which a change to them
changes by definition), else 1. Left out, since they say nothing about the
image: ``/etc/hostname``, ``/etc/hosts`` and ``/etc/resolv.conf``, which
Podman mounts into every container, and ``uv_cache.json``, where uv notes
the time it built a local package (as the line on it in that package's
``RECORD``), which every rebuild changes. Not compared: other paths
(``/var``, ``/root``, ``/opt``), extended attributes and file capabilities.

The listing runs in the image with its own ``python3`` (the project's images
are Python images), without a network and never pulling.

Strictly relies on the Python Standard Library (no .venv required).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Mapping

# The build label every `just ci` run gives its images (scripts/build.py).
BUILD_LABEL = "org.silvasonic.build"

ROOTS = ("/usr", "/app", "/etc")

# What the listing prints, one JSON array per line: [kind, name, value].
LISTER = r"""
import glob, hashlib, json, os, stat, subprocess, sys

SKIP = {"/etc/hostname", "/etc/hosts", "/etc/resolv.conf"}

def emit(kind, name, value):
    print(json.dumps([kind, name, value]))

try:
    out = subprocess.run(["dpkg-query", "-W", "-f=${Package}\t${Version}\n"],
                         capture_output=True, text=True, check=True).stdout
    for line in out.splitlines():
        package, version = line.split("\t")
        emit("dpkg", package, version)
except FileNotFoundError:
    pass

import importlib.metadata as metadata
for site in glob.glob("/app/.venv/lib/python*/site-packages"):
    for dist in metadata.distributions(path=[site]):
        emit("venv", dist.metadata["Name"].lower(), dist.version)

def digest(path):
    h = hashlib.sha256()
    if os.path.basename(path) == "RECORD":
        with open(path, "rb") as f:
            for line in f:
                if b"/uv_cache.json," not in line:
                    h.update(line)
        return h.hexdigest()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()

def entry(path):
    if path in SKIP or os.path.basename(path) == "uv_cache.json":
        return
    st = os.lstat(path)
    meta = f"{stat.filemode(st.st_mode)} {st.st_uid}:{st.st_gid}"
    if stat.S_ISREG(st.st_mode):
        emit("file", path, f"{meta} {digest(path)}")
    elif stat.S_ISLNK(st.st_mode):
        emit("link", path, f"{meta} -> {os.readlink(path)}")
    elif stat.S_ISDIR(st.st_mode):
        emit("dir", path, meta)
    else:
        emit("node", path, meta)

for root in sys.argv[1:]:
    if not os.path.lexists(root):
        continue
    device = os.lstat(root).st_dev
    entry(root)
    for top, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if os.lstat(os.path.join(top, d)).st_dev == device]
        for name in sorted(dirs + files):
            entry(os.path.join(top, name))
"""

KINDS = ("config", "dpkg", "venv", "file", "link", "dir", "node")


def contents(image: str) -> dict[tuple[str, str], str]:
    """What the image holds, keyed by (kind, name)."""
    result = subprocess.run(
        # -i: the lister reaches python3 on stdin.
        [
            "podman",
            "run",
            "-i",
            "--rm",
            "--pull=never",
            "--network",
            "none",
            "--entrypoint",
            "python3",
            image,
            "-I",
            "-",
            *ROOTS,
        ],
        input=LISTER,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.exit(f"listing {image} failed: {result.stderr.strip()}")
    entries = parse(result.stdout.splitlines())
    if empty_kinds(entries):
        sys.exit(f"listing {image} found no {', '.join(empty_kinds(entries))}: nothing to compare")
    entries.update(configuration(image))
    return entries


def configuration(image: str) -> dict[tuple[str, str], str]:
    """The image's configuration, one entry per key, without the run's build label."""
    result = subprocess.run(
        ["podman", "image", "inspect", "--format", "{{json .Config}}", image],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.exit(f"inspecting {image} failed: {result.stderr.strip()}")
    return config_entries(json.loads(result.stdout))


def config_entries(config: Mapping[str, object]) -> dict[tuple[str, str], str]:
    """``{("config", key): JSON of its value}``; the build label is left out."""
    labels = config.get("Labels")
    if isinstance(labels, dict):
        config = {**config, "Labels": {k: v for k, v in labels.items() if k != BUILD_LABEL}}
    return {("config", key): json.dumps(value, sort_keys=True) for key, value in config.items()}


def parse(lines: list[str]) -> dict[tuple[str, str], str]:
    """Turn the lister's JSON lines into ``{(kind, name): value}``; other lines are skipped."""
    entries: dict[tuple[str, str], str] = {}
    for line in lines:
        try:
            kind, name, value = json.loads(line)
        except ValueError:
            continue
        if kind in KINDS:
            entries[(kind, name)] = value
    return entries


def empty_kinds(entries: dict[tuple[str, str], str]) -> list[str]:
    """The kinds every image has (Debian packages, files) of which a listing found none.

    An empty listing on both sides would compare as identical.
    """
    return [kind for kind in ("dpkg", "file") if not any(k == kind for k, _ in entries)]


def differences(
    before: dict[tuple[str, str], str], after: dict[tuple[str, str], str]
) -> list[tuple[str, str, str | None, str | None]]:
    """Every entry missing from one side or different, as (kind, name, before, after)."""
    keys = sorted(set(before) | set(after))
    return [
        (kind, name, before.get((kind, name)), after.get((kind, name)))
        for kind, name in keys
        if before.get((kind, name)) != after.get((kind, name))
    ]


def main(argv: list[str] | None = None) -> int:
    """Compare two images; 0 when only allowed paths differ."""
    parser = argparse.ArgumentParser(
        description="Compare the configuration, packages and files of two images."
    )
    parser.add_argument("before")
    parser.add_argument("after")
    parser.add_argument("--allow", action="append", default=[], help="a path that may differ")
    args = parser.parse_args(argv)

    before, after = contents(args.before), contents(args.after)
    for kind in KINDS:
        count = sum(1 for k, _ in before if k == kind), sum(1 for k, _ in after if k == kind)
        print(f"{kind}: {count[0]} in {args.before}, {count[1]} in {args.after}")

    unexpected = 0
    for kind, name, old, new in differences(before, after):
        allowed = kind == "file" and name in args.allow
        unexpected += not allowed
        print(f"{'allowed' if allowed else 'DIFFERS'}: {kind} {name}: {old} -> {new}")
    print(
        "identical but for the allowed paths" if not unexpected else f"{unexpected} difference(s)"
    )
    return 1 if unexpected else 0


if __name__ == "__main__":
    sys.exit(main())
