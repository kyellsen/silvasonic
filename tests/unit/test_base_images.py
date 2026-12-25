"""Every image builds on the same base, and every Redis reference names the same image.

A branch written before a base-image move still carries the old ``FROM`` and
the old uv after a rebase that resolved without conflict, because a new
Containerfile has nothing to conflict with. The stack then mixes Debian
releases, with different system libraries and SQLite per image, and nothing else
fails. The same holds for a Redis tag in a new test or compose file.
These tests compare the references with each other, not with a version.
"""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

_PYTHON_BASE = re.compile(
    r"^FROM\s+(?:--platform=\S+\s+)?(?:docker\.io/library/)?python:(?P<tag>\S+)", re.MULTILINE
)
_UV_COPY = re.compile(r"COPY\s+--from=ghcr\.io/astral-sh/uv:(?P<tag>\S+)")
# An image tag, not a host:port pair such as the Redis URL's port.
_REDIS_IMAGE = re.compile(
    r"(?<![\w/-])(?:docker\.io/library/)?redis:(?P<tag>\d{1,2}(?:\.\d+)*(?:-[a-z][\w.-]*)?|latest|alpine)(?![\w.])"
)
_NODE_BASE = re.compile(
    r"^FROM\s+(?:--platform=\S+\s+)?(?:docker\.io/library/)?node:(?P<tag>\S+)", re.MULTILINE
)
_PNPM = re.compile(r"npm install --global pnpm@(?P<tag>\S+)")
_SCANNED_DIRS = ("packages", "services", "central", "tests", "scripts", "deploy", ".github")
_SCANNED_SUFFIXES = {".py", ".yml", ".yaml"}
_SKIPPED_PARTS = {".venv", "node_modules", "__pycache__", ".tmp"}


def _containerfiles() -> list[Path]:
    return sorted([*ROOT.glob("services/*/Containerfile"), *ROOT.glob("central/*/Containerfile")])


def _tags(pattern: re.Pattern[str], files: list[Path]) -> dict[str, list[str]]:
    """Map each tag the pattern finds to the files that use it."""
    found: dict[str, list[str]] = defaultdict(list)
    for path in files:
        for match in pattern.finditer(path.read_text(encoding="utf-8")):
            found[match["tag"]].append(str(path.relative_to(ROOT)))
    return dict(found)


def _scanned_files() -> list[Path]:
    files = sorted(ROOT.glob("compose*.yml"))
    for directory in _SCANNED_DIRS:
        files += sorted(
            path
            for path in (ROOT / directory).rglob("*")
            if path.suffix in _SCANNED_SUFFIXES
            and path.is_file()
            and not _SKIPPED_PARTS.intersection(path.parts)
            and path != Path(__file__).resolve()
        )
    return files


@pytest.mark.unit
class TestOneBase:
    """The Python images share one base and one uv."""

    def test_every_python_image_has_the_same_base(self) -> None:
        """All Python ``FROM`` lines name the same tag (Python and Debian release)."""
        tags = _tags(_PYTHON_BASE, _containerfiles())
        assert tags, "no Containerfile builds on a python image"
        assert len(tags) == 1, f"Containerfiles build on different Python bases: {tags}"

    def test_every_image_copies_the_same_uv(self) -> None:
        """All Containerfiles that copy uv copy the same version."""
        tags = _tags(_UV_COPY, _containerfiles())
        assert tags, "no Containerfile copies uv"
        assert len(tags) == 1, f"Containerfiles copy different uv versions: {tags}"

    def test_every_python_image_copies_uv(self) -> None:
        """A Python image without the uv copy would install with another tool."""
        missing = [
            str(path.relative_to(ROOT))
            for path in _containerfiles()
            if _PYTHON_BASE.search(path.read_text(encoding="utf-8"))
            and not _UV_COPY.search(path.read_text(encoding="utf-8"))
        ]
        assert not missing, f"Python images without the uv copy: {missing}"


@pytest.mark.unit
class TestOneAppBuild:
    """The Gateway and the fleet server build the app (web/) the same way."""

    def test_both_images_build_the_app(self) -> None:
        builders = {
            path.parent.name
            for path in _containerfiles()
            if _NODE_BASE.search(path.read_text(encoding="utf-8"))
        }
        assert {"gateway", "fleet"} <= builders

    @pytest.mark.parametrize("pattern", [_NODE_BASE, _PNPM], ids=["node", "pnpm"])
    def test_with_the_same_node_and_pnpm(self, pattern: re.Pattern[str]) -> None:
        tags = _tags(pattern, _containerfiles())
        assert len(tags) == 1, f"Containerfiles build the app with different versions: {tags}"


@pytest.mark.unit
class TestOneRedis:
    """Compose, the tests and the CI pre-pull run the same Redis."""

    def test_every_redis_reference_names_the_same_image(self) -> None:
        """compose.yml, the test fixtures and the workflows agree on one Redis tag."""
        tags = _tags(_REDIS_IMAGE, _scanned_files())
        assert "compose.yml" in {f for files in tags.values() for f in files}, (
            "compose.yml names no Redis image"
        )
        assert len(tags) == 1, f"different Redis images are referenced: {tags}"


@pytest.mark.unit
class TestThePatterns:
    """The patterns find what they guard and ignore what they must not."""

    @pytest.mark.parametrize(
        ("line", "tag"),
        [
            ("FROM python:3.14-slim-trixie", "3.14-slim-trixie"),
            ("FROM docker.io/library/python:3.14-slim-bookworm AS base", "3.14-slim-bookworm"),
            ("FROM --platform=$BUILDPLATFORM python:3.13-slim AS build", "3.13-slim"),
        ],
    )
    def test_python_base_is_found(self, line: str, tag: str) -> None:
        match = _PYTHON_BASE.search(line)
        assert match is not None
        assert match["tag"] == tag

    def test_other_bases_are_not_python_bases(self) -> None:
        assert _PYTHON_BASE.search("FROM docker.io/library/node:26-alpine AS web") is None

    @pytest.mark.parametrize(
        ("text", "tag"),
        [
            ('image: "docker.io/library/redis:8-alpine"', "8-alpine"),
            ("image: redis:7", "7"),
            ("podman pull docker.io/library/redis:7.4-alpine &", "7.4-alpine"),
        ],
    )
    def test_redis_image_is_found(self, text: str, tag: str) -> None:
        match = _REDIS_IMAGE.search(text)
        assert match is not None
        assert match["tag"] == tag

    @pytest.mark.parametrize(
        "text", ["redis://redis:6379/0", "SILVASONIC_REDIS_URL=redis://localhost:6379", "myredis:8"]
    )
    def test_redis_urls_are_not_images(self, text: str) -> None:
        assert _REDIS_IMAGE.search(text) is None
