#!/usr/bin/env python3
"""Check PyPI for Python 3.15 Linux (x86_64 + aarch64) wheels of cp314 lock blockers.

Dynamically reads ``uv.lock`` to find every package currently shipping
``cp314``-specific glibc Linux wheels (without ``abi3`` or pure-Python wheels)
and queries PyPI for ``cp315`` glibc Linux wheels on both ``linux_x86_64`` and
``linux_aarch64``.

Exits 0 immediately if ``.python-version`` is already ``>= 3.15``.
While at least one blocker remains, exits 0 with a summary table.
Once all blockers have ``cp315`` wheels for both architectures, emits
``all_ready=true`` to ``GITHUB_OUTPUT`` and optionally writes the tracking
issue body to ``--issue-body-file``.

Strictly relies on the Python Standard Library (no .venv required).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import tomllib
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PYTHON_VERSION_FILE = PROJECT_ROOT / ".python-version"
DEFAULT_LOCK_FILE = PROJECT_ROOT / "uv.lock"
TARGET_MINOR = (3, 15)
ISSUE_TITLE = "Python 3.15 wheels available — supersede ADR-0043"

_STABLE_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*$")
_ABI3_PY_TAG_RE = re.compile(r"(?:^|\.)cp3(\d+)")


@dataclass(frozen=True)
class LockedPackage:
    """A package in ``uv.lock`` that currently needs cp314-specific Linux wheels."""

    name: str
    version: str


@dataclass(frozen=True)
class PackageWatchResult:
    """PyPI availability of Python 3.15 glibc Linux wheels for one locked package."""

    name: str
    locked_version: str
    latest_version: str
    matching_version: str | None
    has_x86_64: bool
    has_aarch64: bool

    @property
    def ready(self) -> bool:
        """Return True when both linux_x86_64 and linux_aarch64 cp315 wheels exist."""
        return self.has_x86_64 and self.has_aarch64


def parse_python_version(path: Path = DEFAULT_PYTHON_VERSION_FILE) -> tuple[int, int]:
    """Parse major.minor version from ``.python-version``."""
    raw = path.read_text(encoding="utf-8").strip()
    match = re.match(r"^(\d+)\.(\d+)", raw)
    if not match:
        raise ValueError(f"Could not parse Python version from {path}: {raw!r}")
    return int(match.group(1)), int(match.group(2))


def is_already_at_least_315(version: tuple[int, int]) -> bool:
    """Return True when the repository's configured Python is already 3.15 or newer."""
    return version >= TARGET_MINOR


def _is_glibc_linux_platform(platform_tag: str) -> set[str]:
    """Return subset of ``{'x86_64', 'aarch64'}`` matched by a glibc Linux platform tag."""
    arches: set[str] = set()
    for part in platform_tag.split("."):
        if part.startswith("musllinux"):
            continue
        if ("manylinux" in part or part == "linux_x86_64") and part.endswith("x86_64"):
            arches.add("x86_64")
        if ("manylinux" in part or part == "linux_aarch64") and part.endswith("aarch64"):
            arches.add("aarch64")
    return arches


def wheel_supports_cp315_linux(filename: str) -> set[str]:
    """Return ``{'x86_64', 'aarch64'}`` architectures a wheel filename supports on CPython 3.15.

    Matches standard GIL CPython 3.15 (``cp315-cp315``), CPython 3.x ``abi3``
    limited-API wheels (with ``py_tag <= cp315``), and pure-Python ``py3-none-any``
    wheels. Free-threaded-only ``cp315t`` and musl-only wheels do not match.
    """
    if not filename.endswith(".whl"):
        return set()
    stem = filename[:-4]
    parts = stem.split("-")
    if len(parts) < 5:
        return set()
    py_tag, abi_tag, platform_tag = parts[-3], parts[-2], parts[-1]

    if abi_tag == "none" and platform_tag == "any":
        if "py3" in py_tag.split("."):
            return {"x86_64", "aarch64"}
        return set()

    compatible_abi = False
    if "cp315" in py_tag.split(".") and "cp315" in abi_tag.split("."):
        compatible_abi = True
    elif abi_tag == "abi3" and (
        any(
            (m := _ABI3_PY_TAG_RE.match(tag)) is not None and int(m.group(1)) <= TARGET_MINOR[1]
            for tag in py_tag.split(".")
        )
        or "cp3" in py_tag.split(".")
    ):
        # abi3 wheels are forward-compatible with newer CPython 3.x versions.
        compatible_abi = True

    if not compatible_abi:
        return set()
    return _is_glibc_linux_platform(platform_tag)


