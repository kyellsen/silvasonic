"""The docs deploy workflow publishes main to GitHub Pages after Auto-Merge to Main.

``.github/workflows/auto_merge.yml`` fast-forwards ``dev`` into ``main`` with the
default ``GITHUB_TOKEN``, which does not fire ``on: push`` workflows. So
``.github/workflows/docs-deploy.yml`` also listens to ``workflow_run`` on
``Auto-Merge to Main`` and guards that path with a ``git diff`` against the
commit last deployed to ``gh-pages``. These tests read the workflow files.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _ROOT / ".github" / "workflows"
_WORKFLOW = _WORKFLOWS / "docs-deploy.yml"


def _load(path: Path) -> dict[Any, Any]:
    document: dict[Any, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return document


def _triggers(document: dict[Any, Any]) -> dict[str, Any]:
    # YAML 1.1 reads the key "on" as the boolean true.
    triggers: dict[str, Any] = document["on"] if "on" in document else document[True]
    return triggers


@pytest.mark.unit
class TestDocsDeployWorkflow:
    def test_triggers_on_main_push_auto_merge_and_dispatch(self) -> None:
        triggers = _triggers(_load(_WORKFLOW))
        auto_merge_name = _load(_WORKFLOWS / "auto_merge.yml")["name"]

        assert sorted(triggers) == ["push", "workflow_dispatch", "workflow_run"]
        assert triggers["push"]["branches"] == ["main"]
        assert triggers["workflow_run"] == {
            "workflows": [auto_merge_name],
            "types": ["completed"],
            "branches": ["main"],
        }

    def test_runs_after_successful_auto_merge_only(self) -> None:
        deploy = _load(_WORKFLOW)["jobs"]["deploy"]
        condition = str(deploy["if"])

        assert "github.event_name != 'workflow_run'" in condition
        assert "github.event.workflow_run.conclusion == 'success'" in condition

    def test_checks_out_main_with_full_history(self) -> None:
        steps = _load(_WORKFLOW)["jobs"]["deploy"]["steps"]
        checkout = next(step for step in steps if "checkout" in step.get("uses", ""))

        assert checkout["with"]["ref"] == "main"
        assert checkout["with"]["fetch-depth"] == 0

    def test_workflow_run_diff_covers_every_push_path(self) -> None:
        workflow = _load(_WORKFLOW)
        push_paths: list[str] = _triggers(workflow)["push"]["paths"]
        steps = workflow["jobs"]["deploy"]["steps"]
        check_step = next(step for step in steps if step.get("id") == "changes")
        script = str(check_step["run"])

        assert 'if [ "$EVENT_NAME" != "workflow_run" ]' in script
        assert "origin/gh-pages" in script
        for pattern in push_paths:
            expected_pathspec = "docs/" if pattern == "docs/**" else pattern
            assert expected_pathspec in script, expected_pathspec

        build_steps = [
            step for step in steps if step.get("name") != "Checkout main" and step is not check_step
        ]
        assert build_steps
        for step in build_steps:
            assert "steps.changes.outputs.should_deploy == 'true'" in str(step.get("if", ""))

    def test_has_minimal_permissions_concurrency_and_timeout(self) -> None:
        workflow = _load(_WORKFLOW)
        deploy = workflow["jobs"]["deploy"]

        assert workflow["permissions"] == {"contents": "write"}
        assert workflow["concurrency"]["group"] == "docs-deploy"
        assert workflow["concurrency"]["cancel-in-progress"] is False
        assert isinstance(deploy["timeout-minutes"], int) and deploy["timeout-minutes"] > 0

    def test_custom_domain_cname_is_kept(self) -> None:
        cname = (_ROOT / "docs" / "CNAME").read_text(encoding="utf-8").strip()

        assert cname == "docs.silvasonic.de"
