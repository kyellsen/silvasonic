"""Unit tests for .github/workflows/python-315-watch.yml and scripts/python315_watch.py.

Verifies the weekly Python 3.15 wheel watcher's workflow contract (schedule +
dispatch, minimal permissions, SHA-pinned actions, duplicate check, exact issue
title) and the script's lockfile parsing and wheel matching without network I/O.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import python315_watch as watch
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _ROOT / ".github" / "workflows" / "python-315-watch.yml"
_SHA_PIN_RE = re.compile(r"^[^@]+@[0-9a-f]{40}$")


def _load(path: Path) -> dict[Any, Any]:
    document: dict[Any, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return document


def _triggers(document: dict[Any, Any]) -> dict[str, Any]:
    # YAML 1.1 reads the key "on" as the boolean true.
    triggers: dict[str, Any] = document["on"] if "on" in document else document[True]
    return triggers


@pytest.mark.unit
class TestPython315WatchWorkflow:
    """Workflow YAML contract for .github/workflows/python-315-watch.yml."""

    def test_triggers_weekly_on_schedule_and_dispatch_only(self) -> None:
        triggers = _triggers(_load(_WORKFLOW))

        assert sorted(triggers) == ["schedule", "workflow_dispatch"]
        assert isinstance(triggers["schedule"], list) and len(triggers["schedule"]) == 1
        cron = str(triggers["schedule"][0]["cron"])
        # Standard 5-field weekly cron (day-of-week is not '*')
        fields = cron.split()
        assert len(fields) == 5 and fields[4] != "*"

    def test_has_minimal_permissions_and_timeout(self) -> None:
        workflow = _load(_WORKFLOW)
        job = workflow["jobs"]["watch"]

        assert workflow["permissions"] == {"contents": "read", "issues": "write"}
        assert workflow["concurrency"]["cancel-in-progress"] is False
        assert isinstance(job["timeout-minutes"], int) and job["timeout-minutes"] > 0

    def test_pins_every_action_to_full_commit_sha(self) -> None:
        steps = _load(_WORKFLOW)["jobs"]["watch"]["steps"]
        uses = [step["uses"] for step in steps if "uses" in step]

        assert uses, "workflow must check out the repository"
        for action_ref in uses:
            assert _SHA_PIN_RE.match(action_ref), f"action not SHA-pinned: {action_ref}"

    def test_opens_tracking_issue_only_when_all_ready_with_duplicate_check(self) -> None:
        steps = _load(_WORKFLOW)["jobs"]["watch"]["steps"]
        check_step = next(step for step in steps if step.get("id") == "check")
        issue_step = next(step for step in steps if "issue" in step.get("name", "").lower())

        assert "scripts/python315_watch.py" in check_step["run"]
        assert (_ROOT / "scripts" / "python315_watch.py").is_file()
        assert "steps.check.outputs.all_ready == 'true'" in str(issue_step.get("if", ""))
        assert issue_step["env"]["ISSUE_TITLE"] == watch.ISSUE_TITLE
        assert "gh issue list" in issue_step["run"]
        assert "gh issue create" in issue_step["run"]


@pytest.mark.unit
class TestPython315WatchLogic:
    """Lockfile extraction, wheel matching, and watch outcomes (no network)."""

    def test_wheel_matcher_requires_cp315_gil_and_glibc_linux(self) -> None:
        assert watch.wheel_supports_cp315_linux(
            "onnxruntime-1.33.0-cp315-cp315-manylinux_2_28_x86_64.whl"
        ) == {"x86_64"}
        assert watch.wheel_supports_cp315_linux(
            "ai_edge_litert-2.5.0-cp315-cp315-manylinux_2_27_aarch64.whl"
        ) == {"aarch64"}
        # Free-threaded cp315t alone is NOT standard CPython 3.15
        assert (
            watch.wheel_supports_cp315_linux(
                "onnxruntime-1.33.0-cp315-cp315t-manylinux_2_28_x86_64.whl"
            )
            == set()
        )
        # musl-only wheels do not satisfy Debian trixie glibc
        assert (
            watch.wheel_supports_cp315_linux("pkg-1.0-cp315-cp315-musllinux_1_2_x86_64.whl")
            == set()
        )
        # cp314 wheels do not satisfy cp315
        assert (
            watch.wheel_supports_cp315_linux("pkg-1.0-cp314-cp314-manylinux_2_28_x86_64.whl")
            == set()
        )
        # abi3 and pure-python wheels do satisfy cp315
        assert watch.wheel_supports_cp315_linux(
            "pkg-1.0-cp311-abi3-manylinux_2_28_aarch64.whl"
        ) == {"aarch64"}
        assert watch.wheel_supports_cp315_linux("pkg-1.0-py3-none-any.whl") == {
            "x86_64",
            "aarch64",
        }

    def test_extracts_both_known_blockers_from_real_uv_lock(self) -> None:
        packages = watch.extract_cp314_linux_packages(_ROOT / "uv.lock")
        names = {pkg.name for pkg in packages}

        assert "ai-edge-litert" in names
        assert "onnxruntime" in names
        # Pure-Python packages must not be listed as cp314 blockers
        assert "fastapi" not in names

    def test_exits_immediately_when_python_version_is_already_315(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        py_ver = tmp_path / ".python-version"
        py_ver.write_text("3.15\n", encoding="utf-8")
        out_file = tmp_path / "github_output.txt"
        summary_file = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

        def fail_if_called(_name: str) -> dict[str, Any]:
            raise AssertionError("PyPI must not be queried once .python-version >= 3.15")

        status, all_ready, results = watch.run_watch(
            python_version_file=py_ver,
            lock_file=_ROOT / "uv.lock",
            fetcher=fail_if_called,
        )
        assert status == "already_on_315"
        assert all_ready is False
        assert results == []
        assert "status=already_on_315" in out_file.read_text(encoding="utf-8")
        assert "all_ready=false" in out_file.read_text(encoding="utf-8")
        assert "nothing to watch" in summary_file.read_text(encoding="utf-8")

    def test_blocked_when_any_architecture_is_missing_or_yanked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        py_ver = tmp_path / ".python-version"
        py_ver.write_text("3.14\n", encoding="utf-8")
        lock = tmp_path / "uv.lock"
        base = "https://files.pythonhosted.org"
        lock.write_text(
            f"""
