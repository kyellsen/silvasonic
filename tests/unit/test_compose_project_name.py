"""Unit tests for the project name in compose.yml.

podman-compose names each built image ``<project>_<service>``, the project
after the checkout's directory unless compose.yml names it. The Controller
and the system tests start ``localhost/silvasonic_<service>``; built in a
directory with another name (a clone, a worktree), the images were never the
ones started, and the system tests checked an older build (2026-12-06).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_IMAGE = re.compile(r"localhost/([a-z0-9-]+)_([a-z0-9-]+):latest")

# Where an image built by `just build` is started by its name.
_STARTERS = [
    _ROOT / "services/controller/src/silvasonic/controller/container_spec.py",
    _ROOT / "services/controller/src/silvasonic/controller/worker_registry.py",
    _ROOT / "tests/system/_system_helpers.py",
]


def _compose() -> dict[str, object]:
    return yaml.safe_load((_ROOT / "compose.yml").read_text(encoding="utf-8"))


@pytest.mark.unit
def test_compose_names_the_project() -> None:
    assert _compose()["name"] == "silvasonic"


@pytest.mark.unit
@pytest.mark.parametrize("starter", _STARTERS, ids=lambda path: path.name)
def test_every_started_image_is_one_compose_builds(starter: Path) -> None:
    compose = _compose()
    services = compose["services"]
    assert isinstance(services, dict)
    images = _IMAGE.findall(starter.read_text(encoding="utf-8"))
    assert images, f"{starter.name} names no image"
    for project, service in images:
        assert project == compose["name"]
        assert service in services
