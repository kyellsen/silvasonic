"""Unit tests for the tiered Silvasonic CI workflow (``.github/workflows/ci.yml``).

Verifies:
- Required status check job names stay unchanged (ruleset compatibility).
- Triggers cover ``pull_request``/``push`` on ``main``, ``v*`` tags, nightly
  ``schedule`` at 02:30 UTC, and ``workflow_dispatch``.
- Concurrency cancels only superseded pull-request runs and keeps nightly and
  tag runs safe from pushes.
- Least-privilege permissions (``statuses: read`` on ``ci`` only).
- Every step of ``ci`` is gated on ``steps.tier.outputs.tier`` except an
  explicit allow-list of lightweight setup steps; ``scripts/ci_tier.py`` runs
  exact and alone before any heavy step; ``just ci`` runs only under ``full``,
  ``just check`` only under ``fast``, and ``just check --static`` only under
  ``docs``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"

_UNGATED_CI_ALLOWLIST = frozenset({"Checkout repository", "Select CI tier", "Setup uv"})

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

_JUST_CI_RE = re.compile(r"\bjust\s+ci\b")
_JUST_CHECK_FAST_RE = re.compile(r"\bjust\s+check\b(?!\s+--static\b)")
_JUST_CHECK_STATIC_RE = re.compile(r"\bjust\s+check\s+--static\b")
_HEAVY_CMD_RE = re.compile(r"\b(podman|pull_images\.py|just\s+setup|just\s+build)\b")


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

        assert concurrency["group"] == (
            "ci-${{ github.event_name == 'schedule' && 'nightly' || github.ref }}"
        )
        assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"

    def test_permissions_grant_statuses_read_only_to_ci_job(self) -> None:
        workflow = _load_ci()

        assert workflow["permissions"] == {"contents": "read"}
        assert workflow["jobs"]["ci"]["permissions"] == {
            "contents": "read",
            "statuses": "read",
        }
        assert workflow["jobs"]["changes"]["permissions"] == {"contents": "read"}
        assert workflow["jobs"]["web"].get("permissions") in (None, {"contents": "read"})

    def test_every_ci_step_is_gated_on_tier_except_lightweight_allowlist(self) -> None:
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

        assert tier_step["name"] == "Select CI tier"
        assert tier_step["id"] == "tier"
        assert "if" not in tier_step
        assert _run_lines(tier_step) == ["python3 scripts/ci_tier.py"]
        assert tier_step["env"] == {
            "DOCS_ONLY": "${{ needs.changes.outputs.docs_only }}",
            "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
            "GH_TOKEN": "${{ github.token }}",
        }

        non_full_gates = {
            "Verify CI tier output": (
                "steps.tier.outputs.tier != 'docs' "
                "&& steps.tier.outputs.tier != 'fast' "
                "&& steps.tier.outputs.tier != 'full'"
            ),
            "Setup just (docs and fast tiers)": (
                "steps.tier.outputs.tier == 'docs' || steps.tier.outputs.tier == 'fast'"
            ),
            "Run Docs-Only Checks": "steps.tier.outputs.tier == 'docs'",
            "Run Fast Checks": "steps.tier.outputs.tier == 'fast'",
        }

        for idx, step in enumerate(steps):
            name = step.get("name", f"<unnamed step {idx}>")
            if name in _UNGATED_CI_ALLOWLIST:
                assert "if" not in step, f"{name} unexpectedly gated"
                if name == "Checkout repository":
                    assert str(step.get("uses", "")).startswith("actions/checkout@")
                    assert "run" not in step
                elif name == "Setup uv":
                    assert str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
                    assert "run" not in step
                continue

            assert idx > tier_idx, f"{name} must not run before Select CI tier"
            expected_if = non_full_gates.get(name, "steps.tier.outputs.tier == 'full'")
            actual_if = " ".join(str(step.get("if", "")).split())
            assert actual_if == expected_if, f"{name} has wrong tier gate: {step.get('if')!r}"

        step_names = {step.get("name") for step in steps}
        for heavy_name in _HEAVY_STEPS:
            assert heavy_name in step_names, f"missing expected heavy step: {heavy_name}"

        guard = steps[tier_idx + 1]
        assert guard.get("name") == "Verify CI tier output"
        assert "exit 1" in _run_lines(guard)

        assert "write access" in raw_text.lower()

    def test_tier_steps_run_exact_commands_and_keep_just_ci_and_just_check_isolated(self) -> None:
        steps: list[dict[str, Any]] = _load_ci()["jobs"]["ci"]["steps"]
        by_name = {step["name"]: step for step in steps if "name" in step}

        assert _run_lines(by_name["Run Docs-Only Checks"]) == [
            "uv sync --locked",
            "just install-hooks",
            "just check --static",
            "NO_MKDOCS_2_WARNING=1 uv run mkdocs build --strict -d /tmp/silvasonic-mkdocs-ci",
        ]
        assert _run_lines(by_name["Run Fast Checks"]) == [
            "uv sync --locked",
            "just install-hooks",
            "just check",
        ]
        assert _run_lines(by_name["Run Full Pipeline"]) == ["just ci"]

        ci_steps = [
            step for step in steps if any(_JUST_CI_RE.search(line) for line in _run_lines(step))
        ]
        fast_check_steps = [
            step
            for step in steps
            if any(_JUST_CHECK_FAST_RE.search(line) for line in _run_lines(step))
        ]
        docs_check_steps = [
            step
            for step in steps
            if any(_JUST_CHECK_STATIC_RE.search(line) for line in _run_lines(step))
        ]
        heavy_cmd_steps = [
            step for step in steps if any(_HEAVY_CMD_RE.search(line) for line in _run_lines(step))
        ]

        assert [s["name"] for s in ci_steps] == ["Run Full Pipeline"]
        assert ci_steps[0].get("if") == "steps.tier.outputs.tier == 'full'"

        assert [s["name"] for s in fast_check_steps] == ["Run Fast Checks"]
        assert fast_check_steps[0].get("if") == "steps.tier.outputs.tier == 'fast'"

        assert [s["name"] for s in docs_check_steps] == ["Run Docs-Only Checks"]
        assert docs_check_steps[0].get("if") == "steps.tier.outputs.tier == 'docs'"

        assert heavy_cmd_steps
        for step in heavy_cmd_steps:
            assert step.get("if") == "steps.tier.outputs.tier == 'full'", step.get("name")
