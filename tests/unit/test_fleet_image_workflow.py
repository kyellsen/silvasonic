"""The fleet image's release workflow runs by hand only.

``.github/workflows/fleet-image.yml`` pushes the fleet server's image to the
GitHub Container Registry. Whether it is public, and when the first one is
pushed, is Kyell's decision (ADR-0047 §4), so nothing but a person may start
it: no push, tag, schedule or other workflow. These tests read the file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _ROOT / ".github" / "workflows" / "fleet-image.yml"


def _workflow() -> dict[Any, Any]:
    document: dict[Any, Any] = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    return document


def _triggers() -> dict[str, Any]:
    # YAML 1.1 reads the key "on" as the boolean true.
    document = _workflow()
    triggers: dict[str, Any] = document["on"] if "on" in document else document[True]
    return triggers


@pytest.mark.unit
class TestFleetImageWorkflow:
    def test_only_a_person_starts_it(self) -> None:
        assert list(_triggers()) == ["workflow_dispatch"]

    def test_it_asks_for_the_version_it_publishes(self) -> None:
        version = _triggers()["workflow_dispatch"]["inputs"]["version"]

        assert version["required"] is True

    def test_it_builds_a_release_tag_for_both_architectures(self) -> None:
        build = _workflow()["jobs"]["build"]
        checkout = next(step for step in build["steps"] if "checkout" in step.get("uses", ""))

        assert checkout["with"]["ref"] == "refs/tags/v${{ inputs.version }}"
        assert {entry["arch"] for entry in build["strategy"]["matrix"]["include"]} == {
            "amd64",
            "arm64",
        }
        assert any("services/fleet/Containerfile" in step.get("run", "") for step in build["steps"])
        assert (_ROOT / "services" / "fleet" / "Containerfile").is_file()

    def test_it_may_write_packages_and_nothing_else(self) -> None:
        workflow = _workflow()
        assert workflow["permissions"] == {}
        assert workflow["jobs"]["build"]["permissions"] == {
            "contents": "read",
            "packages": "write",
        }
        assert workflow["jobs"]["manifest"]["permissions"] == {"packages": "write"}
