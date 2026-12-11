"""Unit tests for the tiered Silvasonic CI workflow (``.github/workflows/ci.yml``).

Verifies:
- Required status check job names stay unchanged (ruleset compatibility).
- Triggers cover ``pull_request``/``push`` on ``main``, ``v*`` tags, nightly
  ``schedule`` at 02:30 UTC, and ``workflow_dispatch``.
- Concurrency cancels only superseded pull-request runs and keeps nightly and
  tag runs safe from pushes.
- Least-privilege permissions (``statuses: read`` on ``ci`` only).
- ``scripts/ci_tier.py`` runs before every heavy step, with heavy steps and
  ``just ci`` strictly gated on ``full``, ``just check`` strictly on ``fast``,
  and ``just check --static`` strictly on ``docs``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"

_HEAVY_STEPS = (
    "Install system tools",
    "Configure Rootless Podman",
    "Create CI Environment",
    "Pre-pull Test Container Images",
    "Setup pnpm",
    "Setup Node",
    "Install the Station app's dependencies",
    "Initialize Project",
    "Pull the e2e browser image",
    "Run Full Pipeline",
)


def _load_ci() -> dict[Any, Any]:
    document: dict[Any, Any] = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))
    return document


def _triggers(document: dict[Any, Any]) -> dict[str, Any]:
    # YAML 1.1 reads the unquoted key "on" as the boolean True.
    triggers: dict[str, Any] = document["on"] if "on" in document else document[True]
    return triggers


def _run_lines(step: dict[str, Any]) -> list[str]:
    run_block = str(step.get("run", ""))
    return [
        line.strip()
        for line in run_block.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


@pytest.mark.unit
class TestCiWorkflowTiers:
    """Structure, triggers, permissions, concurrency, and tier gating of ``ci.yml``."""

    def test_required_job_names_are_unchanged(self) -> None:
        jobs = _load_ci()["jobs"]

        assert jobs["ci"]["name"] == "Full Pipeline (ci)"
        assert jobs["web"]["name"] == "Station app (web gate)"
        assert jobs["ci"]["needs"] == "changes"
        assert jobs["web"]["needs"] == "changes"

    def test_triggers_match_tiered_schedule_and_tag_policy(self) -> None:
        triggers = _triggers(_load_ci())

        assert sorted(triggers) == ["pull_request", "push", "schedule", "workflow_dispatch"]
        assert triggers["push"] == {"branches": ["main"], "tags": ["v*"]}
        assert triggers["pull_request"] == {"branches": ["main"]}
        assert triggers["schedule"] == [{"cron": "30 2 * * *"}]
        assert triggers["workflow_dispatch"] is None

    def test_concurrency_cancels_only_pull_requests_and_protects_nightly_and_tags(self) -> None:
        concurrency = _load_ci()["concurrency"]
        group = str(concurrency["group"])
        cancel = str(concurrency["cancel-in-progress"])

        assert "github.ref" in group
        assert "schedule" in group
        assert cancel == "${{ github.event_name == 'pull_request' }}"

    def test_permissions_grant_statuses_read_only_to_ci_job(self) -> None:
        workflow = _load_ci()

        assert workflow["permissions"] == {"contents": "read"}
        assert workflow["jobs"]["ci"]["permissions"] == {
            "contents": "read",
            "statuses": "read",
        }
        assert workflow["jobs"]["changes"]["permissions"] == {"contents": "read"}
        assert workflow["jobs"]["web"].get("permissions") in (None, {"contents": "read"})

    def test_ci_tier_script_runs_before_every_heavy_step_with_fork_safe_comment(self) -> None:
        raw_text = _CI_WORKFLOW.read_text(encoding="utf-8")
        steps: list[dict[str, Any]] = _load_ci()["jobs"]["ci"]["steps"]

        tier_indices = [
            idx
            for idx, step in enumerate(steps)
            if any("scripts/ci_tier.py" in line for line in _run_lines(step))
        ]
        assert len(tier_indices) == 1
        tier_idx = tier_indices[0]
        tier_step = steps[tier_idx]

        assert tier_step["id"] == "tier"
        assert "if" not in tier_step
        assert tier_step["env"]["HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
        assert tier_step["env"]["DOCS_ONLY"] == "${{ needs.changes.outputs.docs_only }}"
        assert tier_step["env"]["GH_TOKEN"] == "${{ github.token }}"

        by_name = {step["name"]: (idx, step) for idx, step in enumerate(steps) if "name" in step}
        for heavy_name in _HEAVY_STEPS:
            assert heavy_name in by_name, f"missing expected heavy step: {heavy_name}"
            heavy_idx, heavy_step = by_name[heavy_name]
            assert tier_idx < heavy_idx, f"{heavy_name} must run after scripts/ci_tier.py"
            assert heavy_step.get("if") == "steps.tier.outputs.tier == 'full'"

        assert "write access" in raw_text.lower()

    def test_just_ci_runs_only_under_full_and_just_check_only_under_fast(self) -> None:
        steps: list[dict[str, Any]] = _load_ci()["jobs"]["ci"]["steps"]

        ci_steps = [step for step in steps if "just ci" in _run_lines(step)]
        fast_check_steps = [step for step in steps if "just check" in _run_lines(step)]
        docs_check_steps = [step for step in steps if "just check --static" in _run_lines(step)]

        assert len(ci_steps) == 1
        assert ci_steps[0].get("if") == "steps.tier.outputs.tier == 'full'"

        assert len(fast_check_steps) == 1
        assert fast_check_steps[0].get("if") == "steps.tier.outputs.tier == 'fast'"

        assert len(docs_check_steps) == 1
        assert docs_check_steps[0].get("if") == "steps.tier.outputs.tier == 'docs'"
