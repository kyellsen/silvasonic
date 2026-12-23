"""Unit tests for the path-filtered Silvasonic CI workflow (``.github/workflows/ci.yml``).

Verifies R5:
- Single planning job (``plan``) invokes ``scripts/ci_tier.py`` and emits the
  shared decisions consumed by ``fast``, ``ci``, ``web``, ``rust``, ``release``,
  and ``venv-proof``.
- Job ``fast`` runs the static gate + ``push`` tiers (``just ci-push``) with
  ``podman-compose`` installed (for compose unit tests), ``timeout-minutes: 25``
  (headroom above the measured 9m 31s runner duration), and no Podman daemon,
  container build, Rust, or Node setup.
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

import ast
import itertools
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"
_HEAVY_CMD_RE = re.compile(
    r"\b(podman(?!-compose\b)|podman\.socket|pull_images\.py|just\s+setup|just\s+build)\b"
)
_JOB_RESULTS: tuple[str, ...] = ("success", "failure", "cancelled", "skipped")


def _eval_gha_expr(
    raw_expr: str,
    *,
    need_results: dict[str, str],
    need_outputs: dict[str, dict[str, str]] | None = None,
    workflow_cancelled: bool = False,
    step_level: bool = False,
) -> bool:
    """Safely evaluate a GitHub Actions boolean ``if:`` expression via ``ast``.

    Supports ``!``, ``&&``, ``||``, ``==``, ``!=``, ``cancelled()``, ``success()``,
    ``needs.<job>.result``, and ``needs.<job>.outputs.<key>``. Applies GitHub's
    implicit ``success() && (...)`` wrapper when no status check function appears.
    """
    text = raw_expr.strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()

    has_status_fn = bool(re.search(r"\b(?:always|success|failure|cancelled)\s*\(\s*\)", text))
    if not has_status_fn:
        text = f"success() && ({text})"

    # Translate GitHub Actions operators to Python boolean syntax for AST parsing.
    py_expr = re.sub(r"\bcancelled\s*\(\s*\)", "_cancelled()", text)
    py_expr = re.sub(r"\bsuccess\s*\(\s*\)", "_success()", py_expr)
    py_expr = py_expr.replace("&&", " and ").replace("||", " or ")
    py_expr = re.sub(r"!(?!=)", " not ", py_expr)
    py_expr = " ".join(py_expr.split())

    tree = ast.parse(py_expr, mode="eval")
    outputs = need_outputs or {}

    def _attr_chain(node: ast.AST) -> list[str]:
        parts: list[str] = []
        cur = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
            return list(reversed(parts))
        raise AssertionError(f"Unsupported attribute expression: {ast.dump(node)}")

    def _visit(node: ast.AST) -> object:
        if isinstance(node, ast.Expression):
            return _visit(node.body)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not bool(_visit(node.operand))
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                return all(bool(_visit(v)) for v in node.values)
            if isinstance(node.op, ast.Or):
                return any(bool(_visit(v)) for v in node.values)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1:
            left = _visit(node.left)
            right = _visit(node.comparators[0])
            op = node.ops[0]
            if isinstance(op, ast.Eq):
                return left == right
            if isinstance(op, ast.NotEq):
                return left != right
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.args:
            if node.func.id == "_cancelled":
                return workflow_cancelled
            if node.func.id == "_success":
                if step_level:
                    return not workflow_cancelled
                return (not workflow_cancelled) and all(
                    res not in ("failure", "cancelled") for res in need_results.values()
                )
        if isinstance(node, ast.Attribute):
            chain = _attr_chain(node)
            if len(chain) == 3 and chain[0] == "needs" and chain[2] == "result":
                return need_results[chain[1]]
            if len(chain) == 4 and chain[0] == "needs" and chain[2] == "outputs":
                return outputs.get(chain[1], {}).get(chain[3], "")
        raise AssertionError(f"Unsupported GHA expression node: {ast.dump(node)} in {raw_expr!r}")

    return bool(_visit(tree))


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
        """L3: neither plan nor any downstream job or step may set continue-on-error."""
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
            "need_web_build",
        ):
            assert key in outputs, f"missing plan output: {key}"

    def test_fast_job_runs_ci_push_with_podman_compose_headroom_timeout_and_no_heavy_tools(
        self,
    ) -> None:
        fast = _load_ci()["jobs"]["fast"]
        assert fast["needs"] == "plan"
        assert "if" not in fast
        # Real unit tier took 9m 19s (9m 31s total ci-push) on ubuntu-24.04; keep >=25m headroom.
        assert fast["timeout-minutes"] >= 25

        all_lines = [line for step in fast["steps"] for line in _run_lines(step)]
        assert "just ci-push" in all_lines
        assert "pip install podman-compose" in all_lines
        assert all_lines.index("pip install podman-compose") < all_lines.index("just ci-push")
        assert not any(_HEAVY_CMD_RE.search(line) for line in all_lines)
        assert any("mkdocs build --strict" in line for line in all_lines)

    def test_web_build_steps_follow_need_web_build(self) -> None:
        steps = {s.get("name"): s for s in _load_ci()["jobs"]["ci"]["steps"]}
        for name in ("Setup pnpm", "Setup Node", "Install and build the Station app"):
            assert steps[name]["if"] == "needs.plan.outputs.need_web_build == 'true'", name

    def test_required_jobs_keep_names_and_use_job_level_skips_with_fail_closed_ci(self) -> None:
        jobs = _load_ci()["jobs"]

        ci_job = jobs["ci"]
        web_job = jobs["web"]
        assert ci_job["name"] == "Full Pipeline (ci)"
        assert web_job["name"] == "Station app (web gate)"

        assert ci_job["needs"] == ["plan", "fast"]
        ci_if = str(ci_job.get("if", ""))
        guard_step = ci_job["steps"][0]
        guard_if = str(guard_step.get("if", ""))

        # M1 + L4: evaluate the real ci job `if:` and guard step over the full result matrix.
        for plan_res, fast_res, run_full, wf_cancelled in itertools.product(
            _JOB_RESULTS, _JOB_RESULTS, ("true", "false", ""), (False, True)
        ):
            job_runs = _eval_gha_expr(
                ci_if,
                need_results={"plan": plan_res, "fast": fast_res},
                need_outputs={"plan": {"run_full": run_full}},
                workflow_cancelled=wf_cancelled,
            )
            if wf_cancelled:
                expected_runs = False
            elif plan_res != "success" or fast_res != "success":
                expected_runs = True
            else:
                expected_runs = run_full == "true"

            assert job_runs is expected_runs, (
                f"ci.if mismatch for plan={plan_res}, fast={fast_res}, "
                f"run_full={run_full!r}, cancelled={wf_cancelled}: "
                f"got {job_runs}, expected {expected_runs}"
            )
            if job_runs:
                guard_runs = _eval_gha_expr(
                    guard_if,
                    need_results={"plan": plan_res, "fast": fast_res},
                    workflow_cancelled=wf_cancelled,
                    step_level=True,
                )
                expected_guard = plan_res != "success" or fast_res != "success"
                assert guard_runs is expected_guard, (
                    f"ci guard step mismatch for plan={plan_res}, fast={fast_res}"
                )

        ci_lines = [line for step in ci_job["steps"] for line in _run_lines(step)]
        assert "just ci-rest" in ci_lines
        assert any("caddy" in line and "apt-get install" in line for line in ci_lines)
        assert "pnpm run build" in ci_lines
        assert ci_lines.index("pnpm run build") < ci_lines.index("just ci-rest")

        assert web_job["needs"] == "plan"
        web_if = str(web_job.get("if", ""))
        for plan_res, run_web, wf_cancelled in itertools.product(
            _JOB_RESULTS, ("true", "false", ""), (False, True)
        ):
            runs = _eval_gha_expr(
                web_if,
                need_results={"plan": plan_res},
                need_outputs={"plan": {"run_web": run_web}},
                workflow_cancelled=wf_cancelled,
            )
            if wf_cancelled:
                expected = False
            elif plan_res != "success":
                expected = True
            else:
                expected = run_web == "true"
            assert runs is expected, (
                f"web.if mismatch for plan={plan_res}, run_web={run_web!r}, "
                f"cancelled={wf_cancelled}: got {runs}, expected {expected}"
            )

        web_guard_step = web_job["steps"][0]
        web_guard_if = str(web_guard_step.get("if", ""))
        assert web_guard_if, "web job must start with a fail-closed guard step"
        # Guard step runs before checkout, so it overrides defaults.run.working-directory.
        assert web_guard_step.get("working-directory") == "."
        for plan_res in _JOB_RESULTS:
            guard_runs = _eval_gha_expr(
                web_guard_if,
                need_results={"plan": plan_res},
                step_level=True,
            )
            assert guard_runs is (plan_res != "success"), (
                f"web guard step mismatch for plan={plan_res}"
            )

        web_steps = {step["name"]: step for step in web_job["steps"] if "name" in step}
        assert _run_lines(web_steps["Run the web gate"]) == ["pnpm run gate"]
        assert _run_lines(web_steps["Check that the gate changed no tracked file"]) == [
            "git diff --exit-code -- ."
        ]

    def test_rust_release_and_venv_proof_consume_plan_outputs(self) -> None:
        jobs = _load_ci()["jobs"]

        assert jobs["rust"]["needs"] == "plan"
        rust_if = str(jobs["rust"]["if"])
        for plan_res, run_rust, wf_cancelled in itertools.product(
            _JOB_RESULTS, ("true", "false", ""), (False, True)
        ):
            runs = _eval_gha_expr(
                rust_if,
                need_results={"plan": plan_res},
                need_outputs={"plan": {"run_rust": run_rust}},
                workflow_cancelled=wf_cancelled,
            )
            expected = (
                (not wf_cancelled)
                and plan_res not in ("failure", "cancelled")
                and run_rust == "true"
            )
            assert runs is expected, f"rust.if mismatch for plan={plan_res}, run_rust={run_rust!r}"

        # L4: evaluate release.if over the full prerequisite result matrix.
        release_if = str(jobs["release"]["if"])
        for plan_r, fast_r, ci_r, web_r, rust_r, run_rel, wf_c in itertools.product(
            _JOB_RESULTS,
            ("success", "failure", "cancelled"),
            _JOB_RESULTS,
            ("success", "skipped", "failure"),
            ("success", "skipped", "cancelled"),
            ("true", "false"),
            (False, True),
        ):
            runs = _eval_gha_expr(
                release_if,
                need_results={
                    "plan": plan_r,
                    "fast": fast_r,
                    "ci": ci_r,
                    "web": web_r,
                    "rust": rust_r,
                },
                need_outputs={"plan": {"run_release": run_rel}},
                workflow_cancelled=wf_c,
            )
            expected = (
                (not wf_c)
                and plan_r == "success"
                and fast_r == "success"
                and ci_r in ("success", "skipped")
                and web_r in ("success", "skipped")
                and rust_r in ("success", "skipped")
                and run_rel == "true"
            )
            assert runs is expected, (
                f"release.if mismatch for plan={plan_r}, fast={fast_r}, ci={ci_r}, "
                f"web={web_r}, rust={rust_r}, run_release={run_rel!r}, cancelled={wf_c}"
            )

        # L4: evaluate venv-proof.if over the full prerequisite result matrix.
        venv_if = str(jobs["venv-proof"]["if"])
        for plan_r, fast_r, ci_r, run_vp, wf_c in itertools.product(
            _JOB_RESULTS, _JOB_RESULTS, _JOB_RESULTS, ("true", "false"), (False, True)
        ):
            runs = _eval_gha_expr(
                venv_if,
                need_results={"plan": plan_r, "fast": fast_r, "ci": ci_r},
                need_outputs={"plan": {"run_venv_proof": run_vp}},
                workflow_cancelled=wf_c,
            )
            expected = (
                (not wf_c)
                and plan_r == "success"
                and fast_r == "success"
                and ci_r in ("success", "skipped")
                and run_vp == "true"
            )
            assert runs is expected, (
                f"venv-proof.if mismatch for plan={plan_r}, fast={fast_r}, ci={ci_r}, "
                f"run_venv_proof={run_vp!r}, cancelled={wf_c}"
            )

    def test_ci_job_requires_native_tools_and_provides_bats_weights_and_web_build(self) -> None:
        """M1/L1: native smoke and E2E prerequisites are provisioned and cannot skip silently."""
        import tiers

        ci_job = _load_ci()["jobs"]["ci"]
        ci_env = ci_job.get("env") or {}
        assert str(ci_env.get("SILVASONIC_REQUIRE_NATIVE_TOOLS", "")) == "1"

        steps = ci_job["steps"]
        bats_steps = [
            step
            for step in steps
            if any(
                "model_assets.py" in line and "bats-bsg-bat-0.21-weights" in line
                for line in _run_lines(step)
            )
        ]
        assert len(bats_steps) == 1, "ci job must fetch pinned BSG-BAT weights via model_assets.py"
        bats_step = bats_steps[0]
        assert "need_recorder == 'true'" in str(bats_step.get("if", ""))
        bats_lines = _run_lines(bats_step)
        assert any("SILVASONIC_BATS_MODEL_DIR=" in line for line in bats_lines)
        assert steps.index(bats_step) < next(
            idx for idx, s in enumerate(steps) if "just ci-rest" in _run_lines(s)
        )

        # Every narrowed path family in [tool.tiers.paths] that selects smoke must also select
        # need_recorder (for Recorder + BSG-BAT weights) and e2e (for pnpm run build).
        cfg = tiers.load_tiers_config(_ROOT)
        assert "smoke" in tiers.RECORDER_NEEDING_TIERS
        for sample in ("web/src/App.svelte", "services/api/src/silvasonic/api/app.py"):
            sel = tiers.select_tiers_for_paths([sample], cfg)
            if "smoke" in sel.tiers:
                assert tiers.needs_recorder(sel.tiers), sample
                assert "e2e" in sel.tiers, sample
