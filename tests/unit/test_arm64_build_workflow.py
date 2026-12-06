"""The arm64 build workflow builds images and nothing else, and blocks nothing.

``.github/workflows/arm64-build.yml`` builds every image natively on arm64,
the stations' architecture. Its runs are reports: it is no condition for the
auto-merge to main, pushes no image and reads no secret. These tests read
the file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _ROOT / ".github" / "workflows"
_WORKFLOW = _WORKFLOWS / "arm64-build.yml"


def _load(path: Path) -> dict[Any, Any]:
    document: dict[Any, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return document


def _triggers(document: dict[Any, Any]) -> dict[str, Any]:
    # YAML 1.1 reads the key "on" as the boolean true.
    triggers: dict[str, Any] = document["on"] if "on" in document else document[True]
    return triggers


@pytest.mark.unit
class TestArm64BuildWorkflow:
    def test_runs_on_dev_on_release_tags_and_by_hand(self) -> None:
        triggers = _triggers(_load(_WORKFLOW))

        assert sorted(triggers) == ["push", "workflow_dispatch"]
        assert triggers["push"] == {"branches": ["dev"], "tags": ["v*"]}

    def test_builds_natively_on_arm64(self) -> None:
        build = _load(_WORKFLOW)["jobs"]["build"]

        assert build["runs-on"] == "ubuntu-24.04-arm"
        assert any(step.get("run") == "just build" for step in build["steps"])

    def test_builds_only(self) -> None:
        steps = _load(_WORKFLOW)["jobs"]["build"]["steps"]
        commands = "\n".join(step.get("run", "") for step in steps)

        for forbidden in ("just ci", "just test", "pytest", "podman push", "podman login"):
            assert forbidden not in commands, forbidden
        assert "secrets." not in _WORKFLOW.read_text(encoding="utf-8")

    def test_may_read_the_repository_only(self) -> None:
        assert _load(_WORKFLOW)["permissions"] == {"contents": "read"}

    def test_a_newer_push_cancels_the_older_build(self) -> None:
        assert _load(_WORKFLOW)["concurrency"]["cancel-in-progress"] is True

    def test_is_no_condition_for_the_auto_merge(self) -> None:
        name = _load(_WORKFLOW)["name"]
        auto_merge = _triggers(_load(_WORKFLOWS / "auto_merge.yml"))

        assert name not in auto_merge["workflow_run"]["workflows"]
