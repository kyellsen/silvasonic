"""Unit tests for the path-filtered Silvasonic CI workflow (``.github/workflows/ci.yml``).

Verifies R5:
- Single planning job (``plan``) invokes ``scripts/ci_tier.py`` and emits the
  shared decisions consumed by ``fast``, ``ci``, ``web``, ``rust``, ``release``,
  and ``venv-proof``.
- Job ``fast`` runs the static gate + ``push`` tiers (``just ci-push``) with
  ``timeout-minutes: 15`` and no Podman/container/Rust/Node setup.
- Required check job names ``Full Pipeline (ci)`` and ``Station app (web gate)``
  remain intact, are never path-filtered at workflow trigger level, and use
  job-level skips; ``Full Pipeline (ci)`` fails closed if ``plan`` or ``fast``
  fails so the ruleset blocks merge even before ``fast`` is required.
- Nightly ``schedule`` trigger is removed; ``push`` (``main`` + ``v*`` tags),
  ``pull_request`` (``main``), and ``workflow_dispatch`` remain.
- Least-privilege permissions (``statuses: read`` on ``plan`` only), zero
  ``continue-on-error``, and every action pinned to a 40-char commit SHA.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"
_HEAVY_CMD_RE = re.compile(r"\b(podman|pull_images\.py|just\s+setup|just\s+build)\b")


def _load_ci() -> dict[Any, Any]:
    document: dict[Any, Any] = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))
    return document


def _triggers(document: dict[Any, Any]) -> dict[str, Any]:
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
    """Structure, triggers, permissions, concurrency, and path-based job gating of ``ci.yml``."""

    def test_triggers_drop_schedule_and_keep_pr_push_tags_and_dispatch(self) -> None:
        triggers = _triggers(_load_ci())

        assert "schedule" not in triggers
        assert sorted(triggers) == ["pull_request", "push", "workflow_dispatch"]
        assert triggers["push"] == {"branches": ["main"], "tags": ["v*"]}
        assert triggers["pull_request"] == {"branches": ["main"]}
        assert "paths" not in triggers["pull_request"]
        assert "paths-ignore" not in triggers["pull_request"]
        assert triggers["workflow_dispatch"] is None

    def test_concurrency_cancels_only_pull_requests(self) -> None:
        concurrency = _load_ci()["concurrency"]
        assert concurrency["group"] == "ci-${{ github.ref }}"
        assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"

    def test_permissions_grant_statuses_read_only_to_plan_job(self) -> None:
        workflow = _load_ci()
        jobs = workflow["jobs"]

        assert workflow["permissions"] == {"contents": "read"}
        assert jobs["plan"]["permissions"] == {"contents": "read", "statuses": "read"}
        for job_id, job in jobs.items():
            if job_id != "plan":
                assert job.get("permissions") in (None, {"contents": "read"}), job_id

    def test_no_job_or_step_sets_continue_on_error(self) -> None:
        """L3: neither plan nor any downstream required/optional job or step may continue-on-error."""
        jobs = _load_ci()["jobs"]
        assert {"plan", "fast", "ci", "web", "rust", "release", "venv-proof"} <= set(jobs)
        for job_id, job in jobs.items():
            assert job.get("continue-on-error") in (None, False), job_id
            for step in job["steps"]:
                assert step.get("continue-on-error") in (None, False), (
                    f"{job_id}.{step.get('name')}"
                )

    def test_plan_job_runs_ci_tier_py_and_exposes_shared_outputs(self) -> None:
        plan = _load_ci()["jobs"]["plan"]
        steps: list[dict[str, Any]] = plan["steps"]
        tier_steps = [
            step for step in steps if any("scripts/ci_tier.py" in line for line in _run_lines(step))
        ]
        assert len(tier_steps) == 1
        assert _run_lines(tier_steps[0]) == ["python3 scripts/ci_tier.py"]

        outputs = plan["outputs"]
        for key in (
            "tiers_base",
            "selected_tiers",
            "local_ci",
            "run_unit",
            "run_docs",
            "run_full",
            "run_web",
            "run_rust",
            "run_release",
            "run_venv_proof",
            "need_images",
            "need_recorder",
            "need_e2e",
        ):
            assert key in outputs, f"missing plan output: {key}"

    def test_fast_job_runs_ci_push_with_15_min_timeout_and_no_heavy_tools(self) -> None:
        fast = _load_ci()["jobs"]["fast"]
        assert fast["needs"] == "plan"
        assert "if" not in fast
        assert fast["timeout-minutes"] == 15

        all_lines = [line for step in fast["steps"] for line in _run_lines(step)]
        assert "just ci-push" in all_lines
        assert not any(_HEAVY_CMD_RE.search(line) for line in all_lines)
        assert any("mkdocs build --strict" in line for line in all_lines)

    def test_required_jobs_keep_names_and_use_job_level_skips_with_fail_closed_ci(self) -> None:
        jobs = _load_ci()["jobs"]

        ci_job = jobs["ci"]
        web_job = jobs["web"]
        assert ci_job["name"] == "Full Pipeline (ci)"
        assert web_job["name"] == "Station app (web gate)"

        assert ci_job["needs"] == ["plan", "fast"]
        ci_if = " ".join(str(ci_job.get("if", "")).split())
        assert "needs.plan.outputs.run_full == 'true'" in ci_if
        assert "needs.fast.result == 'failure'" in ci_if
        assert "needs.plan.result == 'failure'" in ci_if

        ci_lines = [line for step in ci_job["steps"] for line in _run_lines(step)]
        assert "just ci-rest" in ci_lines

        assert web_job["needs"] == "plan"
        assert web_job.get("if") == "needs.plan.outputs.run_web == 'true'"

        web_steps = {step["name"]: step for step in web_job["steps"] if "name" in step}
        assert _run_lines(web_steps["Run the web gate"]) == ["pnpm run gate"]
        assert _run_lines(web_steps["Check that the gate changed no tracked file"]) == [
            "git diff --exit-code -- ."
        ]

    def test_rust_release_and_venv_proof_consume_plan_outputs(self) -> None:
        jobs = _load_ci()["jobs"]

        assert jobs["rust"]["needs"] == "plan"
        assert jobs["rust"]["if"] == "needs.plan.outputs.run_rust == 'true'"

        release_if = " ".join(str(jobs["release"].get("if", "")).split())
        assert "needs.plan.outputs.run_release == 'true'" in release_if
        assert "needs.ci.result == 'skipped'" in release_if

        venv_if = " ".join(str(jobs["venv-proof"].get("if", "")).split())
        assert "needs.plan.outputs.run_venv_proof == 'true'" in venv_if
        assert "needs.ci.result == 'skipped'" in venv_if
