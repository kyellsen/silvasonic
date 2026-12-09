"""The docs deploy workflow publishes main to GitHub Pages on documentation pushes.

Pull requests merge into ``main`` via GitHub's native merge/auto-merge, which
fires ``on: push`` directly. ``.github/workflows/docs-deploy.yml`` therefore
relies on the native ``paths:`` filter and ``workflow_dispatch`` without any
``workflow_run`` or ``gh-pages`` diff workaround.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _ROOT / ".github" / "workflows"
_WORKFLOW = _WORKFLOWS / "docs-deploy.yml"

_EXPECTED_PATHS = [
    "docs/**",
    "mkdocs.yml",
    "README.md",
    "VISION.md",
    "ROADMAP.md",
    "AGENTS.md",
    ".github/workflows/docs-deploy.yml",
]


def _load(path: Path) -> dict[Any, Any]:
    document: dict[Any, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return document


def _triggers(document: dict[Any, Any]) -> dict[str, Any]:
    # YAML 1.1 reads the key "on" as the boolean true.
    triggers: dict[str, Any] = document["on"] if "on" in document else document[True]
    return triggers


@pytest.mark.unit
class TestDocsDeployWorkflow:
    def test_triggers_on_main_push_with_paths_and_dispatch_only(self) -> None:
        triggers = _triggers(_load(_WORKFLOW))

        assert sorted(triggers) == ["push", "workflow_dispatch"]
        assert triggers["push"]["branches"] == ["main"]
        assert triggers["push"]["paths"] == _EXPECTED_PATHS

    def test_has_no_auto_merge_workaround_left(self) -> None:
        raw = _WORKFLOW.read_text(encoding="utf-8")
        deploy = _load(_WORKFLOW)["jobs"]["deploy"]

        assert not (_WORKFLOWS / "auto_merge.yml").exists()
        assert "workflow_run" not in raw
        assert "Auto-Merge" not in raw
        assert "origin/gh-pages" not in raw
        assert "if" not in deploy

    def test_checks_out_full_history_and_deploys_with_mkdocs(self) -> None:
        steps = _load(_WORKFLOW)["jobs"]["deploy"]["steps"]
        checkout = next(step for step in steps if "checkout" in step.get("uses", ""))
        commands = [step.get("run", "") for step in steps]

        assert checkout["with"]["fetch-depth"] == 0
        assert "uv sync --frozen" in commands
        assert "uv run mkdocs gh-deploy --force" in commands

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