def extract_cp314_linux_packages(lock_path: Path = DEFAULT_LOCK_FILE) -> list[LockedPackage]:
    """Find all packages in ``uv.lock`` that rely on cp314-specific glibc Linux wheels."""
    data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    found: list[LockedPackage] = []
    for pkg in data.get("package", []):
        name = str(pkg.get("name", ""))
        version = str(pkg.get("version", ""))
        wheels = [str(w.get("url", "")).rsplit("/", 1)[-1] for w in pkg.get("wheels", [])]
        if not wheels:
            continue

        has_universal_or_cp315 = any(
            wheel_supports_cp315_linux(whl) == {"x86_64", "aarch64"} for whl in wheels
        )
        if has_universal_or_cp315:
            continue

        cp314_arches: set[str] = set()
        for whl in wheels:
            if not whl.endswith(".whl"):
                continue
            parts = whl[:-4].split("-")
            if len(parts) < 5:
                continue
            py_tag, abi_tag, platform_tag = parts[-3], parts[-2], parts[-1]
            if "cp314" in py_tag.split(".") and "cp314" in abi_tag.split("."):
                cp314_arches |= _is_glibc_linux_platform(platform_tag)

        if cp314_arches:
            found.append(LockedPackage(name=name, version=version))

    return sorted(found, key=lambda item: item.name)


def _release_cp315_arches(files: list[dict[str, Any]]) -> set[str]:
    """Collect supported glibc Linux cp315 architectures from non-yanked release files."""
    arches: set[str] = set()
    for entry in files:
        if entry.get("yanked"):
            continue
        filename = str(entry.get("filename", ""))
        arches |= wheel_supports_cp315_linux(filename)
    return arches


def _version_sort_key(version: str) -> tuple[int, ...]:
    """Numeric sort key for stable dot-separated version strings."""
    return tuple(int(part) for part in version.split("."))


def evaluate_pypi_release(
    name: str,
    locked_version: str,
    pypi_payload: dict[str, Any],
) -> PackageWatchResult:
    """Evaluate PyPI JSON metadata for cp315 glibc Linux wheel readiness."""
    latest = str(pypi_payload.get("info", {}).get("version", ""))
    releases: dict[str, list[dict[str, Any]]] = pypi_payload.get("releases", {})

    latest_arches = _release_cp315_arches(releases.get(latest, []))
    if latest_arches == {"x86_64", "aarch64"}:
        return PackageWatchResult(
            name=name,
            locked_version=locked_version,
            latest_version=latest,
            matching_version=latest,
            has_x86_64=True,
            has_aarch64=True,
        )

    # Check if an earlier stable non-yanked release already ships both architectures.
    stable_candidates = sorted(
        (ver for ver in releases if _STABLE_VERSION_RE.match(ver)),
        key=_version_sort_key,
        reverse=True,
    )
    for candidate in stable_candidates:
        arches = _release_cp315_arches(releases[candidate])
        if arches == {"x86_64", "aarch64"}:
            return PackageWatchResult(
                name=name,
                locked_version=locked_version,
                latest_version=latest,
                matching_version=candidate,
                has_x86_64=True,
                has_aarch64=True,
            )

    return PackageWatchResult(
        name=name,
        locked_version=locked_version,
        latest_version=latest,
        matching_version=None,
        has_x86_64="x86_64" in latest_arches,
        has_aarch64="aarch64" in latest_arches,
    )


def fetch_pypi_json(package_name: str, timeout: float = 20.0) -> dict[str, Any]:
    """Fetch package release metadata from the PyPI JSON API."""
    url = f"https://pypi.org/pypi/{package_name}/json"
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "silvasonic-python315-watch"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
    return data


def render_summary(python_version: str, results: list[PackageWatchResult]) -> str:
    """Format a compact Markdown job summary of all checked cp314 packages."""
    blockers = [r for r in results if not r.ready]
    headline = (
        "All `cp314`-specific Linux packages in `uv.lock` now ship Python 3.15 wheels "
        "for both `linux_x86_64` and `linux_aarch64`."
        if not blockers
        else f"**{len(blockers)} blocker(s) remaining** for Python 3.15: "
        + ", ".join(f"`{b.name}`" for b in blockers)
        + "."
    )

    lines = [
        "## Python 3.15 Wheel Watch",
        "",
        f"Configured `.python-version`: `{python_version}`",
        "",
        headline,
        "",
        "| Package | Locked | PyPI Latest | `cp315` `x86_64` | `cp315` `aarch64` | Status |",
        "| --- | --- | --- | :---: | :---: | --- |",
    ]
    for r in results:
        x86 = "✅" if r.has_x86_64 else "❌"
        arm = "✅" if r.has_aarch64 else "❌"
        status = f"Ready (`{r.matching_version}`)" if r.ready else "Blocked"
        lines.append(
            f"| `{r.name}` | `{r.locked_version}` | `{r.latest_version}` "
            f"| {x86} | {arm} | {status} |"
        )
    lines.append("")
    return "\n".join(lines)