[[package]]
name = "ai-edge-litert"
version = "2.4.1"
wheels = [
  {{ url = "{base}/ai_edge_litert-2.4.1-cp314-cp314-manylinux_2_27_x86_64.whl" }},
  {{ url = "{base}/ai_edge_litert-2.4.1-cp314-cp314-manylinux_2_27_aarch64.whl" }},
]

[[package]]
name = "onnxruntime"
version = "1.32.0"
wheels = [
  {{ url = "{base}/onnxruntime-1.32.0-cp314-cp314-manylinux_2_28_x86_64.whl" }},
]
""",
            encoding="utf-8",
        )
        out_file = tmp_path / "github_output.txt"
        issue_body = tmp_path / "issue.md"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))

        litert_x86 = "ai_edge_litert-2.5.0-cp315-cp315-manylinux_2_27_x86_64.whl"
        litert_arm = "ai_edge_litert-2.5.0-cp315-cp315-manylinux_2_27_aarch64.whl"
        payloads: dict[str, dict[str, Any]] = {
            "ai-edge-litert": {
                "info": {"version": "2.5.0"},
                "releases": {
                    "2.5.0": [
                        {"filename": litert_x86, "yanked": False},
                        # aarch64 wheel is yanked -> still blocked!
                        {"filename": litert_arm, "yanked": True},
                    ]
                },
            },
            "onnxruntime": {
                "info": {"version": "1.33.0"},
                "releases": {
                    "1.33.0": [
                        {
                            "filename": "onnxruntime-1.33.0-cp315-cp315-manylinux_2_28_x86_64.whl",
                            "yanked": False,
                        },
                        {
                            "filename": "onnxruntime-1.33.0-cp315-cp315-manylinux_2_28_aarch64.whl",
                            "yanked": False,
                        },
                    ]
                },
            },
        }

        status, all_ready, results = watch.run_watch(
            python_version_file=py_ver,
            lock_file=lock,
            issue_body_file=issue_body,
            fetcher=lambda pkg: payloads[pkg],
        )
        assert status == "blocked"
        assert all_ready is False
        assert not issue_body.exists()
        assert len(results) == 2
        out_text = out_file.read_text(encoding="utf-8")
        assert "all_ready=false" in out_text
        assert "blockers=ai-edge-litert" in out_text

    def test_ready_writes_upgrade_checklist_when_all_blockers_clear(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        py_ver = tmp_path / ".python-version"
        py_ver.write_text("3.14\n", encoding="utf-8")
        lock = tmp_path / "uv.lock"
        base = "https://files.pythonhosted.org"
        lock.write_text(
            f"""
[[package]]
name = "ai-edge-litert"
version = "2.4.1"
wheels = [
  {{ url = "{base}/ai_edge_litert-2.4.1-cp314-cp314-manylinux_2_27_x86_64.whl" }},
]

[[package]]
name = "onnxruntime"
version = "1.32.0"
wheels = [
  {{ url = "{base}/onnxruntime-1.32.0-cp314-cp314-manylinux_2_28_aarch64.whl" }},
]
""",
            encoding="utf-8",
        )
        out_file = tmp_path / "github_output.txt"
        issue_body = tmp_path / "issue.md"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))

        def ready_payload(pkg: str) -> dict[str, Any]:
            slug = pkg.replace("-", "_")
            return {
                "info": {"version": "9.0.0"},
                "releases": {
                    "9.0.0": [
                        {
                            "filename": f"{slug}-9.0.0-cp315-cp315-manylinux_2_28_x86_64.whl",
                            "yanked": False,
                        },
                        {
                            "filename": f"{slug}-9.0.0-cp315-cp315-manylinux_2_28_aarch64.whl",
                            "yanked": False,
                        },
                    ]
                },
            }

        status, all_ready, results = watch.run_watch(
            python_version_file=py_ver,
            lock_file=lock,
            issue_body_file=issue_body,
            fetcher=ready_payload,
        )
        assert status == "ready"
        assert all_ready is True
        assert all(r.ready for r in results)
        assert "all_ready=true" in out_file.read_text(encoding="utf-8")
        body = issue_body.read_text(encoding="utf-8")
        assert "ADR-0043" in body
        assert "uv lock -p 3.15" in body
        assert "`ai-edge-litert`" in body
        assert "`onnxruntime`" in body
