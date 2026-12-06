#!/usr/bin/env python3
"""Compare what two container images hold: Debian packages, Python packages, files.

A change to a Containerfile that must not change the image a station runs
(a test stage, a reordered stage) is shown with this: build the image
before and after, then

    python3 scripts/compare_images.py BEFORE AFTER --allow /app/uv.lock ...

It lists, in each image, the Debian packages (``dpkg-query``), the Python
distributions of ``/app/.venv`` and the SHA-256 of every file and the target
of every link under ``/usr`` and ``/app``, then prints what differs. One
thing is left out: ``uv_cache.json``, where uv notes the time it built a
local package (as the line on it in that package's ``RECORD``), which every
rebuild changes. It exits
0 when nothing differs but the paths given with ``--allow`` (sources the
Containerfile copies, which a change to them changes by definition), else 1.
The images run without a network, under ``/bin/sh`` instead of their
entrypoint.

Strictly relies on the Python Standard Library (no .venv required).
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Iterable

# What each image prints, one entry per line, as "<kind> <key> <value>".
LIST_SCRIPT = r"""
set -eu
dpkg-query -W -f='dpkg ${Package} ${Version}\n'
if [ -x /app/.venv/bin/python ]; then
  /app/.venv/bin/python -c 'import importlib.metadata as m
for d in m.distributions(): print("venv", d.metadata["Name"].lower(), d.version)'
fi
find /usr /app -xdev -type f ! -name uv_cache.json ! -name RECORD -print0 \
  | xargs -0 -r sha256sum | sed 's|^\([0-9a-f]*\)  \(.*\)$|file \2 \1|'
find /usr /app -xdev -type f -name RECORD | while read -r record; do
  echo "file $record $(grep -v '/uv_cache.json,' "$record" | sha256sum | cut -d' ' -f1)"
done
find /usr /app -xdev -type l -printf 'link %p %l\n'
"""

KINDS = ("dpkg", "venv", "file", "link")


def contents(image: str) -> dict[tuple[str, str], str]:
    """What the image holds, keyed by (kind, name)."""
    result = subprocess.run(
        # -i: the listing script reaches the shell on stdin.
        ["podman", "run", "-i", "--rm", "--network", "none", "--entrypoint", "/bin/sh", image],
        input=LIST_SCRIPT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.exit(f"listing {image} failed: {result.stderr.strip()}")
    entries = parse(result.stdout.splitlines())
    if not empty_kinds(entries):
        return entries
    sys.exit(f"listing {image} found no {', '.join(empty_kinds(entries))}: nothing to compare")


def empty_kinds(entries: dict[tuple[str, str], str]) -> list[str]:
    """The kinds every image has (Debian packages, files) of which a listing found none.

    An empty listing on both sides would compare as identical.
    """
    return [kind for kind in ("dpkg", "file") if not any(k == kind for k, _ in entries)]


def parse(lines: Iterable[str]) -> dict[tuple[str, str], str]:
    """Turn the listing's lines into ``{(kind, name): value}``."""
    entries: dict[tuple[str, str], str] = {}
    for line in lines:
        kind, _, rest = line.partition(" ")
        if kind not in KINDS:
            continue
        name, _, value = rest.rpartition(" ")
        entries[(kind, name)] = value
    return entries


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
        description="Compare the Debian packages, Python packages and files of two images."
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
        allowed = kind in ("file", "link") and name in args.allow
        unexpected += not allowed
        print(f"{'allowed' if allowed else 'DIFFERS'}: {kind} {name}: {old} -> {new}")
    print(
        "identical but for the allowed paths" if not unexpected else f"{unexpected} difference(s)"
    )
    return 1 if unexpected else 0


if __name__ == "__main__":
    sys.exit(main())
