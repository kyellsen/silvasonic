"""The arm64 build workflow builds and publishes native arm64 station images to GHCR.

``.github/workflows/arm64-build.yml`` builds every image natively on arm64,
the stations' architecture, and pushes the station services to GHCR on ``main``,
release tags, and manual dispatch. It never runs on pull requests and runs no
tests. These tests read the workflow files.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _ROOT / ".github" / "workflows"
_WORKFLOW = _WORKFLOWS / "arm64-build.yml"
_CI_WORKFLOW = _WORKFLOWS / "ci.yml"


def _load(path: Path) -> dict[Any, Any]:
    document: dict[Any, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return document


def _triggers(document: dict[Any, Any]) -> dict[str, Any]:
    # YAML 1.1 reads the key "on" as the boolean true.
    triggers: dict[str, Any] = document["on"] if "on" in document else document[True]
    return triggers


@pytest.mark.unit
class TestArm64BuildWorkflow:
    def test_runs_on_main_on_release_tags_and_by_hand(self) -> None:
        triggers = _triggers(_load(_WORKFLOW))

        assert sorted(triggers) == ["push", "workflow_dispatch"]
        assert triggers["push"] == {"branches": ["main"], "tags": ["v*"]}
        assert "pull_request" not in triggers

    def test_builds_natively_on_arm64(self) -> None:
        build = _load(_WORKFLOW)["jobs"]["build"]

        assert build["runs-on"] == "ubuntu-24.04-arm"
        assert any(step.get("run") == "just build" for step in build["steps"])

    def test_runs_no_tests_and_publishes_station_images_to_ghcr(self) -> None:
        steps = _load(_WORKFLOW)["jobs"]["build"]["steps"]
        commands = "\n".join(step.get("run", "") for step in steps)

        for forbidden in ("just ci", "just test", "pytest"):
            assert forbidden not in commands, forbidden
        assert "podman login ghcr.io" in commands
        assert "podman push" in commands
        assert "sha-${GITHUB_SHA}-arm64" in commands
        assert "main-arm64" in commands
        assert "${GITHUB_REF_NAME}-arm64" in commands

    def test_grants_packages_write_at_job_level_only(self) -> None:
        workflow = _load(_WORKFLOW)
        assert workflow["permissions"] == {}
        assert workflow["jobs"]["build"]["permissions"] == {
            "contents": "read",
            "packages": "write",
        }

    def test_a_newer_push_cancels_the_older_build(self) -> None:
        assert _load(_WORKFLOW)["concurrency"]["cancel-in-progress"] is True

    def test_legacy_auto_merge_workflow_is_removed(self) -> None:
        assert not (_WORKFLOWS / "auto_merge.yml").exists()


@pytest.mark.unit
class TestCiWorkflowMainOnly:
    """Silvasonic CI targets main only (single-branch + PR auto-merge model)."""

    def test_triggers_on_main_tags_pull_request_and_dispatch_without_schedule(self) -> None:
        triggers = _triggers(_load(_CI_WORKFLOW))

        assert sorted(triggers) == ["pull_request", "push", "workflow_dispatch"]
        assert triggers["push"] == {"branches": ["main"], "tags": ["v*"]}
        assert triggers["pull_request"] == {"branches": ["main"]}
        assert "schedule" not in triggers

    def test_exposes_the_two_required_status_check_jobs(self) -> None:
        jobs = _load(_CI_WORKFLOW)["jobs"]

        assert jobs["ci"]["name"] == "Full Pipeline (ci)"
        assert jobs["web"]["name"] == "Station app (web gate)"
        assert jobs["ci"]["needs"] == ["plan", "fast"]
        assert jobs["web"]["needs"] == "plan"

    def test_path_filtering_is_ruleset_safe_and_selects_tiers_for_openapi(self) -> None:
        import tiers

        workflow = _load(_CI_WORKFLOW)
        triggers = _triggers(workflow)

        assert "paths" not in triggers["pull_request"]
        assert "paths-ignore" not in triggers["pull_request"]
        plan = workflow["jobs"]["plan"]
        assert "run_full" in plan["outputs"]
        assert "run_web" in plan["outputs"]

        cfg = tiers.load_tiers_config(_ROOT)
        assert tiers.select_tiers_for_paths(["docs/api/openapi.yaml"], cfg).tiers == frozenset(
            {"unit", "integration", "web", "images", "system", "smoke", "e2e"}
        )