def render_issue_body(results: list[PackageWatchResult]) -> str:
    """Format the tracking GitHub issue body with a concrete Python 3.15 upgrade checklist."""
    lines = [
        "All `cp314`-specific Linux packages currently locked in `uv.lock` now publish "
        "Python 3.15 (`cp315`) glibc wheels for both `linux_x86_64` and `linux_aarch64`.",
        "",
        "### Verified Packages",
        "",
        "| Package | Locked | PyPI Version with `cp315` (`x86_64` + `aarch64`) |",
        "| --- | --- | --- |",
    ]
    for r in results:
        lines.append(
            f"| `{r.name}` | `{r.locked_version}` | `{r.matching_version or r.latest_version}` |"
        )

    lines.extend(
        [
            "",
            "### Upgrade Checklist",
            "",
            "- [ ] Update `.python-version` from `3.14` to `3.15`",
            "- [ ] Raise `requires-python` in root `pyproject.toml` (`>=3.15, <3.16`) "
            'and `[tool.ruff]` `target-version = "py315"`',
            "- [ ] Re-resolve workspace lockfile with `uv lock -p 3.15` "
            "and verify no source builds",
            "- [ ] Update base images in `services/*/Containerfile` and `central/*/Containerfile` "
            "from `python:3.14-slim-trixie` to `python:3.15-slim-trixie`",
            "- [ ] Update Python version prerequisite in `README.md`",
            "- [ ] Supersede ADR-0043 (`docs/adr/0043-python-3-14.md`) with a new ADR "
            "or status update",
            "- [ ] Verify `just ci` and native `arm64-build.yml` pass on Python 3.15",
            "- [ ] Retire or archive `.github/workflows/python-315-watch.yml`",
            "",
            "_Opened automatically by `.github/workflows/python-315-watch.yml`._",
            "",
        ]
    )
    return "\n".join(lines)


def _write_github_output(outputs: dict[str, str]) -> None:
    """Append key=value pairs to ``$GITHUB_OUTPUT`` when running in GitHub Actions."""
    output_file = os.environ.get("GITHUB_OUTPUT")
    if not output_file:
        return
    with Path(output_file).open("a", encoding="utf-8") as handle:
        for key, value in outputs.items():
            handle.write(f"{key}={value}\n")


def _write_github_summary(markdown: str) -> None:
    """Append Markdown to ``$GITHUB_STEP_SUMMARY`` when running in GitHub Actions."""
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_file:
        return
    with Path(summary_file).open("a", encoding="utf-8") as handle:
        handle.write(markdown)
        if not markdown.endswith("\n"):
            handle.write("\n")


def run_watch(
    *,
    python_version_file: Path = DEFAULT_PYTHON_VERSION_FILE,
    lock_file: Path = DEFAULT_LOCK_FILE,
    issue_body_file: Path | None = None,
    fetcher: Callable[[str], dict[str, Any]] = fetch_pypi_json,
) -> tuple[str, bool, list[PackageWatchResult]]:
    """Execute the Python 3.15 wheel check and emit summary/outputs.

    Returns:
        Tuple ``(status, all_ready, results)`` where ``status`` is one of
        ``"already_on_315"``, ``"blocked"``, or ``"ready"``.
    """
    raw_version = python_version_file.read_text(encoding="utf-8").strip()
    parsed_version = parse_python_version(python_version_file)
    if is_already_at_least_315(parsed_version):
        summary = (
            "## Python 3.15 Wheel Watch\n\n"
            f"`.python-version` is already `{raw_version}` (>= 3.15); nothing to watch.\n"
        )
        print(summary)
        _write_github_summary(summary)
        _write_github_output({"status": "already_on_315", "all_ready": "false", "blockers": ""})
        return "already_on_315", False, []

    packages = extract_cp314_linux_packages(lock_file)
    results = [evaluate_pypi_release(pkg.name, pkg.version, fetcher(pkg.name)) for pkg in packages]

    blockers = [r.name for r in results if not r.ready]
    all_ready = len(blockers) == 0
    status = "ready" if all_ready else "blocked"

    summary = render_summary(raw_version, results)
    print(summary)
    _write_github_summary(summary)
    _write_github_output(
        {
            "status": status,
            "all_ready": "true" if all_ready else "false",
            "blockers": ",".join(blockers),
        }
    )

    if all_ready and issue_body_file is not None:
        issue_body_file.parent.mkdir(parents=True, exist_ok=True)
        issue_body_file.write_text(render_issue_body(results), encoding="utf-8")

    return status, all_ready, results


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the Python 3.15 wheel watcher."""
    parser = argparse.ArgumentParser(
        prog="python315_watch.py",
        description="Watch PyPI for Python 3.15 Linux (x86_64 + aarch64) wheels.",
    )
    parser.add_argument(
        "--python-version-file",
        type=Path,
        default=DEFAULT_PYTHON_VERSION_FILE,
        help="Path to .python-version.",
    )
    parser.add_argument(
        "--lock-file",
        type=Path,
        default=DEFAULT_LOCK_FILE,
        help="Path to uv.lock.",
    )
    parser.add_argument(
        "--issue-body-file",
        type=Path,
        default=None,
        help="Write the generated GitHub issue body here when all blockers are clear.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint."""
    args = parse_args(argv)
    run_watch(
        python_version_file=args.python_version_file,
        lock_file=args.lock_file,
        issue_body_file=args.issue_body_file,
    )


if __name__ == "__main__":
    main()
